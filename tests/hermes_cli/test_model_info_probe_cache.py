"""/api/model/info's context-length probe: single-flight, cached, never started for an anonymous caller.

The route is public. It used to start a fresh pool and a credentialed probe of ``model.base_url`` on
every request and abandon it after the 5 s budget, so an anonymous flood against a slow endpoint
piled up threads and outbound calls carrying the operator's key.
"""
from __future__ import annotations

import threading

import pytest

from tests.waiting import wait_until


@pytest.fixture
def probes(monkeypatch):
    """A fresh probe cache, a configured custom endpoint, and a counting context-length probe."""
    from hermes_cli.web_routers import models as router

    monkeypatch.setattr(router, "_CONTEXT_PROBES", router._ContextProbes())
    monkeypatch.setattr(router, "_load_config_scoped", lambda profile: {
        "model": {"default": "lab-model", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}})
    calls: list[str] = []
    release = threading.Event()
    release.set()

    def _probe(*, model, **kwargs):
        calls.append(model)
        release.wait(10)
        return 131072

    monkeypatch.setattr("agent.model_metadata.get_model_context_length", _probe)
    return router, calls, release


def _client(*, signed_in: bool):
    from starlette.testclient import TestClient
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    client = TestClient(app)
    if signed_in:
        client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


def test_an_anonymous_caller_never_starts_a_probe(probes):
    _router, calls, _release = probes

    info = _client(signed_in=False).get("/api/model/info").json()

    assert info["model"] == "lab-model" and info["auto_context_length"] == 0
    assert calls == []


def test_an_anonymous_caller_reads_the_value_a_verified_probe_found(probes):
    _router, calls, _release = probes

    assert _client(signed_in=True).get("/api/model/info").json()["auto_context_length"] == 131072
    info = _client(signed_in=False).get("/api/model/info").json()

    assert info["auto_context_length"] == 131072
    assert calls == ["lab-model"]


def test_concurrent_verified_callers_share_one_probe(probes):
    router, calls, release = probes
    release.clear()
    results: list[int] = []

    def _ask():
        results.append(router._model_info(None, True)["auto_context_length"])

    askers = [threading.Thread(target=_ask) for _ in range(4)]
    for asker in askers:
        asker.start()
    wait_until(lambda: calls, what="the first probe to start")
    release.set()
    for asker in askers:
        asker.join(10)

    assert results == [131072] * 4
    assert calls == ["lab-model"]
