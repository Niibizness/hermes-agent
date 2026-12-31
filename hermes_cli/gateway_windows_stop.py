"""Windows CLI stop drain budget resolution (kept out of gateway_windows' size-capped module)."""
import logging

logger = logging.getLogger("hermes_cli.gateway_windows")


def windows_stop_drain_timeout() -> float:
    """Bounded stop grace covering the gateway's chat/cron drain budget plus cleanup reserve and
    headroom. A configured drain beyond the 120s cap is warned about: the CLI will force-terminate
    when the cap elapses even though the gateway's own drain may still be in progress."""
    from gateway.restart import resolve_stop_drain_wait_budget
    try:
        from hermes_cli.gateway import _get_cron_drain_timeout, _get_restart_drain_timeout
        restart, cron = _get_restart_drain_timeout(), _get_cron_drain_timeout()
    except Exception:  # health: allow BLE001 -- config lookup unavailable falls back to defaults
        restart, cron = 0.0, 30.0
    budget = resolve_stop_drain_wait_budget(restart, cron)
    uncapped = resolve_stop_drain_wait_budget(restart, cron, cap_s=1e9)
    if uncapped > budget:
        logger.warning(
            "Windows stop wait capped at %.0fs while the configured gateway drain budget is %.0fs "
            "(restart_drain_timeout=%s, cron_drain_timeout=%s); a still-draining gateway will be "
            "force-terminated at the cap", budget, uncapped, restart, cron,
        )
    return budget
