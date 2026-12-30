"""Flush pending messages and agent transcripts to disk before shutdown to prevent data loss.

When FTS5 corruption blocks ``INSERT INTO messages``, ``_pending_messages`` and the live
``agent._session_messages`` are the only surviving copies; shutdown ``.clear()`` would drop them.
All hooks write atomic JSON payloads under ``<hermes_home>/pending_messages/``:
``flush_pending_to_file`` / ``flush_overflow_to_file`` (queue head / FIFO tail, before clear),
``recover_pending_to_db`` (at startup, before resume turns; replays via ``messages.append``,
deletes each file on success), ``flush_agent_history_to_file`` (DB flush raised),
``spool_dropped_transcript_message`` / ``drain_transcript_spool``.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import math
import os
import sqlite3
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional
from hermes_dir_acl import make_user_dir
from persistence.core.errors import PersistenceError

logger = logging.getLogger(__name__)

# Reason tag for transcript messages dropped by the in-memory pending cap during live
# operation. Payloads carry the full transcript message dict for verbatim replay.
# See #78182.
TRANSCRIPT_CAP_DROP_REASON = "transcript_cap_drop"
# Reason tag for agent-history snapshots: kept for manual operator recovery, never replayed.
AGENT_HISTORY_REASON = "shutdown-with-unpersisted-agent-history"
# Suffix for a spool file whose row the database rejected; no replay glob matches it.
QUARANTINE_SUFFIX = ".bad"
# Monotonic tiebreaker so same-second spool files replay in drop order.
_TRANSCRIPT_SPOOL_SEQ = itertools.count()
# Spool files whose row was written but which could not be deleted. Replaying one again would write
# its row twice, so both replay passes skip it for the rest of this process.
_REPLAYED_UNREMOVABLE: set[Path] = set()


def _get_flush_dir():
    """Return the pending-messages flush directory under the active HERMES_HOME."""
    from hermes_constants import get_hermes_home
    flush_dir = get_hermes_home() / "pending_messages"
    from hermes_constants import assert_named_profile_home_live
    assert_named_profile_home_live(flush_dir)
    make_user_dir(flush_dir, parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(flush_dir, 0o700)
    return flush_dir


def _write_payload(flush_dir: Path, payload: dict[str, Any]) -> Path:
    """Atomically write one private, uniquely named recovery payload; return its path."""
    from utils import atomic_json_write
    name = uuid.uuid4().hex
    if payload.get("reason") == TRANSCRIPT_CAP_DROP_REASON:
        # A locked payload must still occupy its position in the session's replay queue.
        sid = payload["session_key"].encode().hex()
        if len(sid) <= 144:  # leave room for atomic-write suffixes on short-name filesystems
            name = f"transcript-{payload['ts']}-{payload['seq']}-{sid}-{name}"
    final_path = flush_dir / f"pending-{name}.json"
    atomic_json_write(final_path, payload, mode=0o600, default=str)
    if os.name == "posix":
        # Persist the directory entry too; keep the published file (the only recovery copy) even if
        # fsync fails.
        try:
            directory_fd = os.open(flush_dir, os.O_RDONLY)
        except OSError as exc:
            logger.debug("Failed to fsync pending-message directory: %s", exc)
        else:
            try:
                os.fsync(directory_fd)
            except OSError as exc:
                logger.debug("Failed to fsync pending-message directory: %s", exc)
            finally:
                os.close(directory_fd)
    return final_path


def _flush_value(flush_dir: Path, kind: str, session_key: str, value: Any, **extra: Any) -> bool:
    """Serialise and write one pending value; return True when a payload was written."""
    try:
        serialised = _serialise_value(value)
        if serialised is None:
            return False
        source = _source_dict(value)
        if source is not None:
            extra["source"] = source
        _write_payload(flush_dir, {"session_key": session_key, **extra, "data": serialised})
        return True
    except Exception as exc:
        logger.debug("Failed to flush %s message for %s: %s", kind, session_key, exc)
        return False


def _source_dict(value: Any) -> Optional[dict[str, Any]]:
    """The event's ``SessionSource`` as a dict, so boot recovery can derive the store's key (#136189).

    The slot key a value was queued under follows the adapter's own isolation flags
    (``PlatformConfig.extra``), which may differ from the gateway-wide ones the store routes by.
    Recording the source defers that derivation to boot, where the store can read what it needs;
    shutdown must not wait on the database to save the only copy.
    """
    to_dict = getattr(getattr(value, "source", None), "to_dict", None)
    if not callable(to_dict):
        return None
    source = to_dict()
    return source if isinstance(source, dict) and _json_safe(source) else None


def flush_pending_to_file(pending: dict[str, Any], *, reason: str = "shutdown") -> int:
    """Serialise non-empty ``_pending_messages`` slots (``MessageEvent`` or str); return count."""
    if not pending:
        return 0
    flush_dir, ts, flushed = _get_flush_dir(), int(time.time()), 0
    for session_key, value in list(pending.items()):
        if value is not None:
            flushed += _flush_value(flush_dir, "pending", session_key, value, reason=reason, ts=ts)
    if flushed:
        logger.info("Flushed %d pending message(s) to %s (reason=%s)", flushed, flush_dir, reason)
    return flushed


def flush_overflow_to_file(overflow_by_session: dict[str, Any], *, reason: str = "shutdown") -> int:
    """Serialise the FIFO overflow tails (``queued_events``) to disk; return events flushed.

    The adapter slot holds the queue head and ``SessionState.conversation.queued_events`` the
    tail; both must survive restart. Each event is its own payload in the slot-flush shape so
    ``recover_pending_to_db`` replays them unchanged; ``seq`` preserves arrival order per session.
    """
    if not overflow_by_session:
        return 0
    flush_dir, ts, flushed = _get_flush_dir(), int(time.time()), 0
    for session_key, events in list(overflow_by_session.items()):
        if not session_key or not events:
            continue
        for seq, value in enumerate(list(events)):
            if value is not None:
                flushed += _flush_value(flush_dir, "overflow", session_key, value, reason=reason,
                                        ts=ts, seq=seq)
    if flushed:
        logger.info("Flushed %d queued overflow message(s) to %s (reason=%s)", flushed, flush_dir,
                    reason)
    return flushed


def spool_dropped_transcript_message(session_id: str, message: dict[str, Any]) -> Optional[Path]:
    """Spool a cap-evicted transcript message; ``None`` on failure (callers degrade to drop+log).

    Uses the same on-disk pending spool as :func:`flush_pending_to_file` (one atomic JSON payload per
    message under ``<hermes_home>/pending_messages/``), so a runtime cap rotation no longer silently
    discards user data while the process stays up (#78182).
    """
    try:
        return _write_payload(_get_flush_dir(), {
            "session_key": session_id, "reason": TRANSCRIPT_CAP_DROP_REASON, "ts": int(time.time()),
            "seq": next(_TRANSCRIPT_SPOOL_SEQ),
            "data": {"session_id": session_id, "message": message},
        })
    except Exception as exc:
        logger.debug("Failed to spool cap-dropped transcript message for %s: %s", session_id, exc)
        return None


def transcript_spool_index(*, pending_store=None) -> dict[str, deque[Path]]:
    """Build the live queue once. Legacy UUID-only files need a payload read to identify them."""
    sessions: dict[Path, str] = {}
    paths = _order_flush_files(_get_flush_dir().glob("pending-*.json"), sessions=sessions,
                               pending_store=pending_store)
    index: dict[str, deque[Path]] = {}
    for path in paths:
        if sid := sessions.get(path):
            index.setdefault(sid, deque()).append(path)
    return index


def drain_transcript_spool(session_id: str, replay, *, db_known_failing: bool = False,
                           paths: deque[Path] | None = None) -> tuple[int, int]:
    """Replay cap-dropped transcript messages spooled for *session_id*; return ``(replayed,
    remaining)``. ``replay(message_dict)`` runs per message in drop order; a spool file is deleted
    only after its replay succeeds. The first failure stops the drain (the DB is likely still
    unhealthy) and keeps the rest for retry, unless the DB rejected that row's own values
    (:func:`is_row_rejection`): it is quarantined and the drain goes on. With ``db_known_failing``
    (the caller's last write already failed and is being logged/escalated) a replay failure is
    expected and logs at DEBUG, so a stalled session does not add one WARNING per append on top of
    its ERROR (#114266).
    """
    if paths is None:
        try:
            paths = transcript_spool_index().get(session_id, deque())
        except OSError as exc:
            logger.warning("Cannot index transcript spool: %s", exc)
            return 0, 1
    replayed = 0
    while paths:
        path = paths[0]
        if path in _REPLAYED_UNREMOVABLE:
            paths.popleft()
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            paths.popleft()
            continue
        except OSError as exc:
            logger.warning("Cannot read transcript spool %s: %s", path, exc)
            break
        except (ValueError, RecursionError):
            paths.popleft()
            continue
        if not isinstance(payload, dict):
            paths.popleft()
            continue
        data = payload.get("data")
        if payload.get("reason") == TRANSCRIPT_CAP_DROP_REASON:
            if payload.get("session_key") != session_id:
                paths.popleft()
                continue
            message = data.get("message") if isinstance(data, dict) else None
        elif isinstance(data, dict) and data.get("text") and payload.get("reason") != AGENT_HISTORY_REASON:
            # Only boot recovery can put a shutdown slot in this queue, after resolving
            # its routing key to the session that owns this drain.
            message = {"role": "user", "content": data["text"], "timestamp": payload.get("ts")}
        else:
            paths.popleft()
            continue
        if not isinstance(message, dict):
            logger.warning("Removing structurally invalid transcript spool file %s", path)
            path.unlink(missing_ok=True)
            paths.popleft()
            continue
        try:
            replay(message)
        except Exception as exc:
            if is_row_rejection(exc):  # no retry can write it, so it must not hold the session back
                _quarantine_spool_file(path, session_id, exc)
                paths.popleft()
                continue
            (logger.debug if db_known_failing else logger.warning)(
                "Replay of spooled transcript message %s for %s failed; "
                "keeping spool file for retry: %s", path, session_id, exc)
            break
        _remove_replayed(path, session_id)
        paths.popleft()
        replayed += 1
    if replayed:
        logger.info("Replayed %d spooled transcript message(s) for %s after DB recovery", replayed,
                    session_id)
    return replayed, len(paths)


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(value)
        return True
    except (TypeError, ValueError):
        return False


def _serialise_value(value: Any) -> Optional[dict]:
    """Convert a pending message value to a JSON-serialisable dict."""
    if hasattr(value, "text"):  # MessageEvent-like object
        result: dict[str, Any] = {"text": getattr(value, "text", "")}
        for attr in ("session_id", "platform", "sender_id", "sender_name", "reply_to", "media",
                     "raw_event"):
            val = getattr(value, attr, None)
            if val is not None:
                result[attr] = val if _json_safe(val) else str(val)
        return result
    if isinstance(value, str):  # runner-level _pending_messages
        return {"text": value}
    if isinstance(value, dict) and _json_safe(value):
        return value
    return {"text": str(value)}


def _sort_number(value: Any) -> float:
    """Coerce a spool ordering field to a float; unusable values sort first.

    Ordering fields are read back from JSON on disk and may be missing or
    corrupt.  A sort key that mixes ``str`` and ``int`` raises ``TypeError``
    and would abort the entire recovery pass, so anything non-numeric is
    normalised to ``0.0``.  So is a JSON integer too large for a float
    (``float(10**400)`` raises ``OverflowError``) and a NaN/Infinity literal
    (NaN compares false both ways and would scramble the sort).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        number = float(value)
    except OverflowError:
        return 0.0
    return number if math.isfinite(number) else 0.0


def _spool_sort_key(payload: dict[str, Any], name: str) -> tuple:
    """Drop-order key ``(ts, kind, seq, filename)`` for one spool payload. The live drain and the restart
    pass both sort on it, so they replay a session's files in the same order."""
    # seq is per process (_TRANSCRIPT_SPOOL_SEQ) and ts has one-second resolution, so files two
    # processes spool in the same second can interleave; within one process the order is exact.
    # Slot heads have no seq and overflow tails start at zero, so a missing seq sorts as -1.
    # A shutdown queue follows the transcript already spooled in the same second.
    return (_sort_number(payload.get("ts")), int(payload.get("reason") != TRANSCRIPT_CAP_DROP_REASON),
            _sort_number(payload.get("seq", -1)), name)


def is_row_rejection(exc: BaseException) -> bool:
    """True when the database refused this row's own values, so no retry can succeed: a value sqlite
    cannot bind (an unsupported type, or an int outside 64 bits), or a malformed field that fails
    before the write. Lock, I/O, corruption and routing failures stay retryable, and so do constraint
    failures, which can be session-wide. Only a binding message counts among sqlite errors:
    ``InterfaceError("no more rows available")`` is WAL contention that the store retries and
    re-raises unchanged once its patience runs out. A storage interface error raised from a sqlite
    error is judged by that sqlite error."""
    if isinstance(exc, PersistenceError) and isinstance(exc.__cause__, sqlite3.Error):
        exc = exc.__cause__
    if isinstance(exc, sqlite3.Error):
        return (isinstance(exc, (sqlite3.InterfaceError, sqlite3.ProgrammingError))
                and "binding parameter" in str(exc).lower())
    return isinstance(exc, (TypeError, ValueError, AttributeError, OverflowError))


def _remove_replayed(path: Path, session_id: str) -> None:
    """Delete a spool file whose row was just written. If it cannot be deleted, this process never
    replays it again, and replay goes on with the files after it, which are still older than any
    live row. Nothing on disk marks it, so a restart writes the row a second time."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _REPLAYED_UNREMOVABLE.add(path)
        logger.error("Spooled transcript row for %s was written, but %s could not be deleted (%s); "
                     "delete it by hand, or the next start writes that row again", session_id, path, exc)


def _quarantine_spool_file(path: Path, session_id: str, exc: BaseException) -> None:
    """Move a spool file whose row the database rejected out of every replay, so it cannot hold its
    session's later rows back on every write and every restart. It stays on disk for manual recovery."""
    target = path.with_name(path.name + QUARANTINE_SUFFIX)
    try:
        path.replace(target)
    except OSError as move_exc:
        logger.error("Spooled transcript row for %s in %s was rejected by the database (%s) and could "
                     "not be quarantined: %s", session_id, path, exc, move_exc)
        return
    logger.warning("Spooled transcript row for %s was rejected by the database (%s); moved it to %s "
                   "for manual recovery and continuing with the session's later rows",
                   session_id, exc, target)


@contextlib.contextmanager
def stage_spool_invalidation(paths):
    """Fence replay before editing history, even if Windows locks the payload itself.

    An unsuccessful edit removes only the markers. After commit a locked payload keeps
    its marker across restarts. In either case the original JSON remains recoverable
    if the process stops between staging and the database write.
    """
    from utils import atomic_json_write

    staged = []
    committed = False

    def commit():
        nonlocal committed
        committed = True

    try:
        for path in paths:
            marker = path.with_suffix(".superseded")
            atomic_json_write(marker, {"file": path.name}, mode=0o600, fsync_dir=True)
            staged.append((path, marker))
        yield commit
    finally:
        for path, marker in staged:
            try:
                if committed:
                    path.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not clean up transcript spool %s (edit committed=%s): %s",
                               path, committed, exc)


def _superseded(path: Path) -> bool:
    try:
        path.with_suffix(".superseded").stat()
    except FileNotFoundError:
        return False
    return True


def _transcript_filename(path: Path) -> tuple[int, int, str] | None:
    if path.name.startswith("pending-transcript-"):
        try:
            _, _, ts, seq, sid, _ = path.stem.split("-")
            return int(ts), int(seq), bytes.fromhex(sid).decode()
        except ValueError:
            return None
    return None


def _order_flush_files(paths, *, sessions: dict[Path, str] | None = None, pending_store=None) -> list[Path]:
    """Order recovery payloads by :func:`_spool_sort_key`, as :func:`drain_transcript_spool` does.
    The store restores a conversation by AUTOINCREMENT id and spool files have random names, so
    any other order permanently scrambles the recovered transcript.

    Keeps only the key and path, not decoded payloads; the caller re-reads each file to replay it.
    Unparseable files sort last by name.
    """
    entries = []
    for path in paths:
        if path in _REPLAYED_UNREMOVABLE or _superseded(path):
            continue
        if metadata := _transcript_filename(path):
            ts, seq, sid = metadata
            if sessions is not None:
                sessions[path] = sid
            entries.append(((0, ts, 0, seq, path.name), path))
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict):
            if (sessions is not None and payload.get("reason") == TRANSCRIPT_CAP_DROP_REASON
                    and isinstance(payload.get("session_key"), str)):
                sessions[path] = payload["session_key"]
            elif sessions is not None and pending_store is not None:
                # Boot could not index a legacy file, so no resolved queue was handed
                # to the live writer. Rebuild the shutdown slots alongside the drops.
                if sid := _pending_slot_session(pending_store, payload):
                    sessions[path] = sid
            entries.append(((0, *_spool_sort_key(payload, path.name)), path))
        else:
            entries.append(((1, 0.0, 0.0, path.name), path))
    entries.sort(key=lambda entry: entry[0])
    return [path for _key, path in entries]


def _resolve_payload_session(session_resolver, source_key, payload: dict[str, Any], session_key: str):
    """``(session_id, persistence)`` for a pending payload, or None to preserve its file.

    The recorded slot key is tried first: when the store knows it, it names the session the event
    was queued for, and re-deriving from a source that no longer carries the receiving bot's
    identity could pick another conversation. Only a confirmed miss (the resolver answers None)
    falls back to the store's key for the recorded ``source``. A failed lookup is not a miss: it
    stops here and keeps the file for the next boot, or a transient read error on the slot key
    would land the message in whichever other conversation the derived key names.
    """
    keys = [session_key]
    source = payload.get("source")
    if callable(source_key) and isinstance(source, dict):
        try:
            keys.append(source_key(source))
        # health: allow BLE001 -- an underivable source still recovers through the recorded key
        except Exception as exc:
            logger.debug("Could not derive the store key for %s: %s", session_key, exc)
    for key in dict.fromkeys(keys):
        if not isinstance(key, str) or not key:
            continue
        try:
            resolved = session_resolver(key, not_after=payload.get("ts"))
        # health: allow BLE001 -- a failing lookup preserves the flush file for the next boot
        except Exception as exc:
            logger.debug("Session key->id resolution failed for %s: %s", key, exc)
            return None
        if not resolved:
            continue
        return resolved if resolved[1] is not None else None
    return None


def _pending_slot_session(store, payload):
    from gateway.session import SessionSource

    data, key = payload.get("data"), payload.get("session_key")
    if (payload.get("reason") in (AGENT_HISTORY_REASON, TRANSCRIPT_CAP_DROP_REASON)
            or not isinstance(data, dict) or not data.get("text") or not key):
        return None
    if sid := data.get("session_id"):
        return sid if isinstance(sid, str) else None
    resolved = _resolve_payload_session(
        store.resolve_session_id_for_key, lambda source: store._generate_session_key(SessionSource.from_dict(source)),
        payload, key)
    return resolved[0] if resolved else None


def recover_pending_to_db(persistence=None, *, session_resolver=None, source_key=None) -> int:
    """Replay flush-dir ``*.json`` files into state.db; return the number of messages recovered.
    See :func:`recover_pending_spool`, which also reports the sessions it held back."""
    return recover_pending_spool(persistence, session_resolver=session_resolver,
                                 source_key=source_key)[0]


def recover_pending_spool(persistence=None, *, session_resolver=None,
                          source_key=None, held_paths: dict[str, deque[Path]] | None = None) -> tuple[int, set[str]]:
    """Replay flush-dir ``*.json`` files via ``messages.append``, deleting each on success.

    ``persistence`` is a storage interface handle; ``None`` opens (and afterwards closes) one on the
    current home's store. ``session_resolver`` (optional ``(session_key, not_after=ts) ->
    (session_id, persistence) | None``, as :func:`recover_gateway_pending` builds from the session
    store) is required for real flush files: adapter ``MessageEvent`` objects carry no
    ``session_id``, so without it every recovery lands in the skip branch. A returned handle routes
    the append to the profile store owning the key (multiplexed gateways); ``None`` preserves the
    file. ``source_key`` (optional ``source dict -> session_key``) derives the store's own key from
    a payload's recorded ``source``; it is tried when the recorded slot key, which follows the
    queuing adapter's isolation flags, names no session the store knows (#136189).
    Returns ``(recovered, held_back)``: the number of
    messages recovered, and the session ids whose spool files this pass held back after a failed
    replay, so the live writer can drain them before that session's next row.
    """
    sessions: dict[Path, str] = {}
    try:
        flush_files = _order_flush_files(_get_flush_dir().glob("*.json"), sessions=sessions)
    except OSError as exc:
        # An unreadable legacy file could belong to any session. The empty key makes
        # each live writer check again until the legacy index can be built.
        logger.warning("Deferring pending recovery until the spool can be indexed: %s", exc)
        return 0, {""}
    if not flush_files:
        return 0, set()
    own_store = persistence is None
    if own_store:
        from persistence_assembly import open_persistence, profile_scope
        persistence = open_persistence(profile_scope(), eager=True)
    recovered = 0
    # Sessions whose spool replay already failed this pass -> files held back for them. Ordering is a
    # per-session property, so one unhealthy session must not hold back the others.
    blocked_sessions: dict[str, deque[Path]] = {}
    try:
        for path in flush_files:
            if path in _REPLAYED_UNREMOVABLE:
                continue
            sid = sessions.get(path)
            if sid and sid in blocked_sessions:
                blocked_sessions[sid].append(path)
                continue
            # One unparseable payload or rejected append must only skip THIS file: the file is
            # never unlinked, so aborting the pass would re-poison every later boot.
            try:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                # Agent-history snapshots use a different schema (reason +
                # messages list) and are meant for manual operator recovery,
                # not automatic DB insertion. Skip them silently.
                if payload.get("reason") == AGENT_HISTORY_REASON:
                    continue
                if _recover_one_payload(persistence, path, payload,
                                        session_resolver=session_resolver, source_key=source_key,
                                        blocked_sessions=blocked_sessions):
                    recovered += 1
                    _remove_replayed(path, payload.get("session_key", ""))
            # health: allow BLE001 -- per-file boundary moved unchanged from recover_pending_to_db; a traceback per locked-DB file would only add noise
            except Exception as exc:
                if sid and isinstance(exc, OSError):
                    blocked_sessions.setdefault(sid, deque([path]))
                logger.warning("Failed to recover pending message from %s: %s", path, exc)
    finally:
        if own_store:  # shutdown cancellation/interrupt must not strand an owned store
            with contextlib.suppress(Exception):
                persistence.close()
    if recovered:
        logger.info("Recovered %d pending message(s) from shutdown flush", recovered)
    if blocked_sessions:
        # Otherwise a spool dir that never empties gives an operator no reason why.
        logger.info("Held back %d spooled transcript file(s) for the next start after a failed replay: %s",
                    sum(map(len, blocked_sessions.values())),
                    ", ".join(f"{sid} ({len(paths)})" for sid, paths in blocked_sessions.items()))
    if held_paths is not None:
        held_paths.update(blocked_sessions)
    return recovered, set(blocked_sessions)


def _recover_one_payload(persistence, path: Path, payload: dict[str, Any], *,
                         session_resolver=None, source_key=None,
                         blocked_sessions: dict[str, deque[Path]]) -> bool:
    """Append one flush payload through ``persistence``; False when it was not replayed (the file is
    kept, or quarantined when the database rejected the row itself)."""
    from persistence.conversation.messages import NewMessage
    # Cap-dropped transcript payloads carry the full message dict keyed by session_id: replay it
    # directly (#78182). This handles spool files that were never drained before a restart.
    if payload.get("reason") == TRANSCRIPT_CAP_DROP_REASON:
        from gateway.session_transcript import transcript_append_kwargs
        data = payload.get("data", {}) or {}
        spooled_sid, message = data.get("session_id", ""), data.get("message")
        if not spooled_sid or not isinstance(message, dict):
            logger.warning("Cannot recover structurally invalid transcript spool "
                           "file %s; preserved for manual inspection", path)
            return False
        if spooled_sid in blocked_sessions:
            # An older message for this session could not be replayed. Writing this one now would give
            # it a lower row id than the message it follows, permanently inverting the transcript, so
            # leave it for the next start.
            blocked_sessions[spooled_sid].append(path)
            return False
        try:
            fields = transcript_append_kwargs(spooled_sid, message, fallback_ts=payload.get("ts"))
            del fields["session_id"]
            persistence.messages.append(spooled_sid, NewMessage(**fields))
        except Exception as exc:
            if is_row_rejection(exc):  # no retry can write it, so it must not hold the session back
                _quarantine_spool_file(path, spooled_sid, exc)
                return False
            # Same contract as drain_transcript_spool: stop this session's replay on the first failure
            # and keep the remaining spool files for the next attempt.
            blocked_sessions[spooled_sid] = deque([path])
            raise
        return True
    session_key, data = payload.get("session_key", ""), payload.get("data", {})
    text = data.get("text", "")
    if not text or not session_key:
        logger.warning("Cannot recover structurally invalid pending message from %s; "
                       "the flush file has been preserved", path)
        return False
    # session_key is a gateway routing key (e.g. "agent:main:telegram:..."); appending a row
    # needs the real session_id, which real payloads lack — the resolver supplies it together with
    # the store owning the key. ``persistence`` (the owned default) serves only payloads that already
    # carry a session_id; a resolver-resolved payload goes to the resolver's handle alone, never the
    # ambient root store (a None handle from the resolver is not a fallback signal; it is "preserve").
    session_id, target = data.get("session_id", ""), persistence
    if not session_id and session_resolver is not None:
        resolved = _resolve_payload_session(session_resolver, source_key, payload, session_key)
        if resolved:
            session_id, target = resolved
    if not session_id:
        logger.warning("Cannot recover pending message for %s: no session_id in flush file and "
                       "session_key-to-id resolution failed. "
                       "The message text is preserved in %s", session_key, path)
        return False
    if session_id in blocked_sessions:
        blocked_sessions[session_id].append(path)
        return False
    try:
        target.messages.append(session_id, NewMessage(role="user", content=text,
                                                      timestamp=payload.get("ts", int(time.time()))))
    except Exception as exc:
        if not is_row_rejection(exc):
            blocked_sessions[session_id] = deque([path])
        raise
    return True


def recover_gateway_pending(runner) -> int:
    """Replay every ``pending_messages`` spool this gateway owns into state.db; return the count.

    ``_get_flush_dir`` follows the active HERMES_HOME, so a routed turn on a multiplexed gateway spools
    its stalled transcript backlog under ``profiles/<name>/`` and the runtime drain forgets it on
    restart. After the launch home, replay each served profile inside its own home so the default
    store ``recover_pending_spool`` opens is that profile's state.db (#123584). The sessions a pass
    holds back are marked on the session store, so their next live row drains the spool first.
    """
    from gateway.run import _multiplex_profile_homes
    from gateway.session import SessionSource
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

    store = runner.session_store

    def resolve(session_key, *, not_after=None):
        # The id the session store resolves, with the handle beside the store owning the key.
        resolved = store.resolve_session_id_for_key(session_key, not_after=not_after)
        return (resolved[0], store._persistence_for_key(session_key)) if resolved else None

    def source_key(source):
        # The store's own key for the queued event's source, whatever the adapter keyed it by.
        return store._generate_session_key(SessionSource.from_dict(source))

    launch_paths: dict[str, deque[Path]] = {}
    recovered, launch_held_back = recover_pending_spool(
        session_resolver=resolve, source_key=source_key, held_paths=launch_paths)
    store.mark_spooled_drop_sessions(launch_held_back, paths=launch_paths)
    if not getattr(runner.config, "multiplex_profiles", False):
        return recovered
    launch_home = Path(get_hermes_home()).resolve()
    for name, home in _multiplex_profile_homes(runner.config):
        if Path(home).resolve() == launch_home:
            store.mark_spooled_drop_sessions(launch_held_back, name, paths=launch_paths)
            continue
        if not (Path(home) / "pending_messages").is_dir():
            continue
        token = set_hermes_home_override(str(home))
        try:
            held_paths: dict[str, deque[Path]] = {}
            count, held_back = recover_pending_spool(
                session_resolver=resolve, source_key=source_key, held_paths=held_paths)
        except Exception:  # one profile's unreadable spool must not strand the others'
            logger.warning("Pending-message recovery failed for profile %s", name, exc_info=True)
            continue
        finally:
            reset_hermes_home_override(token)
        recovered += count
        store.mark_spooled_drop_sessions(held_back, name, paths=held_paths)
    return recovered


def flush_agent_history_to_file(session_id: Optional[str], history: list) -> None:
    """Best-effort dump of an agent's in-memory transcript before teardown. Used when
    ``_flush_messages_to_session_db`` raises (e.g. FTS/SQLite corruption): the transcript is written
    outside the broken DB so an operator can salvage it after repairing state.db. Failures are
    swallowed — shutdown must never block on a best-effort backup."""
    if not history:
        return
    try:
        flush_dir = _get_flush_dir()
        snapshot = []
        for _m in history:
            try:
                plain = isinstance(_m, (dict, list, str, int, float, bool, type(None)))
                snapshot.append(_m if plain else str(_m))
            except Exception:
                continue
        _write_payload(flush_dir, {
            "reason": AGENT_HISTORY_REASON, "issue": "#72680",
            "session_id": session_id, "count": len(snapshot), "messages": snapshot,
        })
        logger.warning("Preserved %d in-memory message(s) for session %s "
                       "(possible FTS corruption — recover after repairing state.db)",
                       len(snapshot), session_id)
    except Exception as _e:
        logger.warning("Agent-history shutdown preservation failed for session %s: %s", session_id,
                       _e)
