"""Bounded chunked staging for large in-place compaction message inserts.

A compression commit inserts its compacted transcript in one ``BEGIN IMMEDIATE`` transaction
under the per-store writer mutex. On long chats that single insert (plus FTS triggers) held the
mutex 15-36 s (2026-12-31 incident: 04:32, 05:41, 08:03, 08:09), stalling every other writer.
Large insert batches are now staged into a hidden session in short chunks, each its own
committed transaction, and a short final transaction archives the old rows and moves the staged
rows onto the target session atomically with the state transition. Readers of the target never
see a partial compaction; a crash before the final transaction leaves the target untouched and
a hidden staging session that is cleaned on the next open/compaction.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

# Bounded lock-hold targets: rows / payload bytes / elapsed seconds per staging transaction.
_CHUNK_ROWS = 24
_CHUNK_BYTES = 180 * 1024
_CHUNK_SECONDS = 2.0
# Below these sizes one atomic transaction is cheaper and keeps the existing fast path.
_STAGE_MIN_BYTES = 256 * 1024
_STAGE_MIN_ROWS = 128
_STAGE_PREFIX = "__compaction_stage__"


def _message_bytes(msg: Any) -> int:
    if not isinstance(msg, dict):
        return 64
    size = 64
    for key in ("content", "api_content", "reasoning", "reasoning_content", "reasoning_details",
                "codex_reasoning_items", "codex_message_items", "tool_calls", "display_metadata"):
        value = msg.get(key)
        if isinstance(value, str):
            size += len(value)
        elif value is not None:
            size += len(str(value))
    return size


def should_stage_compaction(messages: list[dict[str, Any]]) -> bool:
    """Whether this insert batch is large enough to warrant chunked staging."""
    if not messages:
        return False
    if len(messages) >= _STAGE_MIN_ROWS:
        return True
    if len(messages) < 2:
        return False
    from session_rules.turns import ABSORBED_MESSAGE_UIDS
    if any(isinstance(m, dict) and m.get(ABSORBED_MESSAGE_UIDS) for m in messages):
        return False  # repaired-reply display copies need the atomic insert's interleaving
    return sum(_message_bytes(m) for m in messages) >= _STAGE_MIN_BYTES


def _chunks(messages: list[dict[str, Any]]):
    chunk: list[dict[str, Any]] = []
    size = 0
    started = time.monotonic()
    for msg in messages:
        mbytes = _message_bytes(msg)
        if chunk and (len(chunk) >= _CHUNK_ROWS or size + mbytes > _CHUNK_BYTES
                      or (time.monotonic() - started) >= _CHUNK_SECONDS):
            yield chunk
            chunk, size, started = [], 0, time.monotonic()
        chunk.append(msg)
        size += mbytes
    if chunk:
        yield chunk


def _stage_timestamp_plan(conn, target_session_id: str, messages: list[dict[str, Any]], *,
                          watermark: Optional[int], tail_count: int,
                          covered_ids: Optional[list[int]]) -> tuple[Optional[float], Optional[float], list[int]]:
    rows = conn.execute(
        "SELECT id, timestamp FROM messages WHERE session_id = ? AND active = 1 ORDER BY id",
        (target_session_id,)).fetchall()
    ids = [int(row["id"]) for row in rows]
    if covered_ids is not None:
        covered = set(int(i) for i in covered_ids)
        base = [rid for rid in ids if rid in covered]
    elif watermark is not None:
        base = [rid for rid in ids if rid <= int(watermark)]
    else:
        base = list(ids)
    if tail_count > 0 and base:
        base = base[:-min(int(tail_count), len(base))]
    stamps = {int(row["id"]): row["timestamp"] for row in rows}
    last_summarised_ts = max((stamps[rid] for rid in base if stamps.get(rid) is not None), default=None)
    clone_ids = [rid for rid in ids if rid not in set(base)]
    cloned_after_ts = min((stamps[rid] for rid in clone_ids if stamps.get(rid) is not None), default=None)
    return last_summarised_ts, cloned_after_ts, clone_ids


def _create_staging_session(holder, target_session_id: str, *,
                            source: Optional[str] = None,
                            model_config: Optional[str] = None) -> str:
    staging_id = _STAGE_PREFIX + uuid.uuid4().hex
    def write(conn):
        row = conn.execute(
            "SELECT source, created_source, model_config FROM sessions WHERE id = ?",
            (target_session_id,)).fetchone()
        row_source = source or (row["source"] if row is not None and row["source"] else "cli")
        created_source = row["created_source"] if row is not None else None
        row_model_config = model_config if model_config is not None else (row["model_config"] if row is not None else None)
        if isinstance(row_model_config, dict):
            base_config = {}
            if row is not None and row["model_config"]:
                try:
                    base_config = json.loads(row["model_config"]) or {}
                except (TypeError, ValueError):
                    base_config = {}
            row_model_config = json.dumps({**base_config, **row_model_config})
        conn.execute(
            "INSERT INTO sessions(id, source, created_source, model_config, hidden, started_at) "
            "VALUES(?, ?, ?, ?, 1, ?)",
            (staging_id, row_source, created_source, row_model_config, time.time()))
    holder._execute_write(write)
    return staging_id


def _drop_staged_rows(holder, staging_id: str) -> None:
    try:
        def write(conn):
            conn.execute("DELETE FROM messages WHERE session_id = ?", (staging_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (staging_id,))
        holder._execute_write(write)
    except Exception:  # health: allow BLE001 S110 -- best-effort cleanup must not hide the original failure
        pass


def cleanup_staged_sessions(holder) -> None:
    """Drop hidden staging sessions left by a crash mid-staging (target rows untouched)."""
    try:
        with holder._read_ctx() as conn:
            ids = [row[0] for row in conn.execute(
                "SELECT id FROM sessions WHERE id LIKE ?", (_STAGE_PREFIX + "%",)).fetchall()]
        for staging_id in ids:
            _drop_staged_rows(holder, staging_id)
    except Exception:  # health: allow BLE001 S110 -- cleanup is best-effort maintenance
        pass


def stage_compaction_messages(holder, target_session_id: str, messages: list[dict[str, Any]], *,
                              watermark: Optional[int] = None, tail_count: int = 0,
                              covered_ids: Optional[list[int]] = None,
                              staging_source: Optional[str] = None,
                              staging_model_config: Optional[Any] = None,
                              carry_parent_ts: bool = False,
                              parent_tail_ids: Optional[list[int]] = None) -> Optional[dict[str, Any]]:
    """Insert *messages* into a hidden staging session in bounded committed chunks.

    Returns a stage record for :func:`install_staged_messages`, or ``None`` when this batch
    should take the ordinary single-transaction path. ``carry_parent_ts`` mirrors rotation
    publication (``_carry_parent_timestamps`` + summary timestamp against ``parent_tail_ids``).
    """
    if not should_stage_compaction(messages):
        return None
    cleanup_staged_sessions(holder)
    from persistence.sqlite.conversation._store.compaction_display import carried_text
    from persistence.sqlite.conversation._store.messages import _execute_transcript_write, _insert_message_rows
    from persistence.sqlite.conversation._store.messages_sql import _min_timestamp, _stamp_compaction_summary_timestamps
    from persistence.sqlite.conversation._store.uid_carry import (
        _carry_parent_timestamps, _carry_uid_timestamps, recover_legacy_carry_uids,
    )
    staging_id = None
    try:
        with holder._read_ctx() as conn:
            originals = carried_text(conn, target_session_id, messages)
            if carry_parent_ts:
                _carry_parent_timestamps(holder, conn, target_session_id, messages)
                _stamp_compaction_summary_timestamps(messages, cloned_after_ts=_min_timestamp(conn, parent_tail_ids or []))
            else:
                recover_legacy_carry_uids(holder, conn, target_session_id, messages, watermark)
                last_ts, cloned_after_ts, clone_ids = _stage_timestamp_plan(
                    conn, target_session_id, messages, watermark=watermark, tail_count=tail_count,
                    covered_ids=covered_ids)
                _carry_uid_timestamps(holder, conn, target_session_id, messages, exclude_ids=clone_ids)
                _stamp_compaction_summary_timestamps(messages, last_ts, cloned_after_ts)
        staging_id = _create_staging_session(holder, target_session_id,
            source=staging_source, model_config=staging_model_config)
        chunks = list(_chunks(messages))
        shared_index: dict[str, Any] = {} if len(chunks) > 1 else {}
        inserted = tool_calls_total = 0
        for idx, chunk in enumerate(chunks):
            def write_chunk(conn, chunk=chunk):
                return _insert_message_rows(
                    holder, conn, staging_id, chunk, originals=originals,
                    prune_checkpoints=False, batch_index=shared_index, seed_tail=False)
            count, calls = _execute_transcript_write(
                holder, write_chunk, chunk, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)
            inserted += count
            tool_calls_total += calls
        return {"staging_id": staging_id, "inserted": inserted, "tool_calls": tool_calls_total,
                "messages": messages}
    except BaseException:
        if staging_id is not None:
            _drop_staged_rows(holder, staging_id)
        raise


def install_staged_messages(holder, conn, target_session_id: str, stage: dict[str, Any],
                            messages: list[dict[str, Any]]) -> tuple[int, int]:
    """Move staged rows onto *target_session_id* inside the compaction's final transaction."""
    from persistence.sqlite.conversation._store.messages import _prune_shadowed_checkpoints
    staging_id = stage["staging_id"]
    conn.execute("UPDATE messages SET session_id = ? WHERE session_id = ?",
                 (target_session_id, staging_id))
    conn.execute("DELETE FROM sessions WHERE id = ?", (staging_id,))
    _prune_shadowed_checkpoints(holder, conn, target_session_id, messages)
    return int(stage["inserted"]), int(stage["tool_calls"])


def drop_staged_messages(holder, stage: Optional[dict[str, Any]]) -> None:
    if stage is not None:
        _drop_staged_rows(holder, stage["staging_id"])
