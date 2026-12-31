"""Settled webhook admissions remain closeable without repeating their turn."""
import asyncio
import hashlib
import hmac
import json
from contextlib import asynccontextmanager, suppress

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.webhook import WebhookAdapter
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.webhook_route_authority import mount_authority


@asynccontextmanager
async def settled_before_finalizer(*, compress=False):
    config = PlatformConfig(enabled=True, extra={
        "secret": "owned-secret",
        "routes": {"fixture": {"prompt": "{text}", "deliver": "log"}},
    })
    adapter = WebhookAdapter(config)
    app = web.Application()
    mount_authority(app, adapter)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    async with TestClient(TestServer(app)) as client:
        body = json.dumps({"text": "one turn only"}).encode()
        headers = {
            "X-GitHub-Delivery": "settled-before-finalizer",
            "X-Hub-Signature-256": "sha256=" + hmac.new(
                b"owned-secret", body, hashlib.sha256
            ).hexdigest(),
        }
        response = await client.post("/webhooks/fixture", data=body, headers=headers)
        assert response.status == 202, await response.text()
        runner = adapter._message_handler.__self__
        authority = runner.session_authority
        row = dict(raw_holder(authority.persistence)._read_one("SELECT * FROM session_admissions"))
        claimed = authority.persistence.admissions.claim(
            epoch=authority.epoch, session_id=row["target_session_id"]
        )
        if compress:
            logical = row["target_session_id"]
            entry = runner.session_store.lookup_by_session_id(logical)
            physical = logical + "-compressed"
            authority.persistence.lineage.publish_compression_child(
                logical,
                CompressionChild(session_id=physical, source="webhook"),
                [NewMessage.from_live({"role": "user", "content": "retained summary"})],
                require_compression_lease=False,
            )
            assert runner.session_store.advance_compression_session(
                entry.session_key, logical, physical
            ) is not None
            # The logical webhook still owns terminal settlement/finalization
            # after its physical transcript rotates.
            raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET ended_at=NULL WHERE id=?", (logical,)
            ))
            row["physical_session_id"] = physical
        authority.persistence.admissions.settle(
            epoch=authority.epoch,
            admission_id=row["admission_id"],
            generation=claimed.generation,
            outcome="completed",
        )
        # Crash after the durable settlement but before the process-local finalizer.
        for task in list(adapter._background_tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert authority.persistence.sessions.get(row["target_session_id"]).ended_at is None
        yield client, body, headers, runner, authority, row


@pytest.mark.asyncio
async def test_restart_finalizes_settled_webhook_without_provider_retry(monkeypatch):
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway import run_runtime
        from gateway.session_authority import initialize_session_authority

        async def skip_unrelated_hosted_service(_runner):
            return None

        monkeypatch.setattr(
            "gateway.session_hosted_service.ensure_hosted_service",
            skip_unrelated_hosted_service,
        )
        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        scheduled = []
        restarted._schedule = scheduled.append

        await run_runtime.recover_gateway_native_sessions(runner)

        saved = session_row(authority.persistence, row["target_session_id"])
        assert saved["end_reason"] == "webhook_complete"
        assert scheduled == []
        assert len(raw_holder(authority.persistence)._read_all("SELECT * FROM session_admissions")) == 1


@pytest.mark.asyncio
async def test_restart_reauthorizes_compressed_route_but_finalizes_logical_webhook():
    async with settled_before_finalizer(compress=True) as (
        _client, _body, _headers, runner, authority, row
    ):
        from gateway.platforms.webhook_ingress import recover_webhook_finalizations
        from gateway.session_authority import initialize_session_authority

        logical = row["target_session_id"]
        physical = row["physical_session_id"]
        entry = runner.session_store.lookup_by_session_id(physical)
        unrelated = physical + "-branch"
        seed_session(
            authority.persistence,
            unrelated,
            "webhook",
            parent_session_id=physical,
            model_config={"_branched_from": physical},
        )
        unrelated_before = session_row(authority.persistence, unrelated)

        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        scheduled = []
        restarted._schedule = scheduled.append
        sent = []

        async def forbid_send(*args, **kwargs):
            sent.append((args, kwargs))

        adapter = runner._adapter_for_source(entry.origin)
        adapter.send = forbid_send

        results = await recover_webhook_finalizations(restarted)

        assert results == {logical: "finalized"}
        assert authority.persistence.sessions.get(logical).end_reason == "webhook_complete"
        assert authority.persistence.sessions.get(physical).ended_at is None
        assert session_row(authority.persistence, unrelated) == unrelated_before
        assert scheduled == []
        assert sent == []
        admissions = raw_holder(authority.persistence)._read_all("SELECT * FROM session_admissions")
        assert len(admissions) == 1
        assert admissions[0]["target_session_id"] == logical
        assert admissions[0]["status"] == "terminal"


@pytest.mark.asyncio
async def test_duplicate_request_finalizes_settled_webhook_without_reexecution():
    async with settled_before_finalizer() as (client, body, headers, _runner, authority, row):
        scheduled = []
        authority._schedule = scheduled.append
        response = await client.post("/webhooks/fixture", data=body, headers=headers)

        assert response.status == 200, await response.text()
        assert (await response.json())["status"] == "duplicate"
        assert authority.persistence.sessions.get(row["target_session_id"]).end_reason == "webhook_complete"
        assert scheduled == []
        assert len(raw_holder(authority.persistence)._read_all("SELECT * FROM session_admissions")) == 1


@pytest.mark.asyncio
async def test_restart_finalizes_valid_webhook_past_a_corrupt_admission_row():
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway.platforms.webhook_ingress import recover_webhook_finalizations
        from gateway.session_authority import initialize_session_authority

        sid = row["target_session_id"]
        # SQLite reads text up to the NUL and judges this valid JSON; Python's decoder refuses the tail.
        damaged = json.dumps(json.loads(row["payload_json"])) + "\x00tail"
        raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute(
            "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, lineage_json,"
            " payload_json, payload_digest, intent, status, generation) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("corrupt-admission", "corrupt-request", row["principal_id"], sid, "[]", damaged, "d", "queue",
             "terminal", 1)))
        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        restarted._schedule = lambda *_args: None

        assert authority.persistence.admissions.unfinalized_webhook_admissions() == [row["admission_id"]]
        assert await recover_webhook_finalizations(restarted) == {sid: "finalized"}
        assert authority.persistence.sessions.get(sid).end_reason == "webhook_complete"


