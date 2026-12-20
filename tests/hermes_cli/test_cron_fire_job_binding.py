"""The dashboard's ``/api/cron/fire`` refuses a fire token pinned to another job or slot.

A verified fire token used to admit any ``job_id`` in the body, so one captured token could fire any
job until it expired. A token carrying a ``job_id`` / ``fire_at`` claim now fires only that job and
slot; a token without them (NAS does not mint them yet) keeps working.
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

import hermes_cli.web_server_cron as _web_server_cron
from hermes_cli import web_server

_SLOT = "2026-12-01T09:00:00+00:00"


@pytest.fixture
def fire(monkeypatch):
    """POST a fire for job ``j1`` at ``_SLOT`` with a token carrying ``claims``; returns (status, forwarded)."""
    forwarded: list[str] = []

    async def fake_forward(profile, job_id, authorization, **kwargs):
        forwarded.append(job_id)
        return 202, {"status": "accepted", "job_id": job_id}

    monkeypatch.setattr(_web_server_cron, "_find_cron_job_profile", lambda jid: "default")
    monkeypatch.setattr(_web_server_cron, "_forward_cron_fire_to_gateway", fake_forward)
    monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)

    def _post(claims: dict):
        monkeypatch.setattr("plugins.cron_providers.chronos.verify.get_fire_verifier",
                            lambda: (lambda **kw: {"purpose": "cron_fire", **claims}))
        with TestClient(web_server.app) as client:
            resp = client.post("/api/cron/fire", headers={"Authorization": "Bearer nas-jwt"},
                               json={"job_id": "j1", "fire_at": _SLOT})
        return resp.status_code, forwarded

    return _post


@pytest.mark.parametrize("claims", [{"job_id": "other-job"}, {"job_id": "j1", "fire_at": "2027-01-01T00:00:00+00:00"}])
def test_a_token_pinned_to_another_job_or_slot_fires_nothing(fire, claims):
    assert fire(claims) == (401, [])


@pytest.mark.parametrize("claims", [{}, {"job_id": "j1"}, {"job_id": "j1", "fire_at": _SLOT}])
def test_a_token_for_this_job_or_without_a_binding_is_forwarded(fire, claims):
    assert fire(claims) == (202, ["j1"])


@pytest.mark.parametrize("fire_at", ["2026-12-01T09:00:00Z", "2026-12-01T09:00:00", 1796115600, "1796115600"])
def test_a_slot_pinned_in_another_format_still_matches(fire, fire_at):
    """NAS may mint ``fire_at`` as epoch seconds or with ``Z``: the same instant is the same slot."""
    assert fire({"job_id": "j1", "fire_at": fire_at}) == (202, ["j1"])


def test_fire_at_is_compared_as_an_instant():
    from plugins.cron_providers.chronos.verify import fire_claims_match_request
    body = {"job_id": "j1", "fire_at": _SLOT}
    assert fire_claims_match_request({"fire_at": "2026-12-01T10:00:00+01:00"}, body)
    assert not fire_claims_match_request({"fire_at": 1796115601}, body)
