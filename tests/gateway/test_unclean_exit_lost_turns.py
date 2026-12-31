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


async def _authority(runner, instance_id):
    authority = await initialize_session_authority(runner, profile_id='p', instance_id=instance_id)
    authority._schedule = lambda ref: None
    return authority


def _actor(authority):
    return AuthorityConnection(authority, Peer(), {'user_id': 'human'}).actor


def _local_source(authority, session_id):
    actor = _actor(authority)
    return SessionSource(platform=Platform.LOCAL, chat_id=f'chat-{session_id}', user_id=actor.subject), actor


async def _desktop_unknown(db, authority, session_id, request_id, text):
    source, actor = _local_source(authority, session_id)
    authority.sessions[session_id] = LiveSession(source, session_id)
    ref = SessionRef('p', session_id)
    head = await authority.submit(actor, Submission(request_id, ref, {'text': text}, 'queue'))
    claimed = db.admissions.claim(epoch=authority.epoch, session_id=session_id)
    assert claimed.admission_id == head.admission_id
    seed_messages(db, session_id, {'role': 'user', 'content': text})
    assert db.admissions.mark_unknown(epoch=authority.epoch, admission_id=head.admission_id,
                                      generation=claimed.generation) == 'unknown'
    return head.admission_id


def _status_of(db, session_id, admission_id):
    return {r.admission_id: (r.status, r.outcome)
            for r in db.admissions.list(session_id=session_id, pending_only=False)}[admission_id]


@pytest.mark.asyncio
async def test_older_clean_pause_unknown_stays_unknown_across_a_later_unclean_boot(tmp_path, monkeypatch):
    """Only unknowns owned by the dead prior life settle; an old cleanly paused unknown does not."""
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    try:
        db = store.persistence
        seed_session(db, 'old', 'local')
        seed_session(db, 'dead', 'local')
        lifecycle_ledger.record_startup(tmp_path)  # life 1 claims the sentinel
        first = await _authority(runner, 'owner-1')
        old_head = await _desktop_unknown(db, first, 'old', 'old-head', 'OLD DESKTOP WORK')
        # Life 1 exits cleanly: the old Desktop unknown must stay paused.
        lifecycle_ledger.mark_exited(0, reason='graceful_shutdown', home=tmp_path)
        assert lifecycle_ledger.record_startup(tmp_path) is None  # life 2 clean boot
        second = await _authority(runner, 'owner-2')
        assert _status_of(db, 'old', old_head) == ('unknown', None)

        dead_head = await _desktop_unknown(db, second, 'dead', 'dead-head', 'DEAD DESKTOP WORK')
        # Simulate life 2 dying without an exit path; preserve its claim start in the dead sentinel.
        sentinel = json.loads(lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path).read_text(encoding='utf-8'))
        dead_payload = {'phase': 'running', 'pid': 999_999_999, 'start_time': sentinel['start_time'],
                        'started_at': sentinel['started_at'], 'pidns': sentinel.get('pidns')}
        path = lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path)
        path.write_text(json.dumps(dead_payload), encoding='utf-8')
        assert lifecycle_ledger.record_startup(tmp_path) is not None  # life 3 unclean claim
        await _authority(runner, 'owner-3')

        assert _status_of(db, 'dead', dead_head) == ('terminal', 'interrupted')
        assert _status_of(db, 'old', old_head) == ('unknown', None), \
            'an older cleanly paused unknown was settled by a later unclean boot'
        assert not [m for m in transcript_rows(db, 'old') if m.get('display_kind') == 'failed_turn']
        notices = [m for m in transcript_rows(db, 'dead') if m.get('display_kind') == 'failed_turn']
        assert notices and 'interrupted' in notices[0]['content']
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_in_process_authority_reinit_does_not_settle_current_life_unknown(tmp_path, monkeypatch, caplog):
    """A second authority in the same process (same sentinel claim) is not a dead prior life."""
    executed = []
    with caplog.at_level(logging.WARNING):
        store, authority, head_id, follower_id, ref = await _lost_desktop_turn(
            tmp_path, monkeypatch, executed, exited_cleanly=False)
    try:
        db = authority.persistence
        # New unknown owned by the current live process life, after the unclean boot settled its prior head.
        seed_session(db, 'cur', 'local')
        current_head = await _desktop_unknown(db, authority, 'cur', 'current-head', 'CURRENT LIFE WORK')
        reinit = await _authority(authority.runner, 'owner-3')
        assert reinit.epoch > authority.epoch
        assert _status_of(db, 'cur', current_head) == ('unknown', None)
        assert _status_of(db, 's', head_id) == ('terminal', 'interrupted')
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_clean_mark_exited_shutdown_preserves_desktop_unknown(tmp_path, monkeypatch, caplog):
    """A real mark_exited clean shutdown keeps the Desktop unknown paused even across boot."""
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    try:
        db = store.persistence
        seed_session(db, 's', 'local')
        lifecycle_ledger.record_startup(tmp_path)
        first = await _authority(runner, 'owner-1')
        head = await _desktop_unknown(db, first, 's', 'head', 'DESKTOP WORK')
        lifecycle_ledger.mark_exited(0, reason='graceful_shutdown', home=tmp_path)
        assert lifecycle_ledger.record_startup(tmp_path) is None
        with caplog.at_level(logging.WARNING):
            second = await _authority(runner, 'owner-2')
        assert _status_of(db, 's', head) == ('unknown', None)
        assert second.epoch == first.epoch + 1
        assert not [m for m in transcript_rows(db, 's') if m.get('display_kind') == 'failed_turn']
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_missing_unclean_ledger_keeps_desktop_unknown_paused(tmp_path, monkeypatch):
    executed = []
    store, authority, head_id, _follower_id, _ref = await _lost_desktop_turn(
        tmp_path, monkeypatch, executed, exited_cleanly=False)
    try:
        db = authority.persistence
        # Remove the ledger and settle again: no ledger evidence -> uncertainty stays.
        lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path).unlink()
        # Create a fresh unknown for this call, since the existing one settled on the unclean boot.
        seed_session(db, 'nodger', 'local')
        current = await _desktop_unknown(db, authority, 'nodger', 'nodger-head', 'NO LEDGER WORK')
        from gateway.session_unattended_unknown import settle_recovered_unattended
        assert settle_recovered_unattended(db, authority.epoch) == 0
        assert _status_of(db, 'nodger', current) == ('unknown', None)
        assert _status_of(db, 's', head_id) == ('terminal', 'interrupted')
    finally:
        store.close_all_db_handles()