@pytest.mark.asyncio
async def test_restart_webhook_finalization_reads_run_off_the_event_loop():
    """The admission scan, row read, route lookup and finalizing write all run on workers."""
    import hermes_state_loop_guard as guard
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway.platforms.webhook_ingress import recover_webhook_finalizations
        from gateway.session_authority import initialize_session_authority

        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        restarted._schedule = lambda *_args: None
        guard.install("record")
        guard.clear()
        try:
            results = await recover_webhook_finalizations(restarted)
            recorded = guard.recorded()
        finally:
            guard.uninstall()
        assert results == {row["target_session_id"]: "finalized"}
        assert recorded == []


@pytest.mark.asyncio
async def test_restart_webhook_finalization_does_not_block_the_event_loop(monkeypatch):
    """A stalled admission scan must not stop the owner loop's heartbeat."""
    import threading
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway.platforms.webhook_ingress import recover_webhook_finalizations
        from gateway.session_authority import initialize_session_authority

        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        restarted._schedule = lambda *_args: None
        admissions = restarted.persistence.admissions
        entered, release = threading.Event(), threading.Event()
        beats = 0
        beats_while_stalled = []
        stop = False
        real_scan = admissions.unfinalized_webhook_admissions

        def stalled_scan():
            entered.set()
            release.wait(3)
            beats_while_stalled.append(beats)
            return real_scan()

        monkeypatch.setattr(admissions, "unfinalized_webhook_admissions", stalled_scan)

        async def heartbeat():
            nonlocal beats
            while not stop:
                beats += 1
                await asyncio.sleep(0.01)  # health: allow HX013 -- the heartbeat tick is what proves the loop stayed responsive

        async def control():
            await asyncio.to_thread(entered.wait, 5)
            await asyncio.sleep(0.12)  # health: allow HX013 -- lets the heartbeat tick while the worker is deliberately stalled
            release.set()

        heartbeat_task = asyncio.create_task(heartbeat())
        await asyncio.sleep(0)
        beats_before = beats
        work = asyncio.create_task(recover_webhook_finalizations(restarted))
        control_task = asyncio.create_task(control())
        try:
            results = await asyncio.wait_for(work, 10)
            await control_task
        finally:
            release.set()
            stop = True
            await heartbeat_task
        assert results == {row["target_session_id"]: "finalized"}
        assert beats_while_stalled and beats_while_stalled[0] > beats_before + 2, (
            "the event loop stopped ticking while the webhook admission scan was stalled"
        )


