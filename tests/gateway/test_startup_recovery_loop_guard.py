"""Startup recovery reads SessionDB off the event loop and never holds it while reading.

The guard records every ``StoreHolder`` read/write made on an event-loop thread. These tests drive the
production async recovery entry points with the guard armed and with a read deliberately stalled on
the worker thread, proving the loop neither sees the storage calls nor stops ticking behind them.
"""
import asyncio
import queue
import threading
from datetime import datetime

import pytest

import hermes_state_loop_guard as guard


@pytest.fixture
def recording():
    guard.install("record")
    guard.clear()
    try:
        yield guard
    finally:
        guard.uninstall()


@pytest.fixture
def delegation_home(tmp_path, monkeypatch):
    from agent.subagents import background as ad
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ad._reset_for_tests()
    yield tmp_path
    ad._reset_for_tests()


def _create_delegation_ledger():
    from agent.subagents import background as ad
    with ad._DB_LOCK, ad._ledger() as store:
        store.ready()


async def _beat_while_stalled(stalled_call, *, beats_while_stalled):
    """Run *stalled_call* beside a heartbeat task; prove the loop ticked during the stall."""
    entered, release = threading.Event(), threading.Event()
    beats = 0
    stop = False

    async def heartbeat():
        nonlocal beats
        while not stop:
            beats += 1
            await asyncio.sleep(0.01)  # health: allow HX013 -- the heartbeat tick is what proves the loop stayed responsive

    def stall():
        entered.set()
        release.wait(3)
        beats_while_stalled.append(beats)

    async def control():
        await asyncio.to_thread(entered.wait, 5)
        await asyncio.sleep(0.12)  # health: allow HX013 -- lets the heartbeat tick while the worker is deliberately stalled
        release.set()

    heartbeat_task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    beats_before = beats
    work = asyncio.create_task(stalled_call(stall))
    control_task = asyncio.create_task(control())
    try:
        result = await asyncio.wait_for(work, 10)
        await control_task
    finally:
        release.set()
        stop = True
        await heartbeat_task
    assert beats_while_stalled and beats_while_stalled[0] > beats_before + 2, (
        "the event loop stopped ticking while the recovery read was stalled"
    )
    return result


@pytest.mark.asyncio
async def test_startup_delegation_recovery_reads_run_off_the_event_loop(delegation_home, recording):
    from agent.subagents import background as ad
    _create_delegation_ledger()
    recording.clear()
    q = queue.Queue()
    assert await ad.restore_undelivered_completions_async(q) == 0
    assert q.empty()
    assert recording.recorded() == []


@pytest.mark.asyncio
async def test_startup_delegation_recovery_does_not_block_the_event_loop(delegation_home, monkeypatch):
    from agent.subagents import background as ad
    _create_delegation_ledger()
    real_ledger_exists = ad._ledger_exists
    beats = []

    async def work(stall):
        def stalled(home=None):
            stall()
            return real_ledger_exists(home)
        monkeypatch.setattr(ad, "_ledger_exists", stalled)
        try:
            return await ad.restore_undelivered_completions_async(queue.Queue())
        finally:
            monkeypatch.setattr(ad, "_ledger_exists", real_ledger_exists)

    assert await _beat_while_stalled(work, beats_while_stalled=beats) == 0
    assert beats


def _resume_runner(tmp_path, monkeypatch):
    from gateway import delivery_ledger as ledger
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionEntry, SessionStore
    from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, _adapter = make_restart_runner()
    runner.session_store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    source = make_restart_source(chat_id="chat")
    key = runner._session_key_for_source(source)
    entry = SessionEntry(
        session_key=key, session_id="sid", created_at=datetime.now(), updated_at=datetime.now(),
        origin=source, platform=Platform.TELEGRAM, chat_type="dm",
        resume_pending=True, resume_reason="restart_interrupted", last_resume_marked_at=datetime.now(),
    )
    runner.session_store._entries[key] = entry
    ledger.record_obligation(
        obligation_id="owed", session_key=key, platform="telegram", chat_id="chat",
        thread_id=None, content="the answer",
    )
    return runner, entry, ledger


@pytest.mark.asyncio
async def test_startup_resume_candidate_ledger_probe_reads_off_the_event_loop(tmp_path, monkeypatch, recording):
    from gateway.config import Platform
    runner, entry, _ledger = _resume_runner(tmp_path, monkeypatch)
    recording.clear()
    assert await runner._schedule_resume_pending_sessions_async(platform=Platform.TELEGRAM) == 0
    assert entry.resume_pending
    assert recording.recorded() == []


@pytest.mark.asyncio
async def test_startup_resume_candidate_ledger_probe_does_not_block_the_event_loop(tmp_path, monkeypatch):
    from gateway.config import Platform
    runner, _entry, ledger = _resume_runner(tmp_path, monkeypatch)
    monkeypatch.setattr(ledger, "ledger_enabled", lambda: True)
    real_probe = ledger.pending_resume_sessions
    beats = []

    async def work(stall):
        def stalled(turn_starts=None):
            stall()
            return real_probe(turn_starts)
        monkeypatch.setattr(ledger, "pending_resume_sessions", stalled)
        try:
            return await runner._resume_pending_candidates_async(platform=Platform.TELEGRAM)
        finally:
            monkeypatch.setattr(ledger, "pending_resume_sessions", real_probe)

    assert await _beat_while_stalled(work, beats_while_stalled=beats) == []
    assert beats