async def _authority_on(runner, instance_id, persistence):
    authority = await initialize_session_authority(
        runner, profile_id='p', instance_id=instance_id, persistence=persistence, register=False)
    authority._schedule = lambda ref: None
    return authority


def _mark_dead_life(tmp_path, sentinel):
    """Leave an unclaimed running sentinel for the life that just claimed it."""
    path = lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path)
    dead_payload = {'phase': 'running', 'pid': 999_999_999, 'start_time': sentinel['start_time'],
                    'started_at': sentinel['started_at'], 'pidns': sentinel.get('pidns')}
    path.write_text(json.dumps(dead_payload), encoding='utf-8')


@pytest.mark.asyncio
async def test_served_profile_uses_root_ledger_for_dead_life_unknown(tmp_path, monkeypatch):
    """A served profile with no per-profile sentinel settles its dead-life unknown from the root ledger."""
    from persistence_assembly import open_persistence, profile_scope

    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    served = tmp_path / 'profiles' / 'venice-chat'
    served.mkdir(parents=True)
    serving = open_persistence(profile_scope(home=served))
    try:
        seed_session(serving, 'dead', 'local')
        lifecycle_ledger.record_startup(tmp_path)  # process-level sentinel lives at the root
        first = await _authority_on(runner, 'owner-served-1', serving)
        head = await _desktop_unknown(serving, first, 'dead', 'dead-head', 'SERVED DESKTOP WORK')
        sentinel = json.loads(
            lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path).read_text(encoding='utf-8'))
        _mark_dead_life(tmp_path, sentinel)
        assert lifecycle_ledger.record_startup(tmp_path) is not None
        assert not lifecycle_ledger.get_lifecycle_sentinel_path(served).exists()
        await _authority_on(runner, 'owner-served-2', serving)
        assert _status_of(serving, 'dead', head) == ('terminal', 'interrupted')
        notices = [m for m in transcript_rows(serving, 'dead') if m.get('display_kind') == 'failed_turn']
        assert notices and 'interrupted' in notices[0]['content']
    finally:
        serving.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_served_profile_own_clean_sentinel_wins_over_unclean_root_ledger(tmp_path, monkeypatch):
    """A profile-owned sentinel is authoritative; it must not settle from an unrelated root ledger."""
    from persistence_assembly import open_persistence, profile_scope

    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    served = tmp_path / 'profiles' / 'venice-chat'
    served.mkdir(parents=True)
    serving = open_persistence(profile_scope(home=served))
    try:
        seed_session(serving, 'kept', 'local')
        lifecycle_ledger.record_startup(tmp_path)
        first = await _authority_on(runner, 'owner-served-1', serving)
        head = await _desktop_unknown(serving, first, 'kept', 'kept-head', 'CLEAN PROFILE WORK')
        # The served profile's own gateway exited cleanly.
        profile_sentinel = lifecycle_ledger.get_lifecycle_sentinel_path(served)
        profile_sentinel.parent.mkdir(parents=True, exist_ok=True)
        profile_sentinel.write_text(json.dumps(
            {'phase': 'exited', 'pid': 999_999_999, 'exit_code': 0, 'exit_reason': 'graceful_shutdown'}),
            encoding='utf-8')
        sentinel = json.loads(
            lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path).read_text(encoding='utf-8'))
        _mark_dead_life(tmp_path, sentinel)
        assert lifecycle_ledger.record_startup(tmp_path) is not None  # root is unclean
        await _authority_on(runner, 'owner-served-2', serving)
        assert _status_of(serving, 'kept', head) == ('unknown', None)
    finally:
        serving.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_dead_life_unknown_survives_intervening_epoch_bump_before_unclean_boot(tmp_path, monkeypatch):
    """A startup that bumps the epoch and dies before settling must not hide the dead life's unknown."""
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    try:
        db = store.persistence
        seed_session(db, 'dead', 'local')
        lifecycle_ledger.record_startup(tmp_path)
        first = await _authority(runner, 'owner-1')
        head = await _desktop_unknown(db, first, 'dead', 'dead-head', 'DEAD DESKTOP WORK')
        sentinel = json.loads(
            lifecycle_ledger.get_lifecycle_sentinel_path(tmp_path).read_text(encoding='utf-8'))
        _mark_dead_life(tmp_path, sentinel)
        # An intervening startup bumps the store epoch, then dies before settle_recovered_unattended.
        bumped = await db.aio.runtime.begin_epoch(instance_id='crashed-startup')
        assert bumped == first.epoch + 1
        assert lifecycle_ledger.record_startup(tmp_path) is not None
        third = await _authority(runner, 'owner-3')
        assert third.epoch == bumped + 1
        assert _status_of(db, 'dead', head) == ('terminal', 'interrupted')
        notices = [m for m in transcript_rows(db, 'dead') if m.get('display_kind') == 'failed_turn']
        assert notices and 'interrupted' in notices[0]['content']
    finally:
        store.close_all_db_handles()
