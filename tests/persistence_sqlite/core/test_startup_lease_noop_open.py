"""A no-op state.db open must not leave the startup watchdog honoring a long migration lease."""
from __future__ import annotations

import time

import hermes_startup_watchdog as sw
from persistence.sqlite._holder import StoreHolder


def _threadless_handle(monkeypatch):
    handle = sw.StartupWatchdogHandle(timeout_s=300.0, exit_code=75)
    monkeypatch.setattr(sw, "_handle", handle)
    return handle


def test_current_schema_open_takes_no_startup_lease(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    StoreHolder(db_path=path).close()  # establish the current schema without a watchdog
    handle = _threadless_handle(monkeypatch)
    StoreHolder(db_path=path).close()
    assert handle._lease_count == 0
    assert handle._lease_until == 0.0


def test_migrating_open_releases_its_lease_when_finished(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    holder = StoreHolder(db_path=path)
    holder._execute_write(lambda conn: conn.execute("UPDATE schema_version SET version = 34"))
    holder.close()
    handle = _threadless_handle(monkeypatch)
    StoreHolder(db_path=path).close()
    assert handle._lease_count > 0
    assert handle._lease_until <= time.monotonic()
