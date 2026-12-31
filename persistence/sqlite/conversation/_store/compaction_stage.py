"""Bounded chunked staging for large in-place compaction message inserts.

A compression commit inserts its compacted transcript in one ``BEGIN IMMEDIATE`` transaction
under the per-store writer mutex. On long chats that single insert (plus FTS triggers) held the
mutex 15-36 s (2026-12-31 incident: 04:32, 05:41, 08:03, 08:09), stalling every other writer.
Large insert batches are now staged into a hidden session in short chunks, each its own
committed transaction, and a short final transaction archives the old rows and moves the staged
rows onto the target session atomically with the state transition. Readers of the target never
see a partial compaction; a crash before the final transaction leaves the target untouched and
a hidden staging session that is cleaned on the next open/compaction.

Each staging session is owned by the process that created it (an ``owner`` record in
``state_meta`` plus an in-process live set). Cleanup only drops stages whose owner is provably
gone or that this process is no longer running, so a concurrent compaction in this or another
process never loses its in-flight staged rows. The final install verifies that every staged row
is still present before moving it; a missing stage aborts the whole transaction instead of
silently publishing an empty transcript.
"""

from __future__ import annotations

import json
import os
import threading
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
_STAGE_META_PREFIX = "compaction_stage:"

# Staging sessions this process is currently filling. Cleanup must never touch them even if a
# probe cannot tell the owner is alive (and the owner record alone cannot tell a live thread in
# this process from an orphan left by an abandoned one).
_LIVE_STAGES: set[str] = set()
_LIVE_STAGES_LOCK = threading.Lock()

# The stage a worker receipt transaction may install (set around apply_worker_receipt's write).
_WORKER_STAGE = threading.local()


class CompactionStageLostError(RuntimeError):
    """A staged compaction lost its hidden staging session/rows before the final move."""


def _stage_meta_key(staging_id: str) -> str:
    return _STAGE_META_PREFIX + staging_id


def _owner_holder() -> str:
    from process_identity import holder_namespace_token
    return f"pid={os.getpid()}{holder_namespace_token()}"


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


def _contains_absorbed_messages(messages: list[dict[str, Any]]) -> bool:
    from session_rules.turns import ABSORBED_MESSAGE_UIDS
    return any(isinstance(m, dict) and m.get(ABSORBED_MESSAGE_UIDS) for m in messages)


def should_stage_compaction(messages: list[dict[str, Any]]) -> bool:
    """Whether this insert batch is large enough to warrant chunked staging."""
    if not messages:
        return False
    if _contains_absorbed_messages(messages):
        return False  # repaired-reply display copies need the atomic insert's interleaving (and row ids)
    if len(messages) >= _STAGE_MIN_ROWS:
        return True
    if len(messages) < 2:
        return False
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
    owner = _owner_holder()
    with _LIVE_STAGES_LOCK:
        _LIVE_STAGES.add(staging_id)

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
        conn.execute(
            "INSERT INTO state_meta(key, value) VALUES(?, ?)",
            (_stage_meta_key(staging_id), json.dumps({"owner": owner, "created": time.time(),
                                                      "target": target_session_id})))

    try:
        holder._execute_write(write)
    except BaseException:
        _unregister_stage(staging_id)
        raise
    return staging_id


def _unregister_stage(staging_id: Optional[str]) -> None:
    if staging_id is None:
        return
    with _LIVE_STAGES_LOCK:
        _LIVE_STAGES.discard(staging_id)


