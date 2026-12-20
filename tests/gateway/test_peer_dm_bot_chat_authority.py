"""A peer turn into the canonical Bot Chat under session authority is that chat's own admission.

``hermes peer dm`` / ``peer run`` reach the API edge; under the unified runtime the Bot Chat is
a LOCAL session whose only writer is the authority FIFO, so the turn goes through the
``bot_relay.deliver`` door (``gateway/session_bot.py``) and the reply is its admission's
receipt. Binding the chat as an API conversation would be a second writer (``permission_denied``).
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from gateway.session_contract import SessionActor
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session

AUTHOR = {"id": "bot:cto", "name": "cto", "is_bot": True}


@pytest_asyncio.fixture
async def peer(tmp_path, monkeypatch, api_store):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local import create_local_session
    from gateway.session_local_title import title_new_session

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    monkeypatch.setattr('bots.dm_delivery._LIVE_WAIT_SECONDS', 2.0)
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _evict_cached_agent=lambda route: None, persistence=api_store(store.persistence))
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='fixture')
    owner = SessionActor('uid:1000', 'default', frozenset({'session:create', 'session:read', 'session:submit'}), 'native')
    chat = create_local_session(authority, owner, {'request_id': 'bot', 'source': 'gui', 'cwd': str(tmp_path),
                                                    'model': 'fixture', 'toolsets': []})
    title_new_session(authority, chat, 'Bot Chat')
    seed_session(authority.persistence, 'scratch', 'api_server')
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    adapter.gateway_runner = runner
    adapter._home_stores[str(tmp_path)] = authority.persistence
    from gateway.config import Platform
    runner.adapters[Platform.API_SERVER] = adapter
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    executed = []

    async def execute(authority, ref, row):
        text = row['payload']['text']
        executed.append((ref.session_id, row['principal_id'], text, row['payload'].get('local_automation_v1', {}).get('turn_author')))
        if text == 'fail':
            raise RuntimeError('provider said 429')
        return 'pong'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    app = web.Application()
    app.router.add_post("/api/sessions/{session_id}/chat", adapter._handle_session_chat)
    app.router.add_post("/api/sessions/{session_id}/chat/stream", adapter._handle_session_chat_stream)
    app.router.add_post("/v1/runs", adapter._handle_runs)
    app.router.add_get("/v1/runs/{run_id}", adapter._handle_get_run)
    try:
        async with TestClient(TestServer(app)) as cli:
            yield SimpleNamespace(cli=cli, authority=authority, chat=chat.session_id, executed=executed,
                                  adapter=adapter, home=tmp_path)
    finally:
        adapter._response_store.close()
        adapter._run_idempotency_store.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_peer_run_reconciles_mailbox_failure(peer, monkeypatch, committed):
    from gateway import session_bot

    async def unavailable(*args, **kwargs):
        raise PermissionError("mailbox unavailable")

    headers = {"Idempotency-Key": "peer-retry"}
    body = {"input": "once", "session_id": peer.chat}
    with monkeypatch.context() as patch:
        patch.setattr(session_bot, "_publish_result" if committed else "read_receipt", unavailable)
        first = await peer.cli.post("/v1/runs", json=body, headers=headers)
        if committed:
            assert first.status == 202, await first.text()
        else:
            assert first.status == 503, await first.text()
            assert first.headers.get("Retry-After")
            assert (await first.json())["error"]["code"] == "storage_unavailable"
            assert not peer.adapter._run_statuses and not peer.adapter._run_owners
            assert not peer.adapter._run_streams and not peer.adapter._run_idempotency_ids
    retry = await peer.cli.post("/v1/runs", json=body, headers=headers)
    assert retry.status == 202, await retry.text()
    result = await retry.json()
    assert result["replayed"] is committed
    await asyncio.wait_for(asyncio.gather(*peer.adapter._active_run_tasks.values()), 10)
    status = await (await peer.cli.get("/v1/runs/" + result["run_id"])).json()
    assert status["status"] == "completed" and status["output"] == "pong"
    assert [turn[2] for turn in peer.executed] == ["once"]


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_cancelled_peer_admission_reconciles_before_key_reuse(peer, monkeypatch, committed):
    from gateway import session_bot

    entered, resume = asyncio.Event(), asyncio.Event()
    publish = session_bot._publish_result

    async def blocked(*args):
        entered.set()
        await resume.wait()
        if committed:
            return await publish(*args)
        raise PermissionError("mailbox unavailable")

    headers = {"Idempotency-Key": "cancel-admission"}
    body = {"input": "once", "session_id": peer.chat}
    request = make_mocked_request("POST", "/v1/runs", headers=headers)
    request.json = AsyncMock(return_value=body)
    with monkeypatch.context() as patch:
        patch.setattr(session_bot, "_publish_result" if committed else "read_receipt", blocked)
        handler = asyncio.create_task(peer.adapter._handle_runs(request))
        await asyncio.wait_for(entered.wait(), 10)
        handler.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(handler, 10)
    retry = await peer.cli.post("/v1/runs", json=body, headers=headers)
    assert retry.status == 202, await retry.text()
    result = await retry.json()
    assert result["replayed"] is committed
    await asyncio.wait_for(asyncio.gather(*peer.adapter._active_run_tasks.values()), 10)
    assert peer.adapter._run_statuses[result["run_id"]]["status"] == "completed"
    assert [turn[2] for turn in peer.executed] == ["once"]


@pytest.mark.asyncio
async def test_refused_peer_retries_failed_reservation_delete(peer, monkeypatch):
    store = peer.adapter._run_idempotency_store
    store._conn.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON run_idempotency "
                        "BEGIN SELECT RAISE(ABORT, 'delete failed'); END")
    headers = {"Idempotency-Key": "retry-delete"}
    body = {"input": "once", "session_id": peer.chat}
    with monkeypatch.context() as patch:
        patch.setattr("gateway.session_bot.read_receipt", AsyncMock(side_effect=PermissionError()))
        first = await peer.cli.post("/v1/runs", json=body, headers=headers)
        assert first.status == 503 and first.headers.get("Retry-After")
    blocked = await peer.cli.post("/v1/runs", json=body, headers=headers)
    assert blocked.status == 503 and not peer.executed
    store._conn.execute("DROP TRIGGER reject_delete")
    retry = await peer.cli.post("/v1/runs", json=body, headers=headers)
    assert retry.status == 202 and not (await retry.json())["replayed"]
    await asyncio.wait_for(asyncio.gather(*peer.adapter._active_run_tasks.values()), 10)
    assert [turn[2] for turn in peer.executed] == ["once"]
    assert len(peer.adapter._run_statuses) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_peer_recovers_unpublished_admission_and_follows_transient_retry(peer, monkeypatch, persistent):
    from gateway import session_bot

    attempts = []

    async def transient(authority, ref, row):
        attempts.append(row["request_id"])
        if len(attempts) == 1:
            authority.pending_results[row["admission_id"]] = {
                "result": {"final_response": "", "failed": True, "error": "HTTP 503 server error"}, "usage": {}}
            return ""
        return "pong"

    monkeypatch.setattr("gateway.session_finite.execute_finite_admission", transient)
    if persistent:
        write = session_bot.write_receipt

        async def pin_only(home, record, **kwargs):
            if record.get("admission_id"):
                raise PermissionError("cannot publish any receipt")
            return await write(home, record, **kwargs)

        monkeypatch.setattr(session_bot, "write_receipt", pin_only)
    else:
        monkeypatch.setattr(session_bot, "_publish_result", AsyncMock(side_effect=PermissionError()))
    response = await peer.cli.post("/v1/runs", json={"input": "once", "session_id": peer.chat},
                                   headers={"Idempotency-Key": "transient"})
    assert response.status == 202, await response.text()
    run_id = (await response.json())["run_id"]
    await asyncio.wait_for(asyncio.gather(*peer.adapter._active_run_tasks.values()), 5)
    status = peer.adapter._run_statuses[run_id]
    identity = "bot:" + status["delivery_id"]
    if persistent:
        assert status["status"] == "failed" and "503" in status["error"]
        assert attempts == [identity]
        return
    assert status["status"] == "completed" and status["output"] == "pong"
    assert attempts == [identity, identity + ":retry"]
    receipt = peer.home / "runtime" / "bot_live_delivery" / (status["delivery_id"] + ".json")
    assert json.loads(receipt.read_text())["retry_admission_id"]


@pytest.mark.asyncio
async def test_peer_dm_into_the_bot_chat_is_the_chats_own_admission(peer):
    resp = await peer.cli.post(f"/api/sessions/{peer.chat}/chat", json={"message": "ping", "author": AUTHOR})
    body = await resp.json()
    assert resp.status == 200, body
    assert body['message']['content'] == 'pong' and body['delivery_id']
    assert peer.executed == [(peer.chat, 'automation:' + peer.authority.sessions[peer.chat].route, 'ping', AUTHOR)]
    # The receipt is durable and exact: the same delivery reads back settled, no re-execution.
    record = json.loads((peer.home / 'runtime' / 'bot_live_delivery' / f"{body['delivery_id']}.json").read_text())
    assert record['status'] == 'settled' and record['session_id'] == peer.chat
    rows = raw_holder(peer.authority.persistence)._read_all("SELECT principal_id FROM session_admissions WHERE principal_id='api'")
    assert rows == [], 'the Bot Chat was never bound as an API conversation'


@pytest.mark.asyncio
async def test_streamed_peer_dm_and_peer_run_ride_the_same_door(peer):
    resp = await peer.cli.post(f"/api/sessions/{peer.chat}/chat/stream", json={"message": "ping", "author": AUTHOR})
    assert resp.status == 200, await resp.text()
    assert resp.content_type == "text/event-stream"
    names = [line[7:] for line in (await resp.text()).splitlines() if line.startswith('event: ')]
    assert names[0] == 'run.started' and 'assistant.completed' in names and names[-1] == 'done'

    resp = await peer.cli.post("/v1/runs", json={"input": "fail", "session_id": peer.chat, "author": AUTHOR})
    run_id = (await resp.json())['run_id']
    for _ in range(100):
        status = await (await peer.cli.get(f"/v1/runs/{run_id}")).json()
        if status['status'] in ('completed', 'failed', 'cancelled'):
            break
        await asyncio.sleep(0.05)
    assert status['status'] == 'failed' and status['delivery_id'], status
    assert [text for _, _, text, _ in peer.executed] == ['ping', 'fail']
    # A turn into any other session still runs as an ordinary API admission.
    resp = await peer.cli.post("/api/sessions/scratch/chat", json={"message": "elsewhere"})
    assert resp.status == 200 and [text for _, _, text, _ in peer.executed][-1] == 'elsewhere'
    assert raw_holder(peer.authority.persistence)._read_all("SELECT 1 FROM session_admissions WHERE principal_id='api'")
