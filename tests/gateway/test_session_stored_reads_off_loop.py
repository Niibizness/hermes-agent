"""Session stored reads keep SQLite reads in workers and authorization/publication on the owner loop.

The 08:25 traceback showed the Discord heartbeat blocked in
``session_worktrees -> _readable_target -> local_segment_owner -> sessions.get``: target
resolution reads SQLite synchronously. These tests block the worker read and prove the loop
keeps ticking (heartbeats, desktop RPCs) while the worker waits, and that publication/
authorization stay on the owner event-loop thread.
"""
import asyncio
import threading
from contextlib import suppress

import pytest

from tests.gateway.test_session_mutation_model_busy import _owner


def _checkout(path, branch):
    (path / '.git').mkdir(parents=True)
    (path / '.git' / 'HEAD').write_text(f'ref: refs/heads/{branch}\n', encoding='utf-8')
    return str(path)


async def _assert_read_does_not_stall_loop(monkeypatch, module, attribute, call):
    ticks = [0]
    seen = {}

    async def heartbeat():
        while True:
            ticks[0] += 1
            await asyncio.sleep(0)

    beat = asyncio.create_task(heartbeat())
    release = threading.Event()
    try:
        while ticks[0] == 0:
            await asyncio.sleep(0)
        started = threading.Event()
        original = getattr(module, attribute)

        def blocking(*args, **kwargs):
            seen['thread'] = threading.current_thread().name
            seen['start'] = ticks[0]
            started.set()
            release.wait(timeout=5.0)
            seen['end'] = ticks[0]
            return original(*args, **kwargs)

        monkeypatch.setattr(module, attribute, blocking)

        def unblock_a_sync_bug():
            # If the read still ran on the loop thread the loop is frozen; unblock it so the
            # assertion below fails instead of hanging.
            if started.wait(timeout=2.0) and not release.wait(timeout=0.5):
                release.set()

        threading.Thread(target=unblock_a_sync_bug, daemon=True).start()
        task = asyncio.create_task(call())
        while not started.is_set() and not task.done():
            await asyncio.sleep(0)
        assert seen.get('thread') != threading.current_thread().name, 'the read ran on the owner loop thread'
        # let the heartbeat tick at least a few times while the worker is still blocked
        for _ in range(2000):
            if ticks[0] > seen['start'] + 2:
                break
            await asyncio.sleep(0)
        seen['blocked_ticks'] = ticks[0] - seen['start']
        release.set()
        reply = await task
        assert 'result' in reply, reply
        assert seen['blocked_ticks'] > 0, 'the event loop stalled while the session read was blocked'
        return reply
    finally:
        release.set()
        beat.cancel()
        with suppress(asyncio.CancelledError):
            await beat