def _drop_staged_rows(holder, staging_id: str) -> None:
    try:
        def write(conn):
            conn.execute("DELETE FROM messages WHERE session_id = ?", (staging_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (staging_id,))
            conn.execute("DELETE FROM state_meta WHERE key = ?", (_stage_meta_key(staging_id),))
        holder._execute_write(write)
    except Exception:  # health: allow BLE001 S110 -- best-effort cleanup must not hide the original failure
        pass
    _unregister_stage(staging_id)


def _stage_is_live(staging_id: str, meta_value: Optional[str]) -> bool:
    """Whether *staging_id* is an in-flight stage whose owner is still running."""
    with _LIVE_STAGES_LOCK:
        if staging_id in _LIVE_STAGES:
            return True
    if not meta_value:
        return False  # pre-ownership or crash leftover with no owner record: orphan
    try:
        meta = json.loads(meta_value)
    except (TypeError, ValueError):
        return False
    owner = meta.get("owner") if isinstance(meta, dict) else None
    if not isinstance(owner, str) or not owner:
        return False
    current = _owner_holder()
    if owner == current:
        return False  # same process, not in the live set: an orphaned stage, never a live one
    try:
        from process_identity import holder_process_is_dead
        return not holder_process_is_dead(owner)
    except Exception:  # health: allow BLE001 -- probe doubt keeps the stage (never delete live rows)
        return True


def cleanup_staged_sessions(holder) -> None:
    """Drop hidden staging sessions left by a crash mid-staging (target rows untouched).

    Only orphaned stages are removed: a stage owned by another live process, or one currently
    in flight in this process, is kept so concurrent compactions cannot destroy each other's
    staged transcript.
    """
    try:
        with holder._read_ctx() as conn:
            ids = [row[0] for row in conn.execute(
                "SELECT id FROM sessions WHERE id GLOB ?", (_STAGE_PREFIX + "*",)).fetchall()]
            meta_rows = conn.execute(
                "SELECT key, value FROM state_meta WHERE key GLOB ?", (_STAGE_META_PREFIX + "*",)).fetchall()
        meta = {str(key)[len(_STAGE_META_PREFIX):]: value for key, value in meta_rows}
        for staging_id in ids:
            if _stage_is_live(staging_id, meta.get(staging_id)):
                continue
            _drop_staged_rows(holder, staging_id)
        # Drop ownership records whose staging session is already gone; live stages keep theirs.
        for staging_id, value in meta.items():
            if staging_id in set(ids) or _stage_is_live(staging_id, value):
                continue
            try:
                holder._execute_write(lambda conn, sid=staging_id: conn.execute(
                    "DELETE FROM state_meta WHERE key = ?", (_stage_meta_key(sid),)))
            except Exception:  # health: allow BLE001 S110 -- metadata cleanup is best-effort
                pass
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

    All timestamp/uid/stamp mutations for staging run on shallow copies: the caller's message
    dicts keep their ``_row_id``/timestamp/uid until the final transaction, so its staleness
    checks (``refuse_stale_replacements``, held-row CAS, repaired-reply matching and merged-tail
    accounting) still read the caller's original parent identities.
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
    # Shallow copy: staging only assigns/reads top-level keys, so nested payload values (content
    # strings, tool_calls lists) are shared read-only and the caller dict stays pristine.
    working = [dict(msg) if isinstance(msg, dict) else msg for msg in messages]
    staging_id = None
    try:
        with holder._read_ctx() as conn:
            originals = carried_text(conn, target_session_id, working)
            if carry_parent_ts:
                _carry_parent_timestamps(holder, conn, target_session_id, working)
                _stamp_compaction_summary_timestamps(working, cloned_after_ts=_min_timestamp(conn, parent_tail_ids or []))
            else:
                recover_legacy_carry_uids(holder, conn, target_session_id, working, watermark)
                last_ts, cloned_after_ts, clone_ids = _stage_timestamp_plan(
                    conn, target_session_id, working, watermark=watermark, tail_count=tail_count,
                    covered_ids=covered_ids)
                _carry_uid_timestamps(holder, conn, target_session_id, working, exclude_ids=clone_ids)
                _stamp_compaction_summary_timestamps(working, last_ts, cloned_after_ts)
        staging_id = _create_staging_session(holder, target_session_id,
            source=staging_source, model_config=staging_model_config)
        chunks = list(_chunks(working))
        shared_index: dict[str, Any] = {}
        inserted = tool_calls_total = 0
        for chunk in chunks:
            def write_chunk(conn, chunk=chunk):
                return _insert_message_rows(
                    holder, conn, staging_id, chunk, originals=originals,
                    prune_checkpoints=False, batch_index=shared_index, seed_tail=False)
            count, calls = _execute_transcript_write(
                holder, write_chunk, chunk, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)
            inserted += count
            tool_calls_total += calls
        return {"staging_id": staging_id, "inserted": inserted, "tool_calls": tool_calls_total,
                "messages": messages, "staged_messages": working,
                "target_session_id": target_session_id, "installed": False}
    except BaseException:
        if staging_id is not None:
            _drop_staged_rows(holder, staging_id)
        raise


def _sync_staged_row(conn, holder, staging_id: str, target_session_id: str, messages: list[dict[str, Any]],
                     stage: dict[str, Any], originals: Optional[dict] = None) -> None:
    """Reconcile staged rows with the final transaction's exact timestamps/metadata."""
    from persistence.sqlite.conversation._store.messages import _encode_display_metadata
    from persistence.sqlite.conversation._store.messages_sql import _coerce_timestamp
    from session_rules.turns import MESSAGE_UID, TOOL_CALL_UID, TOOL_CALL_UIDS, STEER_DISPLAY_KIND, message_uid_or_none
    from persistence.sqlite.conversation._store.rules import DB_ROW_SNAPSHOT

    staged_messages = stage.get("staged_messages") or []
    if len(staged_messages) != len(messages):
        raise CompactionStageLostError(f"staged compaction for {target_session_id} has a mismatched message batch")
    rows = {int(row["id"]): row for row in conn.execute(
        "SELECT id, timestamp, display_metadata, message_uid, tool_call_uids, tool_call_uid, content "
        "FROM messages WHERE session_id = ?", (staging_id,)).fetchall()}
    if len(rows) != len(staged_messages):
        raise CompactionStageLostError(
            f"staged compaction for {target_session_id} lost rows before the commit ({len(rows)}/{len(staged_messages)})")
    for msg, staged in zip(messages, staged_messages):
        if not isinstance(msg, dict) or not isinstance(staged, dict):
            continue
        row_id = staged.get("_row_id")
        if not isinstance(row_id, int) or row_id not in rows:
            raise CompactionStageLostError(
                f"staged compaction for {target_session_id} lost its staged row before the commit")
        row = rows[row_id]
        # Timestamp: the final transaction's stamp (or the staged insert's stamp when the final
        # txn left it as-is) is authoritative; update the staged row when they differ.
        ts = msg.get("timestamp")
        if ts is None:
            ts = staged.get("timestamp")
            msg["timestamp"] = ts
        else:
            ts = _coerce_timestamp(ts, staged.get("timestamp"))
            if ts != msg.get("timestamp"):
                msg["timestamp"] = ts
        if ts is not None and row["timestamp"] != ts:
            conn.execute("UPDATE messages SET timestamp = ? WHERE id = ?", (ts, row_id))
        # Display metadata may be set by the final transaction (repaired replies / edits).
        if "display_metadata" in msg and msg.get("display_metadata") != staged.get("display_metadata"):
            encoded = _encode_display_metadata(msg.get("display_metadata"))
            if encoded != row["display_metadata"]:
                conn.execute("UPDATE messages SET display_metadata = ? WHERE id = ?", (encoded, row_id))
        # Durable originals (whitespace restore) may have changed between staging and commit.
        if originals and (uid := message_uid_or_none(msg) or message_uid_or_none(staged)):
            original = originals.get(uid)
            if original is not None and original["role"] == msg.get("role") and original["timestamp"] == ts \
                    and original["display_kind"] == msg.get("display_kind") and original["display_kind"] != STEER_DISPLAY_KIND \
                    and not msg.get("_compressed_summary") and not msg.get("tool_calls") \
                    and isinstance(original["content"], str) and original["content"] != msg.get("content") \
                    and original["content"].strip() == msg.get("content"):
                from persistence.sqlite.conversation._store.messages import _encode_content
                desired_content = _encode_content(original["content"])
                if desired_content != row["content"]:
                    conn.execute("UPDATE messages SET content = ? WHERE id = ?", (desired_content, row_id))
        # Propagate identity stamped during staging back onto the caller dict (as the non-staged
        # insert would have done), honouring any uid the final transaction recovered.
        staged_uid = staged.get(MESSAGE_UID)
        msg_uid = message_uid_or_none(msg)
        desired_uid = msg_uid or staged_uid
        if desired_uid is None:
            raise CompactionStageLostError(
                f"staged compaction for {target_session_id} has a message without a uid")
        if desired_uid != staged_uid:
            conn.execute("UPDATE messages SET message_uid = ? WHERE id = ?", (desired_uid, row_id))
        msg[MESSAGE_UID] = desired_uid
        for key in (TOOL_CALL_UIDS, TOOL_CALL_UID):
            value = staged.get(key)
            if value is not None:
                msg[key] = value
        # Non-staged insert stamps these onto the caller dict; mirror it.
        msg["_row_id"] = row_id
        if DB_ROW_SNAPSHOT in staged:
            msg[DB_ROW_SNAPSHOT] = staged[DB_ROW_SNAPSHOT]
        # Keep the staged copy in sync for display-copy/reconcile consumers.
        staged["timestamp"] = msg["timestamp"]
        staged[MESSAGE_UID] = desired_uid
        if "display_metadata" in msg:
            staged["display_metadata"] = msg.get("display_metadata")


def install_staged_messages(holder, conn, target_session_id: str, stage: dict[str, Any],
                            messages: list[dict[str, Any]], *, display_copies: Optional[dict[int, list[int]]] = None,
                            originals: Optional[dict] = None) -> tuple[int, int]:
    """Move staged rows onto *target_session_id* inside the compaction's final transaction."""
    from persistence.sqlite.conversation._store.messages import _prune_shadowed_checkpoints
    staging_id = stage["staging_id"]
    expected = int(stage["inserted"])
    session_row = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (staging_id,)).fetchone()
    if session_row is None:
        raise CompactionStageLostError(
            f"staged compaction for {target_session_id} lost its staging session {staging_id}")
    _sync_staged_row(conn, holder, staging_id, target_session_id, messages, stage, originals=originals)
    if display_copies:
        from persistence.sqlite.conversation._store.compaction_display import _clone_message_rows
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if ids := display_copies.get(id(msg)):
                # Clone into the target at this message's display position. The message row
                # already exists in staging; inserting the archived copy right before moving the
                # staged batch keeps the display order the non-staged interleaving produces.
                _clone_message_rows(holder, conn, ids, session_id=target_session_id, archived=True)
    cur = conn.execute("UPDATE messages SET session_id = ? WHERE session_id = ?",
                       (target_session_id, staging_id))
    if cur.rowcount != expected:
        raise CompactionStageLostError(
            f"staged compaction for {target_session_id} moved {cur.rowcount}/{expected} rows")
    deleted = conn.execute("DELETE FROM sessions WHERE id = ?", (staging_id,)).rowcount
    if deleted != 1:
        raise CompactionStageLostError(
            f"staged compaction for {target_session_id} lost its staging session row on install")
    conn.execute("DELETE FROM state_meta WHERE key = ?", (_stage_meta_key(staging_id),))
    stage["installed"] = True
    _prune_shadowed_checkpoints(holder, conn, target_session_id, messages)
    return int(stage["inserted"]), int(stage["tool_calls"])


