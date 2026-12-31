"""Large compression inserts stage in bounded chunks and release the writer mutex between them."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import compaction_stage
from persistence.sqlite.conversation._store import compression as compression_module
from persistence.sqlite.conversation._store import messages as messages_module
from persistence.sqlite.conversation._store.compaction_stage import (
    CompactionStageLostError, cleanup_staged_sessions, drop_staged_messages,
    install_staged_messages, stage_compaction_messages,
)
from persistence.sqlite.conversation._store.messages import (
    append_message, archive_and_compact, get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session, search_sessions

SID = "sess-stage"
OTHER = "other"


def _db(tmp_path: Path) -> StoreHolder:
    handle = StoreHolder(tmp_path / "state.db")
    create_session(handle, SID, source="test")
    create_session(handle, OTHER, source="test")
    for i in range(4):
        append_message(handle, SID, role="user" if i % 2 == 0 else "assistant",
                       content=f"old turn {i}", timestamp=1_700_000_000.0 + i)
    return handle


def _large_compacted(count: int = 20, size: int = 20_000) -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant",
             "content": (f"segment {i} " * (size // 10))[:size],
             "timestamp": 1_700_000_100.0 + i} for i in range(count)]


def _active_count(handle: StoreHolder, session_id: str) -> int:
    with handle._read_ctx() as conn:
        return conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 1",
                            (session_id,)).fetchone()[0]


def _stage_count(handle: StoreHolder) -> int:
    with handle._read_ctx() as conn:
        return conn.execute("SELECT COUNT(*) FROM sessions WHERE id LIKE '__compaction_stage__%'").fetchone()[0]


def test_large_compaction_releases_writer_mutex_between_chunks(tmp_path, monkeypatch):
    handle = _db(tmp_path)
    try:
        real = messages_module._execute_transcript_write
        calls = [0]
        first_done, concurrent_done = threading.Event(), threading.Event()
        concurrent_ok = []

        def wrapper(holder, write, msgs, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                result = real(holder, write, msgs, **kwargs)
                first_done.set()
                return result
            if calls[0] == 2:
                assert concurrent_done.wait(5), "concurrent writer could not run between chunks"
            return real(holder, write, msgs, **kwargs)

        def concurrent_writer():
            assert first_done.wait(5)
            def write_other(conn):
                conn.execute("UPDATE sessions SET model_config = '{\"model\": \"other\"}' WHERE id = ?", (OTHER,))
            handle._execute_write(write_other)
            concurrent_ok.append(True)
            concurrent_done.set()

        worker = threading.Thread(target=concurrent_writer)
        monkeypatch.setattr(messages_module, "_execute_transcript_write", wrapper)
        worker.start()
        compacted = _large_compacted()
        result = archive_and_compact(handle, SID, compacted, watermark=4, tail_count=0)
        worker.join(5)
        assert concurrent_ok, "the concurrent writer never completed"
        assert calls[0] >= 3, "large compaction did not take the chunked staging path"
        assert result == len(compacted)
        assert _active_count(handle, SID) == len(compacted)
        assert _stage_count(handle) == 0
        active = get_messages_as_conversation(handle, SID)
        assert len(active) == len(compacted)
    finally:
        handle.close()


def test_failed_staged_compaction_leaves_target_untouched_and_cleans_staging(tmp_path, monkeypatch):
    handle = _db(tmp_path)
    try:
        real = messages_module._execute_transcript_write
        calls = [0]

        def failing(holder, write, msgs, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("simulated crash between chunks")
            return real(holder, write, msgs, **kwargs)

        monkeypatch.setattr(messages_module, "_execute_transcript_write", failing)
        compacted = _large_compacted()
        try:
            archive_and_compact(handle, SID, compacted, watermark=4, tail_count=0)
            raise AssertionError("expected failure")
        except RuntimeError as exc:
            assert "simulated crash" in str(exc)
        active = get_messages_as_conversation(handle, SID)
        assert [m["content"] for m in active] == [f"old turn {i}" for i in range(4)]
        with handle._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 1",
                                (SID,)).fetchone()[0] == 4
        assert _stage_count(handle) == 0
    finally:
        handle.close()


def test_large_compression_child_publish_round_trips_rows_through_staging(tmp_path):
    handle = _db(tmp_path)
    try:
        compacted = _large_compacted()
        compression_module.publish_compression_child(
            handle, parent_session_id=SID, child_session_id="sess-stage-child", source="test",
            messages=compacted, model="test-model", watermark=4,
            require_compression_lease=False)
        active = get_messages_as_conversation(handle, "sess-stage-child")
        assert len(active) == len(compacted)
        assert [m["role"] for m in active] == [m["role"] for m in compacted]
        assert all(m["content"].rstrip() == c["content"].rstrip() for m, c in zip(active, compacted))
        assert _stage_count(handle) == 0
        with handle._read_ctx() as conn:
            row = conn.execute("SELECT ended_at, end_reason FROM sessions WHERE id = ?", (SID,)).fetchone()
        assert row["ended_at"] is not None and row["end_reason"] == "compression"
    finally:
        handle.close()

def _stage_row_count(handle: StoreHolder, staging_id: str) -> int:
    with handle._read_ctx() as conn:
        return conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (staging_id,)).fetchone()[0]


def test_concurrent_compactions_keep_each_others_staged_transcript(tmp_path, monkeypatch):
    """Session B's cleanup must not delete session A's in-flight staging rows (C1)."""
    handle = StoreHolder(tmp_path / "state.db")
    create_session(handle, "A", source="test")
    create_session(handle, "B", source="test")
    watermarks = {}
    for sid in ("A", "B"):
        append_message(handle, sid, role="user", content=f"old {sid} 1", timestamp=1_700_000_000.0)
        append_message(handle, sid, role="assistant", content=f"old {sid} 2", timestamp=1_700_000_001.0)
        with handle._read_ctx() as conn:
            watermarks[sid] = conn.execute(
                "SELECT MAX(id) FROM messages WHERE session_id = ?", (sid,)).fetchone()[0]
    real = messages_module._execute_transcript_write
    calls = {"A": 0, "B": 0}
    a_staged, b_done = threading.Event(), threading.Event()
    errors: dict[str, str] = {}
    compacted = {"A": _large_compacted(count=128, size=5000), "B": _large_compacted(count=128, size=5000)}
    try:
        def wrapper(holder, write, msgs, **kwargs):
            name = threading.current_thread().name
            if name in calls:
                calls[name] += 1
                if name == "A" and calls[name] == 7:  # six staging chunks + final transaction
                    a_staged.set()
                    if not b_done.wait(60):
                        raise RuntimeError("B never completed while A held its staged rows")
            return real(holder, write, msgs, **kwargs)

        monkeypatch.setattr(messages_module, "_execute_transcript_write", wrapper)

        def compact(sid):
            try:
                archive_and_compact(handle, sid, compacted[sid], watermark=watermarks[sid], tail_count=0)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors[sid] = f"{type(exc).__name__}: {exc}"

        ta = threading.Thread(target=compact, args=("A",), name="A")
        tb = threading.Thread(target=compact, args=("B",), name="B")
        ta.start()
        assert a_staged.wait(60), "A never reached its final transaction"
        tb.start()
        tb.join(60)
        b_done.set()
        ta.join(60)
        assert not errors, errors
        assert _active_count(handle, "A") == len(compacted["A"])
        assert _active_count(handle, "B") == len(compacted["B"])
        assert [m["content"].rstrip() for m in get_messages_as_conversation(handle, "A")][0] == \
            compacted["A"][0]["content"].rstrip()
        assert [m["content"].rstrip() for m in get_messages_as_conversation(handle, "B")][0] == \
            compacted["B"][0]["content"].rstrip()
        assert _stage_count(handle) == 0
    finally:
        handle.close()


def test_cleanup_drops_orphaned_stage_but_never_a_live_stage(tmp_path):
    handle = _db(tmp_path)
    try:
        compacted = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"row {i}"}
                     for i in range(128)]
        stage = stage_compaction_messages(handle, SID, compacted, watermark=4, tail_count=0)
        assert stage is not None
        cleanup_staged_sessions(handle)
        assert _stage_row_count(handle, stage["staging_id"]) == 128

        # An orphaned stage with no owner record (crash/older build) is removed.
        orphan = "__compaction_stage__orphan"
        create_session(handle, orphan, source="test")
        append_message(handle, orphan, role="user", content="orphan staged row")
        # A dead foreign owner's stage is removed too.
        dead = "__compaction_stage__dead"
        create_session(handle, dead, source="test")
        append_message(handle, dead, role="user", content="dead owner staged row")
        handle.set_meta(compaction_stage._stage_meta_key(dead),
                        '{"owner": "pid=999999999", "created": 0}')
        cleanup_staged_sessions(handle)
        assert _stage_row_count(handle, stage["staging_id"]) == 128
        with handle._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM sessions WHERE id IN (?, ?)", (orphan, dead)).fetchone()[0] == 0
        drop_staged_messages(handle, stage)
        assert _stage_count(handle) == 0
    finally:
        handle.close()


def test_staging_copies_do_not_mutate_caller_message_dicts(tmp_path):
    handle = _db(tmp_path)
    try:
        messages = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"caller row {i}",
                     "timestamp": 1_700_000_500.0 + i, "_row_id": 900_000 + i} for i in range(128)]
        before = [dict(m) for m in messages]
        stage = stage_compaction_messages(handle, SID, messages, watermark=4, tail_count=0)
        assert stage is not None
        assert messages == before, "staging mutated the caller's message dicts before the final txn"
        drop_staged_messages(handle, stage)
    finally:
        handle.close()


def test_should_stage_checks_absorbed_messages_before_large_threshold():
    plain = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"row {i}"} for i in range(130)]
    merged = [dict(m) for m in plain]
    merged[5]["_absorbed_message_uids"] = ["u1"]
    assert compaction_stage._contains_absorbed_messages(merged) is True
    assert compaction_stage._contains_absorbed_messages(plain) is False
    if getattr(compaction_stage.should_stage_compaction, "__module__", "") == "force_stage_plugin":
        pytest.skip("forced-staging regression plugin replaces should_stage_compaction")
    assert compaction_stage.should_stage_compaction(plain) is True
    assert compaction_stage.should_stage_compaction(merged) is False


def test_install_aborts_when_staged_rows_disappear_before_final_move(tmp_path):
    handle = _db(tmp_path)
    try:
        compacted = _large_compacted()
        stage = stage_compaction_messages(handle, SID, compacted, watermark=4, tail_count=0)
        assert stage is not None
        handle._execute_write(lambda conn: conn.execute(
            "DELETE FROM messages WHERE session_id = ?", (stage["staging_id"],)))
        with pytest.raises(CompactionStageLostError):
            handle._execute_write(lambda conn: install_staged_messages(
                handle, conn, SID, stage, compacted))
        assert [m["content"] for m in get_messages_as_conversation(handle, SID)] == \
            [f"old turn {i}" for i in range(4)]
        drop_staged_messages(handle, stage)
    finally:
        handle.close()


def test_same_session_append_between_staging_chunks_is_cloned_not_lost(tmp_path, monkeypatch):
    handle = _db(tmp_path)
    real = messages_module._execute_transcript_write
    calls = [0]
    adding = [False]
    try:
        def wrapper(holder, write, msgs, **kwargs):
            if adding[0]:
                return real(holder, write, msgs, **kwargs)
            calls[0] += 1
            result = real(holder, write, msgs, **kwargs)
            if calls[0] == 1:
                adding[0] = True
                try:
                    append_message(handle, SID, role="user", content="same-session append between chunks",
                                   timestamp=1_700_000_999.0)
                finally:
                    adding[0] = False
            return result

        monkeypatch.setattr(messages_module, "_execute_transcript_write", wrapper)
        compacted = [{"role": "user" if i % 2 == 0 else "assistant",
                      "content": f"replacement {i}", "timestamp": 1_700_000_100.0 + i} for i in range(130)]
        archive_and_compact(handle, SID, compacted, watermark=4, tail_count=0)
        active = get_messages_as_conversation(handle, SID)
        assert len(active) == 131
        assert active[-1]["content"] == "same-session append between chunks"
        assert [m["content"] for m in active[:-1]] == [m["content"] for m in compacted]
        assert _stage_count(handle) == 0
    finally:
        handle.close()


def test_crash_leftover_staging_is_cleaned_on_open_and_never_searchable(tmp_path):
    path = tmp_path / "state.db"
    leaked = "__compaction_stage__leftover"
    with StoreHolder(path) as handle:
        create_session(handle, SID, source="test")
        append_message(handle, SID, role="user", content="normal transcript row")
        create_session(handle, leaked, source="test")
        append_message(handle, leaked, role="user", content="unique leaked staging token zzzstage")
        # Search never surfaces a hidden staging session, even while it exists.
        hits = search_messages(handle, "zzzstage")
        assert [h for h in hits if h.get("session_id") == leaked] == []
        assert all(row.get("id") != leaked for row in search_sessions(handle))
        assert search_messages(handle, "normal") != []
    # Opening the store cleans the crash-leftover stage and its rows.
    with StoreHolder(path) as reopened:
        with reopened._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM sessions WHERE id = ?", (leaked,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (leaked,)).fetchone()[0] == 0
        assert search_messages(reopened, "zzzstage") == []
