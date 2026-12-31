"""Session stored reads resolve authorization/targets off the event loop.

The 08:25 traceback showed the Discord heartbeat blocked in
``session_worktrees -> _readable_target -> local_segment_owner -> sessions.get``: target
resolution reads SQLite synchronously. These tests block that store read and prove the loop
keeps ticking (heartbeats, desktop RPCs) while the worker waits.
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
        while not started.is_set():
            await asyncio.sleep(0)
        while ticks[0] <= seen['start']:
            await asyncio.sleep(0)
        release.set()
        reply = await task
        assert 'result' in reply, reply
        assert seen['end'] > seen['start'], 'the event loop stalled while the session read was blocked'
        return reply
    finally:
        release.set()
        beat.cancel()
        with suppress(asyncio.CancelledError):
            await beat


@pytest.mark.asyncio
async def test_blocked_worktree_target_read_does_not_stall_the_event_loop(tmp_path, monkeypatch):
    from gateway import session_worktrees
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
            monkeypatch, session_worktrees, '_readable_target',
            lambda: owner.dispatch({'id': 1, 'method': 'session.worktrees', 'params': {'session_id': ref.session_id}}))
        assert reply['result'] == {'worktrees': [
            {'path': lane, 'branch': 'feat/lane-1', 'repo': lane, 'subagent_id': 'sa-0', 'goal': 'Fix'}]}, reply
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_blocked_transcript_target_read_does_not_stall_the_event_loop(tmp_path, monkeypatch):
    from gateway import session_stored_reads

    async def handle(event):
        return 'ok'
    store, db, _authority, owner, ref = _owner(tmp_path, monkeypatch, handle)
    try:
        reply = await _assert_read_does_not_stall_loop(
            monkeypatch, session_stored_reads, '_readable_target',
            lambda: owner.dispatch({'id': 1, 'method': 'session.transcript',
                                    'params': {'session_id': ref.session_id}}))
        assert reply['result']['session_id'] == ref.session_id, reply
    finally:
        await owner.close()
        store.close_all_db_handles()