def drop_staged_messages(holder, stage: Optional[dict[str, Any]]) -> None:
    if stage is not None:
        _drop_staged_rows(holder, stage["staging_id"])


def finish_staged_messages(stage: Optional[dict[str, Any]]) -> None:
    """Release the in-process liveness claim after the staging transaction committed."""
    if stage is not None:
        _unregister_stage(stage.get("staging_id"))


# ── Worker receipt staging support ─────────────────────────────────────────

def begin_mutation_compression_stage(holder, session_id: str, prepared: Any) -> Optional[dict[str, Any]]:
    """Pre-stage a large prepared-compaction mutation (canonical runtime ``compress`` command)."""
    try:
        if not isinstance(prepared, dict):
            return None
        snapshot = prepared.get("snapshot")
        target = snapshot.get("target") if isinstance(snapshot, dict) else None
        messages = prepared.get("messages")
        if not isinstance(target, str) or not isinstance(messages, list) or not should_stage_compaction(messages):
            return None
        stage = stage_compaction_messages(holder, target, messages)
        if stage is not None:
            stage["_operation"] = "mutation.compress"
        return stage
    except Exception:  # health: allow BLE001 -- staging is an optimization here; the handler keeps its path
        return None


def begin_worker_stage(holder, operation: str, session_id: str, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Pre-stage a large worker ``compression.archive`` / ``compression.publish`` payload.

    The worker receipt itself still commits in one short transaction (its fence/receipt rows
    plus the final staged move); the heavy transcript insert happened in bounded chunks before
    it, so the writer mutex is not held for the whole insert. Returns ``None`` (and leaves the
    ordinary path alone) for every other operation or an invalid/malformed payload.
    """
    try:
        if not isinstance(payload, dict):
            return None
        messages = payload.get("messages")
        if not isinstance(messages, list) or not should_stage_compaction(messages):
            return None
        if operation == "compression.archive":
            from persistence.sqlite.conversation._store.compaction_stage import stage_compaction_messages
            watermark = payload.get("watermark")
            tail_count = payload.get("tail_count")
            covered_ids = payload.get("covered_ids")
            if not (watermark is None or type(watermark) is int) or type(tail_count) is not int:
                return None
            if covered_ids is not None and not isinstance(covered_ids, list):
                return None
            stage = stage_compaction_messages(
                holder, session_id, messages, watermark=watermark, tail_count=tail_count,
                covered_ids=covered_ids)
        elif operation == "compression.publish":
            from persistence.sqlite.conversation._store.compression import stage_child_compaction_messages
            watermark = payload.get("watermark")
            watermark_ceiling = payload.get("watermark_ceiling")
            if not (watermark is None or type(watermark) is int) or not (watermark_ceiling is None or type(watermark_ceiling) is int):
                return None
            excluded_tail_ids = payload.get("excluded_tail_ids")
            excluded_tail_uids = payload.get("excluded_tail_uids")
            if excluded_tail_ids is not None and not isinstance(excluded_tail_ids, list):
                return None
            if excluded_tail_uids is not None and not isinstance(excluded_tail_uids, list):
                return None
            stage = stage_child_compaction_messages(
                holder, session_id, messages,
                source=payload.get("source"), model_config=payload.get("model_config"),
                watermark=watermark, watermark_ceiling=watermark_ceiling,
                excluded_tail_ids=excluded_tail_ids, excluded_tail_uids=excluded_tail_uids)
        else:
            return None
        if stage is not None:
            stage["_operation"] = operation
        return stage
    except Exception:  # health: allow BLE001 -- staging is an optimization here; the handler keeps its path
        return None


def set_worker_stage(stage: Optional[dict[str, Any]]) -> None:
    if stage is None:
        _WORKER_STAGE.stage = None
    else:
        _WORKER_STAGE.stage = stage


def current_worker_stage(conn, operation: str) -> Optional[dict[str, Any]]:
    stage = getattr(_WORKER_STAGE, "stage", None)
    if stage is not None and stage.get("_operation") == operation and stage.get("_conn_id") in (None, id(conn)):
        return stage
    return None


def bind_worker_stage(stage: Optional[dict[str, Any]], conn) -> None:
    if stage is not None:
        stage["_conn_id"] = id(conn)


def finish_worker_stage(holder, stage: Optional[dict[str, Any]]) -> None:
    if stage is None:
        return
    if stage.get("installed"):
        finish_staged_messages(stage)
    else:
        drop_staged_messages(holder, stage)
