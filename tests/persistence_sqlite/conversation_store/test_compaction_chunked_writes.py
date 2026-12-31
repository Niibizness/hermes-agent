"""Large compression inserts stage in bounded chunks and release the writer mutex between them."""
from __future__ import annotations

import threading
from pathlib import Path

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import compression as compression_module
from persistence.sqlite.conversation._store import messages as messages_module
from persistence.sqlite.conversation._store.messages import (
    append_message, archive_and_compact, get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.sessions import create_session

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