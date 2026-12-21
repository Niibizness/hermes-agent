"""``HERMES_PLUGINS_DEBUG=1`` tees plugin discovery logs to stderr; that tee masks secrets like agent.log does."""

from __future__ import annotations

import logging

from hermes_cli import plugins

_SECRET = "sk-proj-" + "Q7x9" * 10


def test_plugin_debug_stderr_tee_redacts_secrets(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_PLUGINS_DEBUG", "1")
    monkeypatch.setattr(plugins, "_DEBUG_HANDLER_INSTALLED", False)
    before = list(plugins.logger.handlers)
    level, propagate = plugins.logger.level, plugins.logger.propagate
    try:
        plugins._install_plugin_debug_handler(force=True)
        plugins.logger.debug("plugin load failed: api_key=%s", _SECRET)
        err = capsys.readouterr().err
    finally:
        for handler in set(plugins.logger.handlers) - set(before):
            plugins.logger.removeHandler(handler)
        plugins.logger.setLevel(level)
        plugins.logger.propagate = propagate
        plugins._install_plugin_debug_handler(force=True)  # re-read the (restored) env flag
    assert "[plugins] DEBUG plugin load failed" in err
    assert _SECRET not in err
    assert logging.getLogger("hermes_cli.plugins") is plugins.logger
