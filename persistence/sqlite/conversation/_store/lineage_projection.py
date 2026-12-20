"""Lightweight rows for the shared compression-lineage display fold."""

from __future__ import annotations

from collections import Counter

from persistence.sqlite.conversation._store.messages import (
    _REPLAY_FRAME_GATE, _REPLAY_FRAME_SCAN, _display_dedupe_key, _display_identity,
)
from persistence.sqlite.conversation._store.messages_sql import _lineage_rows_sql
from persistence.sqlite.conversation._store.sql_common import _id_chunks, _placeholders
from session_rules.turns import INFLIGHT_TASK_RESTATEMENT, STEER_DISPLAY_KIND


# The replay header can follow a NUL-prefixed JSON marker. SQLite's text substr stops at NUL.
_COLUMNS = (
    "id, session_id, role, timestamp, display_kind, display_metadata, display_identity, display_order, "
    "active, compacted, message_uid, absorbed_message_uids, _compressed_summary, "
    f"CASE WHEN role = 'user' THEN substr(CAST(content AS BLOB), 1, {4 * _REPLAY_FRAME_SCAN}) END AS prefix"
)


def _needs_body(row, *, users_only):
    if row["_compressed_summary"] or row["display_kind"] == STEER_DISPLAY_KIND:
        return True
    if row["role"] != "user":
        return False
    return (users_only or _REPLAY_FRAME_GATE.encode() in (row["prefix"] or b"")
            or INFLIGHT_TASK_RESTATEMENT in (row["display_metadata"] or ""))


def read_identities(holder, conn, session_ids, *, display, active_clause, users_only=False):
    """Fetch bodies only for ambiguous copies, legacy keys, carriers and requested prompt previews.

    A display key always contains the timestamp. A legacy row alone on its tick cannot match
    another key. Rewritten tool outputs and stripped text copies need a content comparison
    only when occurrences of the same uid on that tick have different identities.
    """
    clause = "" if display else active_clause
    if users_only:
        clause += " AND (role = 'user' OR (active = 0 AND compacted = 0))"
    rows = [dict(r) for r in conn.execute(*_lineage_rows_sql(_COLUMNS, session_ids, clause))]
    ticks = Counter((r["role"], r["timestamp"]) for r in rows)
    copies = {}
    needed = {}
    for row in rows:
        row["content"] = row["tool_calls"] = None
        tick = (row["role"], row["timestamp"])
        if _needs_body(row, users_only=users_only) or (not row["display_identity"] and ticks[tick] > 1):
            needed[row["id"]] = row
        del row["prefix"]
        if not row["message_uid"] or not (row["active"] or row["compacted"]):
            continue
        if ticks[tick] > 1 and (display or row["role"] == "tool"):
            copies.setdefault((*tick, row["message_uid"]), []).append(row)
    for group in copies.values():
        if len(group) > 1 and (len({r["display_identity"] for r in group}) > 1
                               or any(r["id"] in needed for r in group)):
            needed.update((r["id"], r) for r in group)
    for chunk in _id_chunks(needed):
        for body in conn.execute(
                "SELECT id, content, tool_call_id, tool_calls, tool_name, "
                f"CASE WHEN display_kind = '{STEER_DISPLAY_KIND}' THEN api_content END AS api_content "
                f"FROM messages WHERE id IN ({_placeholders(chunk)})", chunk):
            row = needed[body["id"]]
            row.update(body)
            row["display_identity"] = _display_identity(_display_dedupe_key(holder, row))
    return rows