@pytest.mark.asyncio
async def test_blocked_worktree_target_read_does_not_stall_the_event_loop(tmp_path, monkeypatch):
    from gateway import session_local_recovery, session_worktrees
    from gateway.session_local_recovery import transcript_target

    async def handle(event):
        return 'ok'
    store, db, authority, owner, ref = _owner(tmp_path, monkeypatch, handle)
    try:
        lane = _checkout(tmp_path / 'lane-1', 'feat/lane-1')
        target = transcript_target(authority, ref)
        db.sessions.patch_model_config(target, {'_worktrees': [{'path': lane, 'subagent_id': 'sa-0', 'goal': 'Fix'}]})
        db.sessions.end(target, 'cli_close')
        del authority.sessions[ref.session_id]

        reply = await _assert_read_does_not_stall_loop(
            monkeypatch, session_local_recovery, 'prepare_local_session',
            lambda: owner.dispatch({'id': 1, 'method': 'session.worktrees', 'params': {'session_id': ref.session_id}}))
        assert reply['result'] == {'worktrees': [
            {'path': lane, 'branch': 'feat/lane-1', 'repo': lane, 'subagent_id': 'sa-0', 'goal': 'Fix'}]}, reply
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_blocked_transcript_target_read_does_not_stall_the_event_loop(tmp_path, monkeypatch):
    from gateway import session_local_recovery

    async def handle(event):
        return 'ok'
    store, db, _authority, owner, ref = _owner(tmp_path, monkeypatch, handle)
    try:
        reply = await _assert_read_does_not_stall_loop(
            monkeypatch, session_local_recovery, 'prepare_local_session',
            lambda: owner.dispatch({'id': 1, 'method': 'session.transcript',
                                    'params': {'session_id': ref.session_id}}))
        assert reply['result']['session_id'] == ref.session_id, reply
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_cold_restore_publication_stays_on_the_owner_loop(tmp_path, monkeypatch):
    """A cold local session read prepares in a worker but publishes/authorizes on the owner loop."""
    from gateway import session_local_recovery

    async def handle(event):
        return 'ok'
    store, db, authority, owner, ref = _owner(tmp_path, monkeypatch, handle)
    try:
        target = session_local_recovery.transcript_target(authority, ref)
        db.sessions.end(target, 'cli_close')
        del authority.sessions[ref.session_id]

        calls = []
        real_publish = session_local_recovery.publish_local_session

        def recording_publish(authority_, sid, prepared, **kw):
            try:
                loop = asyncio.get_running_loop()
                on_loop = loop is not None
            except RuntimeError:
                on_loop = False
            calls.append((threading.current_thread().name, threading.current_thread() is threading.main_thread(),
                          on_loop, asyncio.current_task() is not None))
            return real_publish(authority_, sid, prepared, **kw)

        monkeypatch.setattr(session_local_recovery, 'publish_local_session', recording_publish)
        reply = await owner.dispatch({'id': 1, 'method': 'session.transcript',
                                      'params': {'session_id': ref.session_id}})
        assert 'result' in reply, reply
        assert calls, 'cold restore did not publish the stored local session'
        assert all(on_loop and main for _name, main, on_loop, _task in calls), calls
        assert ref.session_id in authority.sessions
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_routed_cold_restore_schedules_resumes_on_the_owner_loop(tmp_path, monkeypatch):
    """A cold routed session with pending detached-resume slots is published on the loop, never
    by a worker thread (where ``_start_detached_resumes`` would call ``asyncio.create_task``)."""
    from gateway import run_runtime, session_route_recovery
    from gateway.config import Platform
    from gateway.session import SessionSource

    async def handle(event):
        return 'ok'
    store, db, authority, owner, ref = _owner(tmp_path, monkeypatch, handle)
    authority.runner._restored_source = lambda entry: entry.origin
    try:
        # A messaging lane session row + route, cold (not in authority.sessions).
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='chat-cold', user_id='user-cold', chat_type='dm')
        authority.register(source)
        sid = next(s for s in authority.sessions if s != ref.session_id)
        del authority.sessions[sid]
        authority.detached_resume_slots[sid] = ({}, {})
        scheduled = []

        def recording_start(runner, auth):
            scheduled.append((threading.current_thread() is threading.main_thread(),
                              asyncio.get_running_loop() is not None))
            return None

        monkeypatch.setattr(run_runtime, '_start_detached_resumes', recording_start)
        publish_calls = []
        real_publish = session_route_recovery.publish_routed_session

        def recording_publish(authority_, sid_, plan):
            publish_calls.append((threading.current_thread() is threading.main_thread(),
                                  asyncio.get_running_loop() is not None))
            return real_publish(authority_, sid_, plan)

        monkeypatch.setattr(session_route_recovery, 'publish_routed_session', recording_publish)
        reply = await owner.dispatch({'id': 1, 'method': 'session.transcript',
                                      'params': {'session_id': sid}})
        assert 'result' in reply, reply
        assert publish_calls and all(on_main and on_loop for on_main, on_loop in publish_calls), publish_calls
        assert scheduled and all(on_main and on_loop for on_main, on_loop in scheduled), scheduled
        assert sid in authority.sessions
    finally:
        await owner.close()
        store.close_all_db_handles()
