"""Public dashboard routes honour ``?profile=`` only for a caller the auth gate would accept.

``/api/model/info``, ``/api/config/schema``, ``/api/dashboard/themes`` and ``/api/dashboard/plugins``
are in ``PUBLIC_API_PATHS``. Applying an anonymous caller's ``?profile=`` let anyone who reaches the
port learn which profile names exist (404 vs 200), read another profile's model settings, and switch
the process to multi-profile hosting (``activate_multi_profile_hosting``), a one-way change.
``/api/status`` already ignores it for a signed-out caller.
"""
from __future__ import annotations

import pytest

PUBLIC_PROFILE_ROUTES = ("/api/model/info", "/api/config/schema", "/api/dashboard/themes",
                         "/api/dashboard/plugins")


@pytest.fixture
def profiles_home(monkeypatch, _isolate_hermes_home):
    """Default home on ``model-default`` plus a ``worker`` profile on ``model-worker``."""
    from hermes_cli import profiles
    from hermes_constants import get_hermes_home

    default_home = get_hermes_home()
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"
    worker_home.mkdir(parents=True)
    (default_home / "config.yaml").write_text("model:\n  default: model-default\n  provider: custom\n",
                                              encoding="utf-8")
    (worker_home / "config.yaml").write_text("model:\n  default: model-worker\n  provider: custom\n",
                                             encoding="utf-8")
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda **kwargs: 0)
    activations: list[bool] = []
    monkeypatch.setattr("tui_gateway.launch_profile_policy.activate_multi_profile_hosting",
                        lambda: activations.append(True))
    return activations


def _client(*, signed_in: bool):
    from starlette.testclient import TestClient
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    client = TestClient(app)
    if signed_in:
        client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


@pytest.mark.parametrize("path", PUBLIC_PROFILE_ROUTES)
def test_an_anonymous_unknown_profile_does_not_reveal_which_profiles_exist(profiles_home, path):
    anonymous = _client(signed_in=False)

    assert anonymous.get(path, params={"profile": "ghost"}).status_code == 200
    assert _client(signed_in=True).get(path, params={"profile": "ghost"}).status_code == 404


@pytest.mark.parametrize("path", PUBLIC_PROFILE_ROUTES)
def test_an_anonymous_profile_name_never_switches_on_multi_profile_hosting(profiles_home, path):
    assert _client(signed_in=False).get(path, params={"profile": "worker"}).status_code == 200
    assert profiles_home == []


def test_model_info_reads_another_profile_only_for_a_verified_caller(profiles_home):
    params = {"profile": "worker"}

    assert _client(signed_in=False).get("/api/model/info", params=params).json()["model"] == "model-default"
    assert _client(signed_in=True).get("/api/model/info", params=params).json()["model"] == "model-worker"
