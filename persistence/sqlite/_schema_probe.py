"""Startup probes deciding whether a state.db open needs the long migration lease.

Kept out of ``_schema.py`` to keep that module under its file-size cap. All probes are
read-only and import the schema helpers lazily (``_schema`` is fully loaded before an open
calls them).
"""

from __future__ import annotations

import functools
import re
import sqlite3

_CREATE_OBJECT = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?(TABLE|INDEX|TRIGGER)\s+IF\s+NOT\s+EXISTS\s+"
    r"[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)


@functools.cache
def _expected_schema_objects() -> frozenset[tuple[str, str]]:
    """Every ``(type, name)`` object the open's ``CREATE ... IF NOT EXISTS`` DDL recreates."""
    from persistence.sqlite._schema_ddl import (
        DEFERRED_INDEX_SQL, LOCAL_LINEAGE_INDEX_SQL, LOCAL_POLICY_TARGET_INDEX_SQL,
        LOCAL_RECEIPT_TARGET_INDEX_SQL, SCHEMA_SQL, SESSIONS_LIST_REVISION_SQL,
    )
    scripts = (
        SCHEMA_SQL, SESSIONS_LIST_REVISION_SQL, DEFERRED_INDEX_SQL,
        LOCAL_LINEAGE_INDEX_SQL, LOCAL_POLICY_TARGET_INDEX_SQL, LOCAL_RECEIPT_TARGET_INDEX_SQL,
    )
    expected = {(kind.lower(), name) for ddl in scripts for kind, name in _CREATE_OBJECT.findall(ddl)}
    # Created by direct statements in _init_schema/_ensure_unique_title_index, not in a DDL script.
    expected.update({("index", "idx_messages_platform_msg_id"), ("index", "idx_sessions_title_unique")})
    return frozenset(expected)


def _schema_objects_needed(cursor: sqlite3.Cursor) -> bool:
    """Whether the open would recreate a missing table/index/trigger or add a missing column."""
    from persistence.sqlite._schema_ddl import declared_columns
    try:
        live = {
            (kind.lower(), name)
            for kind, name in cursor.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index', 'trigger')")
            if not name.startswith("sqlite_")
        }
        if any(obj not in live for obj in _expected_schema_objects()):
            return True
        for table, columns in declared_columns().items():
            info = cursor.execute(f'PRAGMA table_info("{table}")').fetchall()
            if not info:
                return True  # expected table is missing
            live_cols = {row[1] for row in info}
            if any(column not in live_cols for column in columns):
                return True
    except sqlite3.OperationalError:
        return True
    return False


def _fts_startup_work_needed(cursor: sqlite3.Cursor) -> bool:
    """Whether ``_init_fts`` would run trigger repair/rebuild or layout work on this open."""
    from persistence.sqlite._schema import (
        _FTS_BASE_TRIGGERS, _FTS_TRIGRAM_TRIGGERS, _db_has_legacy_inline_fts,
        _db_has_trigram_tool_calls_projection, _db_needs_fts_storage_upgrade,
        _fts_index_is_misaligned_source, _fts_triggers_missing, _fts_update_trigger_needs_narrowing,
        base_index_recognised, base_source_view_is_stale, fts_layout_current,
    )
    try:
        legacy = _db_has_legacy_inline_fts(cursor)
        if legacy or _db_has_trigram_tool_calls_projection(cursor) or _db_needs_fts_storage_upgrade(cursor):
            return True
        if not fts_layout_current(cursor):
            return True
        for family in ("messages_fts", "messages_fts_trigram"):
            live = cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? AND sql LIKE 'CREATE VIRTUAL TABLE%'",
                (family,)).fetchone()
            if live is None:
                return True  # missing index family: _init_fts recreates/rebuilds it (and drops orphan shadows)
        if _fts_triggers_missing(cursor, _FTS_BASE_TRIGGERS) or _fts_triggers_missing(cursor, _FTS_TRIGRAM_TRIGGERS):
            return True
        if not legacy and base_index_recognised(cursor) and (
                base_source_view_is_stale(cursor) or _fts_index_is_misaligned_source(cursor)):
            return True
        rows = cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name IN "
            "('messages_fts_update', 'messages_fts_trigram_update')").fetchall()
        if any(_fts_update_trigger_needs_narrowing(row[1]) for row in rows):
            return True
    except sqlite3.OperationalError:
        return True
    return False


def _schema_repairs_needed(cursor: sqlite3.Cursor) -> bool:
    """Whether the open would run table-shape / row repairs or create the title index."""
    from persistence.sqlite._schema import _live_pk_columns, _sql_json_extract
    try:
        pk_cols = _live_pk_columns(cursor, "gateway_routing")
        if pk_cols is not None and pk_cols != ["scope", "session_key"]:
            return True
        pk_cols = _live_pk_columns(cursor, "session_model_usage")
        if pk_cols is not None and "task" not in pk_cols:
            return True
        polluted = (
            "session_key IS NOT NULL AND session_key != '' AND json_valid(model_config) "
            f"AND {_sql_json_extract('model_config', '$._delegate_from')} IS NOT NULL "
            f"AND {_sql_json_extract('model_config', '$._reset_from')} IS NOT NULL"
        )
        if cursor.execute(f"SELECT 1 FROM sessions WHERE {polluted} LIMIT 1").fetchone() is not None:
            return True
        if cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_sessions_title_unique'").fetchone() is None:
            return True
    except sqlite3.OperationalError:
        return True
    return False


def schema_lease_needed(cursor: sqlite3.Cursor) -> bool:
    """Whether this open can do schema/FTS data work (and needs the long startup lease).

    A store already at ``SCHEMA_VERSION`` with the current FTS layout and triggers, a finished
    uid backfill and refusal repair, and no table/title repair pending runs only idempotent
    probes; the 600 s lease kept the startup watchdog honoring it for minutes after a no-op open.
    """
    from persistence.sqlite._schema import (
        FTS_STALE_KEY, FTS_STORAGE_VERSION, SCHEMA_VERSION, _MESSAGE_UID_BACKFILL_DONE, _meta_row,
    )
    from persistence.sqlite.conversation._store.legacy_refusal import LEGACY_REFUSAL_REPAIR_DONE
    try:
        row = cursor.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return True  # fresh/legacy store: DDL creates the version table
    if row is None or row[0] < SCHEMA_VERSION:
        return True
    if _meta_row(cursor, FTS_STALE_KEY) is not None or _meta_row(cursor, "fts_rebuild_high_water") is not None:
        return True
    stamp = _meta_row(cursor, "fts_storage_version")
    if stamp is None or str(stamp[0]) != str(FTS_STORAGE_VERSION):
        return True
    if _meta_row(cursor, _MESSAGE_UID_BACKFILL_DONE) is None:
        return True
    if _meta_row(cursor, LEGACY_REFUSAL_REPAIR_DONE) is None:
        return True
    return _schema_repairs_needed(cursor) or _schema_objects_needed(cursor) or _fts_startup_work_needed(cursor)
