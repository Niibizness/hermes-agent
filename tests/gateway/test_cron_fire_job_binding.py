"""The api_server's ``/api/cron/fire`` refuses a fire token pinned to another job or slot.

Second hop of the binding the dashboard route enforces (``chronos.verify.fire_claims_match_request``):
a captured token carrying a ``job_id`` / ``fire_at`` claim fires only that job and slot, while a
token without them (NAS does not mint them yet) keeps working.
"""
from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter, cors_middleware

_SLOT = "2026-12-01T09:00:00+00:00"


class _SpyProvider:
    def __init__(self):
        self.claimed: list[str] = []

    def claim_fire(self, job_id):
        self.claimed.append(job_id)
        return None  # "duplicate": admission is what this test observes, not the run


async def _fire(monkeypatch, claims: dict) -> tuple[int, list[str]]:
    spy = _SpyProvider()
    monkeypatch.setattr("cron.scheduler_provider.resolve_cron_scheduler", lambda: spy)
    monkeypatch.setattr("plugins.cron_providers.chronos.verify.get_fire_verifier",
                        lambda: (lambda **kw: {"purpose": "cron_fire", **claims}))
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": "sk-secret"}))
    app = web.Application(middlewares=[cors_middleware])
    app["api_server_adapter"] = adapter
    app.router.add_post("/api/cron/fire", adapter._handle_cron_fire)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.post("/api/cron/fire", headers={"Authorization": "Bearer nas-jwt"},
                              json={"job_id": "j1", "fire_at": _SLOT})
        return resp.status, spy.claimed


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [{"job_id": "other-job"}, {"job_id": "j1", "fire_at": "2027-01-01T00:00:00+00:00"}])
async def test_a_token_pinned_to_another_job_or_slot_claims_nothing(monkeypatch, claims):
    assert await _fire(monkeypatch, claims) == (401, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [{}, {"job_id": "j1", "fire_at": _SLOT}])
async def test_a_token_for_this_job_or_without_a_binding_is_admitted(monkeypatch, claims):
    status, claimed = await _fire(monkeypatch, claims)
    assert (status, claimed) == (200, ["j1"])
