"""Bounded transcript reads and compression ancestry on a real SQLite store."""

import sqlite3
from contextlib import contextmanager

import pytest

from persistence.conversation.messages import TranscriptView
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.compression import publish_compression_child
from persistence.sqlite.conversation._store.messages import (
    _resume_lineage_ids, append_messages_batch, assert_resume_safe, get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.session_list import project_compression_tips
from persistence.sqlite.conversation._store.sessions import create_session, end_session
from persistence.sqlite.conversation._store.timeline import get_session_messages_around
from persistence.sqlite.conversation._store.transcript_paging import get_messages_page


@pytest.fixture
def db(tmp_path):
    holder = StoreHolder(tmp_path / "lineage.db")
    try:
        yield holder
    finally:
        holder.close()


@contextmanager
def _observed(db, monkeypatch, *, projected=None):
    queries, heavy = [], []

    def observe(cursor, values):
        if any(isinstance(v, str) and len(v) > 10_000 for v in values):
            heavy.append(values[0])
        row = sqlite3.Row(cursor, values)
        if projected is not None and "display_identity" in row.keys():
            projected.append(row["session_id"])
        return row

    borrow = db._read_ctx

    @contextmanager
    def counted(**kwargs):
        with borrow(**kwargs) as conn:
            if conn is None:
                yield conn
                return
            original = conn.row_factory
            conn.row_factory = observe
            conn.set_trace_callback(queries.append)
            old_limit = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            try:
                yield conn
            finally:
                conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old_limit)
                conn.set_trace_callback(None)
                conn.row_factory = original

    with monkeypatch.context() as patch:
        patch.setattr(db, "_read_ctx", counted)
        yield queries, heavy


def test_forward_and_jump_read_only_selected_payloads(db, monkeypatch):
    create_session(db, "root", "desktop")
    append_messages_batch(db, "root", [
        {"role": "user", "content": "question", "timestamp": 10.0},
        {"role": "assistant", "content": "answer", "timestamp": 11.0},
    ])
    anchor = db._read_one("SELECT MIN(id) FROM messages")[0]
    end_session(db, "root", "compression")
    create_session(db, "tip", "desktop", parent_session_id="root")
    append_messages_batch(db, "tip", [
        {"role": "assistant", "content": "", "timestamp": 12.0, "tool_calls": [
            {"id": "call", "function": {"name": "terminal", "arguments": "x" * 50_000}}]},
        {"role": "tool", "content": "y" * 50_000, "tool_call_id": "call",
         "tool_name": "terminal", "timestamp": 13.0},
    ])
    with _observed(db, monkeypatch) as (_, heavy):
        rows, more, _ = get_messages_page(db, "tip", view=TranscriptView.DISPLAY, limit=2,
                                         include_ancestors=True, tool_preview_chars=40)
        jump = get_session_messages_around(db, "tip", anchor, limit=2)
        assert more and [r["content"] for r in rows] == ["question", "answer"]
        assert jump["messages"] == rows and jump["pagination"]["total"] == 4
        assert not heavy


def test_rotated_tool_stubs_do_not_load_originals_for_pages_or_jumps(db, monkeypatch):
    create_session(db, "root", "desktop")
    append_messages_batch(db, "root", [
        {"role": "user", "content": "question", "timestamp": 10.0},
        {"role": "assistant", "content": "answer", "timestamp": 11.0},
        *[{"role": "tool", "content": f"output {i} " + "y" * 50_000, "tool_call_id": f"call{i}",
           "tool_name": "terminal", "timestamp": 12.0 + i} for i in range(8)],
    ])
    anchor = db._read_one("SELECT MIN(id) FROM messages")[0]
    kept = [dict(row, content="[terminal output demoted at compaction]") for row in db._read_all(
        "SELECT role, timestamp, message_uid, tool_call_id, tool_name FROM messages WHERE role = 'tool'")]
    publish_compression_child(db, parent_session_id="root", child_session_id="tip", source="desktop",
                              messages=kept, require_compression_lease=False)
    with _observed(db, monkeypatch) as (_, heavy):
        rows, more, _ = get_messages_page(db, "tip", view=TranscriptView.DISPLAY, limit=3,
                                         include_ancestors=True, tool_preview_chars=40)
        jump = get_session_messages_around(db, "tip", anchor, limit=2)
        assert more and rows[-1]["content"].startswith("output 0 ")
        assert jump["messages"] == rows[:2] and jump["pagination"]["total"] == 10
        assert not heavy


def test_latest_page_expands_past_empty_tip_without_loading_old_segments(db, monkeypatch):
    for i in range(16):
        create_session(db, f"s{i}", "desktop", parent_session_id=f"s{i-1}" if i else None)
        if i < 15:
            append_messages_batch(db, f"s{i}", [
                {"role": "user", "content": f"{i}-{j}", "timestamp": 10.0 * i + j} for j in range(4)])
            end_session(db, f"s{i}", "compression")

    projected = []
    with _observed(db, monkeypatch, projected=projected):
        rows, more, _ = get_messages_page(db, "s15", view=TranscriptView.DISPLAY, limit=2,
                                         include_ancestors=True, latest=True)
    assert more and [r["content"] for r in rows] == ["14-2", "14-3"]
    assert set(projected) == {"s14"}


def test_cursor_and_resume_survive_a_thousand_rotations(db, monkeypatch):
    create_session(db, "s0", "desktop")
    append_messages_batch(db, "s0", [{"role": "user", "content": "first"},
                                     {"role": "assistant", "content": "second"}])
    _, _, cursor = get_messages_page(db, "s0", view=TranscriptView.DISPLAY, limit=1, latest=True)
    end_session(db, "s0", "compression")
    db._execute_write(lambda conn: conn.executemany(
        "INSERT INTO sessions(id, parent_session_id, source, started_at, end_reason) VALUES (?, ?, 'desktop', ?, ?)",
        [(f"s{i}", f"s{i-1}", i, "compression" if i < 1000 else None) for i in range(1, 1001)]))
    with _observed(db, monkeypatch) as (queries, _):
        assert _resume_lineage_ids(db, "s1000") == [f"s{i}" for i in range(1001)]
        assert len(queries) < 5
        rows, more, _ = get_messages_page(db, "s1000", view=TranscriptView.DISPLAY, limit=1, latest=True,
                                         include_ancestors=True, before_cursor=cursor)
        assert not more and [r["content"] for r in rows] == ["first"]
        assert assert_resume_safe(db, "s1000", 10) == 2
        assert len(get_messages_as_conversation(db, "s1000", include_ancestors=True)) == 2


def test_list_walks_chains_by_depth_and_preserves_child_preference(db, monkeypatch):
    roots = []
    for i in range(15):
        root = f"root{i}"
        roots.append({"id": root, "end_reason": "compression"})
        create_session(db, root, "desktop")
        end_session(db, root, "compression")
        create_session(db, f"mid{i}", "desktop", parent_session_id=root)
        end_session(db, f"mid{i}", "compression")
        create_session(db, f"tip{i}", "desktop", parent_session_id=f"mid{i}")
        create_session(db, f"sibling{i}", "desktop", parent_session_id=root)
    with _observed(db, monkeypatch) as (queries, _):
        projected = project_compression_tips(db, roots, True, include_preview=False)
        assert [row["id"] for row in projected] == [f"tip{i}" for i in range(15)]
        assert len(queries) < 10
