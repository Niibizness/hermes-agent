"""At-most-once disposal for adapters that never made it onto the gateway's live adapter map."""
from __future__ import annotations

import asyncio
import contextlib
import logging

from gateway.platforms.plugin import letting_go

logger = logging.getLogger("gateway.run")


async def dispose_unused_adapter(adapter) -> None:
    """Best-effort, at-most-once dispose for an adapter that never made it onto ``self.adapters``
    (may be ``None``). Nothing else calls ``disconnect()`` on it, so ``__init__`` resources (e.g.
    SQLite fds) would leak until GC and exhaust the fd ulimit over a long reconnect-watcher retry
    loop (#37011). Concurrent/retried disposal of the same adapter awaits the one shared dispose
    task instead of calling ``disconnect()`` twice (a cancelled reconnect racing its own disposal).

    Bounded like shutdown teardown: the reconnect watcher awaits this for EVERY queued platform, so one
    adapter whose ``disconnect()`` hangs (a client task that swallows cancellation) would otherwise stop
    all reconnects for good (#142670). Past the deadline the disconnect is cancelled and detached."""
    if adapter is None:
        return
    existing = getattr(adapter, "_hermes_dispose_task", None)
    if existing is not None:
        if not existing.done():
            await asyncio.shield(existing)
        return

    async def _dispose() -> None:
        from gateway.run import GatewayAdapterLifecycleMixin
        lifecycle = GatewayAdapterLifecycleMixin
        try:
            with letting_go(adapter):
                timeout, task = lifecycle._adapter_disconnect_timeout_secs(), asyncio.ensure_future(adapter.disconnect())
                if timeout > 0 and not await lifecycle._wait_or_detach(task, timeout):
                    logger.warning("Timed out after %.1fs disposing unused %s adapter; detached it", timeout,
                                   getattr(adapter, "name", type(adapter).__name__))
                    return
                await task
        except Exception:
            # Half-constructed adapters may raise; must not abort the watcher (CancelledError propagates).
            logger.debug("Adapter dispose raised on unowned adapter %r",
                         getattr(adapter, "name", type(adapter).__name__), exc_info=True)

    dispose_task = asyncio.ensure_future(_dispose())
    with contextlib.suppress(Exception):
        setattr(adapter, "_hermes_dispose_task", dispose_task)
    try:
        await asyncio.shield(dispose_task)
    except asyncio.CancelledError:
        # The shared dispose keeps running detached; a retry joins it instead of disposing twice.
        dispose_task.add_done_callback(lambda done: done.cancelled() or done.exception())
        raise
