"""A no-op state.db open must not leave the startup watchdog honoring a long migration lease."""
from __future__ import annotations

import time

import pytest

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


def test_missing_fts_trigger_open_takes_and_releases_startup_lease(tmp_path, monkeypatch):
    """Dropping an FTS trigger requires the startup rebuild lease even on a current schema."""
    path = tmp_path / "state.db"
    holder = StoreHolder(db_path=path)
    holder._execute_write(lambda conn: conn.execute("DROP TRIGGER messages_fts_insert"))
    holder.close()
    handle = _threadless_handle(monkeypatch)
    reopened = StoreHolder(db_path=path)
    try:
        assert handle._lease_count > 0
        assert handle._lease_until <= time.monotonic()
        with reopened._read_ctx() as conn:
            trigger = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='messages_fts_insert'").fetchone()
        assert trigger is not None, "the missing FTS trigger was not repaired"
    finally:
        reopened.close()


@pytest.mark.parametrize("kind,name", [
    ("index", "idx_messages_platform_msg_id"),  # created directly by _init_schema
    ("index", "idx_sessions_started"),          # from SCHEMA_SQL
    ("index", "idx_messages_display_page"),     # from DEFERRED_INDEX_SQL
    ("trigger", "messages_display_order_insert"),
    ("table", "gateway_hygiene_state"),
])
def test_any_missing_schema_object_open_takes_and_releases_startup_lease(tmp_path, monkeypatch, kind, name):
    """A dropped table/index/trigger is a schema repair: the open must own the startup lease."""
    path = tmp_path / "state.db"
    holder = StoreHolder(db_path=path)
    holder._execute_write(lambda conn: conn.execute(f"DROP {kind.upper()} {name}"))
    holder.close()
    handle = _threadless_handle(monkeypatch)
    reopened = StoreHolder(db_path=path)
    try:
        assert handle._lease_count > 0
        assert handle._lease_until <= time.monotonic()
        with reopened._read_ctx() as conn:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?", (kind, name)).fetchone()
        assert found is not None, f"the missing {kind} {name} was not repaired"
    finally:
        reopened.close()
