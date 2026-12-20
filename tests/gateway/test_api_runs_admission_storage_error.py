"""POST /v1/runs whose admission write loses the state.db writer answers a retryable 503 and
keeps no reservation: an exact Idempotency-Key retry then runs the work, never replays a ghost."""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import initialize_session_authority
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_api_server_runs import _create_runs_app, _make_adapter, _use_idempotency_db
from tests.gateway.test_api_unknown_resolution import _AUTH_HEADERS, _adapter, _runs_client
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.mark.asyncio
async def test_locked_admission_write_is_503_and_exact_retry_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    db = storage_handle(tmp_path)
    executed = []

    async def answer(event):
        from gateway.session_results import execution_result
        executed.append(event.text)
        execution_result.get()["result"] = {"final_response": "ACK", "messages": []}
        return "ACK"

    runner = SimpleNamespace(session_store=store, _draining=False, _handle_message=answer,
                             persistence=db)
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="lock-owner")
    adapter = _adapter(runner, db)
    runner._adapter_for_source = lambda source: adapter
    monkeypatch.setattr(raw_holder(authority.persistence), "_WRITE_PATIENCE_S", 0.3)
    client = _runs_client(adapter)
    await client.start_server()
    headers = {**_AUTH_HEADERS, "Idempotency-Key": "locked-run"}
    body = {"input": "LOCKED", "session_id": "api-session"}
    # Another process holds the state.db writer past this owner's write patience.
    holder = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        refused = await client.post("/v1/runs", json=body, headers=headers)
        assert refused.status == 503, await refused.text()
        assert (await refused.json())["error"]["code"] == "storage_unavailable"
        assert refused.headers.get("Retry-After")
        assert not adapter._run_statuses and not adapter._run_owners and not adapter._run_idempotency_ids
        holder.execute("ROLLBACK")
        retry = await client.post("/v1/runs", json=body, headers=headers)
        assert retry.status == 202, await retry.text()
        assert (await retry.json())["replayed"] is False
        await asyncio.wait_for(asyncio.gather(*adapter._active_run_tasks.values()), 10)
        assert executed == ["LOCKED"]
    finally:
        holder.close()
        for task in adapter._active_run_tasks.values():
            task.cancel()
        await client.close()
        adapter._response_store.close()
        adapter._run_idempotency_store.close()
        store.close_all_db_handles()


def test_failed_status_write_rolls_back_for_next_reservation(tmp_path):
    adapter = _make_adapter()
    _use_idempotency_db(adapter, tmp_path / "idem.db")
    store = adapter._run_idempotency_store
    store.reserve("s", "key", "fp", "run", {"status": "queued"})
    store._conn.execute("CREATE TRIGGER reject_status BEFORE UPDATE ON run_idempotency "
                        "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.update_status("run", {"status": "running"})
    assert store.lookup("s", "key", "fp")[1]["status"] == {"status": "queued"}
    store.close()
    adapter._response_store.close()


@pytest.mark.asyncio
async def test_disconnect_leaves_contended_status_writes_to_background_closer(tmp_path, monkeypatch):
    from gateway.platforms import api_server_drain as drain

    adapter = _make_adapter()
    path = tmp_path / "idem.db"
    _use_idempotency_db(adapter, path)
    store = adapter._run_idempotency_store
    store.reserve("s", "key", "fp", "run", {"status": "queued"})
    adapter._run_idempotency_ids.add("run")
    started, closed = threading.Event(), threading.Event()
    close = store.close

    def observe_close():
        close()
        closed.set()

    def trace(statement):
        if statement.startswith("UPDATE run_idempotency"):
            started.set()

    monkeypatch.setattr(drain, "STORE_CLOSE_WAIT_S", 0.0)
    monkeypatch.setattr(store, "close", observe_close)
    store._conn.set_trace_callback(trace)
    holder = sqlite3.connect(path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        adapter._set_run_status("run", "running")
        adapter._set_run_status("run", "completed")
        assert await asyncio.to_thread(started.wait, 10)
        try:
            await asyncio.wait_for(adapter.disconnect(), 5)
            assert not closed.is_set()
        finally:
            holder.execute("ROLLBACK")
        assert await asyncio.to_thread(closed.wait, 10)
        assert holder.execute("SELECT json_extract(status_json, '$.status') FROM run_idempotency").fetchone() == (
            "completed",)
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_keyed_run_storage_leaves_event_loop_free(tmp_path, monkeypatch):
    adapter = _make_adapter()
    _use_idempotency_db(adapter, tmp_path / "idem.db")
    store = adapter._run_idempotency_store
    loop_thread = threading.get_ident()
    calls = {}

    def observe(method):
        def observed(*args, **kwargs):
            calls[method.__name__] = threading.get_ident()
            return method(*args, **kwargs)
        return observed

    for name in ("lookup", "reserve", "update_status"):
        monkeypatch.setattr(store, name, observe(getattr(store, name)))
    async with TestClient(TestServer(_create_runs_app(adapter))) as cli:
        with patch.object(adapter, "_create_agent", side_effect=RuntimeError("test failure")):
            response = await cli.post("/v1/runs", json={"input": "hello"}, headers={"Idempotency-Key": "key"})
            assert response.status == 202
            await asyncio.gather(*adapter._active_run_tasks.values())
    store.close()
    adapter._response_store.close()
    assert set(calls) == {"lookup", "reserve", "update_status"}
    assert loop_thread not in calls.values()
