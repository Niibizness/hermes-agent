"""Startup loop guards, separate from the gateway startup coordinator."""
import asyncio
import logging

from gateway.run_shutdown import _log_suppressed
from gateway.shutdown_watchdog import (
    DEFAULT_LOOP_WATCHDOG_INTERVAL_S, DEFAULT_LOOP_WATCHDOG_MAX_STRIKES,
    DEFAULT_LOOP_WATCHDOG_TIMEOUT_S,
)

logger = logging.getLogger("gateway.run")


def start_loop_liveness_guards(self, loop: asyncio.AbstractEventLoop) -> None:
    """Arm the selector floor and out-of-loop watchdog before adapters. Disabled entirely with
    ``gateway.loop_watchdog: false`` in config.yaml (config-only knob).

    See #69089.
    """
    from gateway.shutdown_watchdog import _arm_loop_floor_timer, start_loop_liveness_watchdog
    from gateway.platforms.helpers import reset_loop_lag
    from gateway.run import _load_gateway_config
    from hermes_state_loop_guard import install_from_config
    install_from_config(_load_gateway_config())  # gateway.sessiondb_loop_guard (debug, default off)
    # An in-process restart/recreation must not carry a previous run's stall state into a new adapter.
    reset_loop_lag()
    with _log_suppressed(logging.DEBUG, "Failed to start event-loop lag monitor", exc_info=True):
        start_loop_lag_monitor(self, loop)
    config = getattr(self, "config", None)
    if config is not None and not getattr(config, "loop_watchdog", True):
        return
    if getattr(self, "_loop_floor_timer_handle", None) is None:
        with _log_suppressed(logging.DEBUG, "Failed to arm gateway loop floor timer", exc_info=True):
            self._loop_floor_timer_handle = _arm_loop_floor_timer(loop)
    watchdog = getattr(self, "_loop_liveness_watchdog", None)
    if watchdog is None or not watchdog.is_alive():
        try:
            # getattr defaults cover config=None test paths; loaded values are already clamped.
            self._loop_liveness_watchdog = start_loop_liveness_watchdog(
                loop,
                probe_interval=float(getattr(
                    config, "loop_watchdog_probe_interval_s", DEFAULT_LOOP_WATCHDOG_INTERVAL_S
                )),
                probe_timeout=float(getattr(
                    config, "loop_watchdog_probe_timeout_s", DEFAULT_LOOP_WATCHDOG_TIMEOUT_S
                )),
                max_strikes=int(getattr(
                    config, "loop_watchdog_max_strikes", DEFAULT_LOOP_WATCHDOG_MAX_STRIKES
                )),
            )
        except Exception:
            logger.debug("Failed to start gateway loop liveness watchdog", exc_info=True)


def start_loop_lag_monitor(owner, loop: asyncio.AbstractEventLoop, *, interval: float = 0.5) -> asyncio.Task:
    """Sample the event-loop clock so a stalled tick leaves a shared signal for health probes.

    A sleep that starts before a stall and ends after it measures no delay itself; a fixed-cadence
    tick does: its wakeup is late by the stall duration.
    """
    task = getattr(owner, "_loop_lag_task", None)
    if task is not None and not task.done():
        return task
    from gateway.platforms.helpers import record_loop_lag

    async def _sample() -> None:
        expected = loop.time() + interval
        while True:
            await asyncio.sleep(max(0.0, expected - loop.time()))
            now = loop.time()
            record_loop_lag(now - expected)
            expected = now + interval

    task = asyncio.create_task(_sample())
    task._hermes_supervised_watcher = True  # ty: ignore[missing-attribute]
    owner._loop_lag_task = task
    return task