@pytest.mark.asyncio
async def test_concurrent_webhook_recovery_passes_are_serialized(monkeypatch):
    """A second concurrent recovery pass waits for the first instead of racing the finalizer."""
    import threading
    import time
    from gateway.platforms import webhook_ingress
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway.session_authority import initialize_session_authority
        restarted = await initialize_session_authority(
            runner, profile_id=authority.profile_id, instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        restarted._schedule = lambda *_args: None
        real_finalize = webhook_ingress.finalize_webhook
        guard = threading.Lock()
        state = {"active": 0, "max_active": 0, "calls": 0}

        def slow_finalize(auth, receipt):
            with guard:
                state["active"] += 1
                state["calls"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            try:
                time.sleep(0.05)  # health: allow HX013 -- widens the overlap window under test
                return real_finalize(auth, receipt)
            finally:
                with guard:
                    state["active"] -= 1

        monkeypatch.setattr(webhook_ingress, "finalize_webhook", slow_finalize)
        first, second = await asyncio.gather(
            webhook_ingress.recover_webhook_finalizations(restarted),
            webhook_ingress.recover_webhook_finalizations(restarted),
        )
        assert state["max_active"] == 1
        assert state["calls"] == 1
        finalized = [r for r in (first, second) if r]
        assert finalized == [{row["target_session_id"]: "finalized"}]
        assert authority.persistence.sessions.get(row["target_session_id"]).end_reason == "webhook_complete"
        assert authority.persistence.admissions.unfinalized_webhook_admissions() == []


@pytest.mark.asyncio
async def test_cancelled_webhook_recovery_releases_the_lock_and_finalizes(monkeypatch):
    """Cancellation mid-loop propagates, releases the per-authority pass lock, and leaves no half-state."""
    import threading
    from gateway.platforms import webhook_ingress
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway.session_authority import initialize_session_authority
        restarted = await initialize_session_authority(
            runner, profile_id=authority.profile_id, instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        restarted._schedule = lambda *_args: None
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        real_finalize = webhook_ingress.finalize_webhook

        def blocking_finalize(auth, receipt):
            entered.set()
            release.wait(5)
            try:
                return real_finalize(auth, receipt)
            finally:
                finished.set()

        monkeypatch.setattr(webhook_ingress, "finalize_webhook", blocking_finalize)
        task = asyncio.create_task(webhook_ingress.recover_webhook_finalizations(restarted))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.to_thread(finished.wait, 5)
        assert not restarted._webhook_finalization_lock.locked()
        assert authority.persistence.sessions.get(row["target_session_id"]).end_reason == "webhook_complete"
        # A later pass sees nothing left to finalize and does not error.
        assert await webhook_ingress.recover_webhook_finalizations(restarted) == {}
