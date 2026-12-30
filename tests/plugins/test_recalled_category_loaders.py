"""Dedicated memory/context-engine loaders enforce the catalog removal list.

A plugin recalled by the Hermes plugin catalog must not load through the category-specific
loader, availability probe, module warm-up or import helper, in either isolation mode. A
recorded ``allow_removed`` install exemption still loads.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

import hermes_yaml as yaml

_MEMORY_SRC = '''
import pathlib
pathlib.Path({marker!r}).write_text("loaded")
from agent.memory_provider import MemoryProvider

class Provider(MemoryProvider):
    @property
    def name(self):
        return {name!r}
    def is_available(self):
        return True
    def initialize(self, *a, **kw):
        pass
    def get_tool_schemas(self):
        return []

def register(ctx):
    ctx.register_memory_provider(Provider())
'''

_CONTEXT_SRC = '''
import pathlib
pathlib.Path({marker!r}).write_text("loaded")
from agent.context_engine import ContextEngine

class Engine(ContextEngine):
    @property
    def name(self):
        return {name!r}
    def update_from_response(self, usage):
        pass
    def should_compress(self, prompt_tokens=None):
        return False
    def compress(self, messages, current_tokens=None):
        return messages

def register(ctx):
    ctx.register_context_engine(Engine())
'''

_CRON_SRC = '''
import pathlib
pathlib.Path({marker!r}).write_text("loaded")
from cron.scheduler_provider import CronScheduler

class Scheduler(CronScheduler):
    @property
    def name(self):
        return {name!r}
    def start(self, stop_event, *, adapters=None, loop=None, interval=60):
        return None

def register(ctx):
    ctx.register_cron_scheduler(Scheduler())
'''

_COMPUTER_USE_SRC = '''
import pathlib
pathlib.Path({marker!r}).write_text("loaded")
from tools.computer_use.backend import ComputerUseProvider

class Provider(ComputerUseProvider):
    name = {name!r}
    def create_backend(self, *, permission_mode):
        raise NotImplementedError

def register(ctx):
    ctx.register_computer_use_provider(Provider())
'''

_SCHEMA_SRC = '''
import pathlib
pathlib.Path({marker!r}).write_text("loaded")
from plugins.memory.config_schema import ProviderConfigSchema

CONFIG_SCHEMA = ProviderConfigSchema(name={name!r}, label="Recalled")
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    yield home
    for module in list(sys.modules):
        if module.startswith(("_hermes_user_memory", "_hermes_user_context_engine", "_hermes_user_provider",
                              "_hermes_user_cron", "_hermes_user_computer_use")):
            sys.modules.pop(module, None)


def _recall(home: Path, *names: str) -> None:
    (home / "cache").mkdir(exist_ok=True)
    removed = [{"name": name, "reason": "withdrawn by its author"} for name in names]
    (home / "cache" / "plugin-catalog.json").write_text(
        json.dumps({"entries": [], "removed": removed}), encoding="utf-8")


def _config(home: Path, *, kind: str, selected: str, isolation: str = "in_process") -> None:
    config = {"plugins": {"isolation": isolation}}
    if kind == "memory":
        config["memory"] = {"provider": selected}
    elif kind == "context":
        config["context"] = {"engine": selected}
    elif kind == "cron":
        config["cron"] = {"provider": selected}
    else:
        config["computer_use"] = {"backend": selected}
    (home / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _write_memory_plugin(home: Path, name: str) -> Path:
    plugin_dir = home / "plugins" / name
    plugin_dir.mkdir(parents=True)
    marker = home.parent / f"ran-{name}"
    (plugin_dir / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(_MEMORY_SRC.format(marker=str(marker), name=name), encoding="utf-8")
    return marker


def _write_context_engine(home: Path, name: str) -> Path:
    plugin_dir = home / "plugins" / name
    plugin_dir.mkdir(parents=True)
    marker = home.parent / f"ran-{name}"
    (plugin_dir / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(_CONTEXT_SRC.format(marker=str(marker), name=name), encoding="utf-8")
    return marker


def _write_cron_plugin(home: Path, name: str) -> Path:
    plugin_dir = home / "plugins" / name
    plugin_dir.mkdir(parents=True)
    marker = home.parent / f"ran-{name}"
    (plugin_dir / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(_CRON_SRC.format(marker=str(marker), name=name), encoding="utf-8")
    return marker


def _write_computer_use_plugin(home: Path, name: str) -> Path:
    plugin_dir = home / "plugins" / name
    plugin_dir.mkdir(parents=True)
    marker = home.parent / f"ran-{name}"
    (plugin_dir / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(
        _COMPUTER_USE_SRC.format(marker=str(marker), name=name), encoding="utf-8")
    return marker


def _write_memory_schema_plugin(home: Path, name: str) -> Path:
    plugin_dir = home / "plugins" / name
    plugin_dir.mkdir(parents=True)
    marker = home.parent / f"ran-schema-{name}"
    (plugin_dir / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(_MEMORY_SRC.format(marker=str(marker), name=name), encoding="utf-8")
    (plugin_dir / "config_schema.py").write_text(
        _SCHEMA_SRC.format(marker=str(marker), name=name), encoding="utf-8")
    return marker


def _shutdown_host() -> None:
    from hermes_cli import plugins as plugins_mod

    manager = plugins_mod.get_plugin_manager()
    host = getattr(manager, "_plugin_host_instance", None)
    if host is not None:
        host.shutdown()


@pytest.mark.platforms("any")
@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_recalled_memory_provider_is_refused_by_every_loader_path(home, isolation, caplog):
    from plugins.memory import (
        discover_memory_providers,
        import_memory_provider_module,
        import_provider_module,
        load_memory_provider,
    )

    name = "recalledmem"
    marker = _write_memory_plugin(home, name)
    _recall(home, name)
    _config(home, kind="memory", selected=name, isolation=isolation)
    try:
        with caplog.at_level(logging.WARNING):
            assert load_memory_provider(name, register_skills=False) is None
            assert import_memory_provider_module(name) is False
            row = next((row for row in discover_memory_providers() if row[0] == name), None)
            assert row is not None and row[2] is False
            with pytest.raises(ImportError, match="removed from the Hermes plugin catalog"):
                import_provider_module(name)
        assert not marker.exists()
        assert "removed from the Hermes plugin catalog" in caplog.text
    finally:
        if isolation == "host":
            _shutdown_host()


@pytest.mark.platforms("any")
@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_recalled_context_engine_is_refused_by_loader_and_probe(home, isolation, caplog):
    from plugins.context_engine import discover_context_engines, load_context_engine

    name = "recalledctx"
    marker = _write_context_engine(home, name)
    _recall(home, name)
    _config(home, kind="context", selected=name, isolation=isolation)
    try:
        with caplog.at_level(logging.WARNING):
            assert load_context_engine(name) is None
            row = next((row for row in discover_context_engines() if row[0] == name), None)
            assert row is not None and row[2] is False
        assert not marker.exists()
        assert "removed from the Hermes plugin catalog" in caplog.text
    finally:
        if isolation == "host":
            _shutdown_host()


@pytest.mark.platforms("any")
@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_recalled_cron_provider_is_refused_by_loader_and_probe(home, isolation, caplog):
    from plugins.cron_providers import discover_cron_schedulers, load_cron_scheduler

    name = "recalledcron"
    marker = _write_cron_plugin(home, name)
    _recall(home, name)
    _config(home, kind="cron", selected=name, isolation=isolation)
    try:
        with caplog.at_level(logging.WARNING):
            assert load_cron_scheduler(name) is None
            row = next((row for row in discover_cron_schedulers() if row[0] == name), None)
            assert row is not None and row[2] is False
        assert not marker.exists()
        assert "removed from the Hermes plugin catalog" in caplog.text
    finally:
        if isolation == "host":
            _shutdown_host()


@pytest.mark.platforms("any")
@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_recalled_computer_use_provider_is_refused_by_loader_and_active_path(home, isolation, caplog):
    from plugins.computer_use import get_active_provider, load_computer_use_provider

    name = "recalledcu"
    marker = _write_computer_use_plugin(home, name)
    _recall(home, name)
    _config(home, kind="computer_use", selected=name, isolation=isolation)
    try:
        with caplog.at_level(logging.WARNING):
            assert load_computer_use_provider(name) is None
            with pytest.raises(LookupError):
                get_active_provider()
        assert not marker.exists()
        assert "removed from the Hermes plugin catalog" in caplog.text
    finally:
        if isolation == "host":
            _shutdown_host()


@pytest.mark.platforms("any")
@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_recalled_memory_provider_config_schema_is_refused(home, isolation, caplog, monkeypatch):
    from plugins.memory import config_schema
    from plugins.memory.config_schema import get_provider_config_schema

    name = "recalledmemcfg"
    marker = _write_memory_schema_plugin(home, name)
    _recall(home, name)
    _config(home, kind="memory", selected=name, isolation=isolation)
    monkeypatch.setattr(config_schema, "_SCHEMA_CACHE", {})
    try:
        with caplog.at_level(logging.WARNING):
            assert get_provider_config_schema(name) is None
        assert not marker.exists()
        assert not config_schema._SCHEMA_CACHE
        assert "removed from the Hermes plugin catalog" in caplog.text
    finally:
        if isolation == "host":
            _shutdown_host()


def test_allow_removed_cron_provider_still_loads(home):
    from hermes_cli import plugins_cmd
    from plugins.cron_providers import load_cron_scheduler

    name = "exemptcron"
    marker = _write_cron_plugin(home, name)
    plugins_cmd._write_install_metadata({name: {"source": f"file:///src/{name}", "allow_removed": True}})
    _recall(home, name)
    _config(home, kind="cron", selected=name)

    provider = load_cron_scheduler(name)
    assert provider is not None and provider.name == name
    assert marker.exists()


def test_allow_removed_computer_use_provider_still_loads(home):
    from hermes_cli import plugins_cmd
    from plugins.computer_use import load_computer_use_provider

    name = "exemptcu"
    marker = _write_computer_use_plugin(home, name)
    plugins_cmd._write_install_metadata({name: {"source": f"file:///src/{name}", "allow_removed": True}})
    _recall(home, name)
    _config(home, kind="computer_use", selected=name)

    provider = load_computer_use_provider(name)
    assert provider is not None and provider.name == name
    assert marker.exists()


def test_allow_removed_memory_provider_config_schema_still_loads(home, monkeypatch):
    from hermes_cli import plugins_cmd
    from plugins.memory import config_schema
    from plugins.memory.config_schema import get_provider_config_schema

    name = "exemptmemcfg"
    marker = _write_memory_schema_plugin(home, name)
    plugins_cmd._write_install_metadata({name: {"source": f"file:///src/{name}", "allow_removed": True}})
    _recall(home, name)
    _config(home, kind="memory", selected=name)
    monkeypatch.setattr(config_schema, "_SCHEMA_CACHE", {})

    schema = get_provider_config_schema(name)
    assert schema is not None and schema.name == name
    assert marker.exists()


def test_allow_removed_memory_provider_still_loads(home):
    from hermes_cli import plugins_cmd
    from plugins.memory import load_memory_provider

    name = "exemptmem"
    marker = _write_memory_plugin(home, name)
    plugins_cmd._write_install_metadata({name: {"source": f"file:///src/{name}", "allow_removed": True}})
    _recall(home, name)
    _config(home, kind="memory", selected=name)

    provider = load_memory_provider(name, register_skills=False)
    assert provider is not None and provider.name == name
    assert marker.exists()


def test_allow_removed_context_engine_still_loads(home):
    from hermes_cli import plugins_cmd
    from plugins.context_engine import load_context_engine

    name = "exemptctx"
    marker = _write_context_engine(home, name)
    plugins_cmd._write_install_metadata({name: {"source": f"file:///src/{name}", "allow_removed": True}})
    _recall(home, name)
    _config(home, kind="context", selected=name)

    engine = load_context_engine(name)
    assert engine is not None and engine.name == name
    assert marker.exists()
