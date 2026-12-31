"""Boot recovery settles Desktop/TUI/API unknown admissions only on a ledger-confirmed unclean exit.

A clean shutdown (or a missing ledger) must preserve the uncertainty pause: the lost turn stays
``unknown`` and queued input stays blocked behind an explicit Discard. After an unclean gateway
death the lifecycle ledger proves the exit path never ran, so the dead owner's non-chat turn is
settled ``interrupted`` with the transcript notice and the FIFO continues — never replayed.
"""
from __future__ import annotations

import json
import logging
import queue
from types import SimpleNamespace

import pytest

from gateway import lifecycle_ledger
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from gateway.session_authority import LiveSession, initialize_session_authority
from gateway.session_contract import SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.waiting import async_wait_until


class Peer:
    def __init__(self):
        self.frames = queue.Queue()

    def write(self, frame):
        self.frames.put(frame)
        return True


def _runner(tmp_path, monkeypatch, executed):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())

    async def answer(event):
        from gateway.session_results import execution_result
        executed.append(event.text)
        execution_result.get()['result'] = {'final_response': 'ACK_' + event.text, 'completed': True, 'messages': []}
        return 'ACK_' + event.text

    runner = SimpleNamespace(_session_db=store.persistence, session_store=store, _draining=False,
                             adapters={}, _handle_message=answer, _adapter_for_source=lambda source: None)
    return store, runner


def _write_ledger(tmp_path, *, exited_cleanly):
    path = lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if exited_cleanly:
        payload = {'phase': 'exited', 'pid': 999_999_999, 'exit_code': 0, 'exit_reason': 'graceful_shutdown'}
    else:
        payload = {'phase': 'running', 'pid': 999_999_999, 'started_at': 1.0}
    path.write_text(json.dumps(payload), encoding='utf-8')
    # The real gateway claims the sentinel at boot; this carries the prior-life verdict forward.
    lifecycle_ledger.record_startup(tmp_path)


async def _lost_desktop_turn(tmp_path, monkeypatch, executed, *, exited_cleanly):
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store.persistence
    seed_session(db, 's', 'local')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first._schedule = lambda ref: None
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    source = SessionSource(platform=Platform.LOCAL, chat_id='local', user_id=actor.subject)
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    head = await first.submit(actor, Submission('head', ref, {'text': 'DESKTOP WORK'}, 'queue'))
    follower = await first.submit(actor, Submission('follower', ref, {'text': 'FOLLOWER'}, 'queue'))
    claimed = db.admissions.claim(epoch=first.epoch, session_id='s')
    assert claimed.admission_id == head.admission_id
    # The turn got far enough to persist a transcript row + tool result before the process died.
    seed_messages(db, 's', {'role': 'user', 'content': 'DESKTOP WORK'},
                  {'role': 'tool', 'content': 'tool result', 'tool_call_id': 'c1'})
    _write_ledger(tmp_path, exited_cleanly=exited_cleanly)
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    return store, second, head.admission_id, follower.admission_id, ref


def _statuses(db):
    return {r.admission_id: (r.status, r.outcome) for r in db.admissions.list(session_id='s', pending_only=False)}


@pytest.mark.asyncio
async def test_unclean_exit_settles_desktop_unknown_interrupted_with_notice_and_runs_follower(tmp_path, monkeypatch, caplog):
    executed = []
    with caplog.at_level(logging.WARNING):
        store, authority, head_id, follower_id, ref = await _lost_desktop_turn(
            tmp_path, monkeypatch, executed, exited_cleanly=False)
    try:
        db = authority.persistence
        assert 'unknown_execution' not in caplog.text
        assert _statuses(db)[head_id] == ('terminal', 'interrupted')
        assert _statuses(db)[follower_id] == ('queued', None)
        rows = transcript_rows(db, 's')
        notices = [m for m in rows if m.get('display_kind') == 'failed_turn']
        assert notices and 'interrupted' in notices[0]['content'] and 'not be run again' in notices[0]['content']
        # The unknown fence is gone: the FIFO head is claimable again (the turn was never replayed).
        next_claim = db.admissions.claim(epoch=authority.epoch, session_id='s')
        assert next_claim is not None and next_claim.admission_id == follower_id
        assert executed == []  # nothing was auto-replayed
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_clean_exit_preserves_desktop_unknown_uncertainty(tmp_path, monkeypatch, caplog):
    executed = []
    with caplog.at_level(logging.WARNING):
        store, authority, head_id, follower_id, ref = await _lost_desktop_turn(
            tmp_path, monkeypatch, executed, exited_cleanly=True)
    try:
        db = authority.persistence
        assert _statuses(db)[head_id] == ('unknown', None)
        assert _statuses(db)[follower_id] == ('queued', None)
        warnings = [r.getMessage() for r in caplog.records if 'unknown_execution' in r.getMessage()]
        assert any(f'admission {head_id}' in line and '/discard' in line for line in warnings), caplog.text
        assert not [m for m in transcript_rows(db, 's') if m.get('display_kind') == 'failed_turn']
        authority._schedule(ref)
        live = authority.sessions['s']
        await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain paused')
        assert executed == []
        assert _statuses(db)[follower_id] == ('queued', None)
    finally:
        store.close_all_db_handles()
