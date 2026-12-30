"""Regression tests for Desktop custom-endpoint/config context fixes."""

import pytest


@pytest.fixture
def client(_isolate_hermes_home):
    from starlette.testclient import TestClient

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


def test_origin_move_supports_explicit_key_clear(client):
    """Desktop's explicit Clear key action sends ``""`` and moves the endpoint keyless."""
    from hermes_cli.config import get_env_value, load_config, save_config, save_env_value

    cfg = load_config()
    cfg["providers"] = {
        "myep": {
            "name": "myep", "base_url": "https://llm.old.example/v1", "model": "m",
            "key_env": "HERMES_CUSTOM_MYEP_API_KEY", "models": {"m": {}},
        }
    }
    save_config(cfg)
    save_env_value("HERMES_CUSTOM_MYEP_API_KEY", "sk-old-origin")

    body = {"id": "myep", "name": "myep", "base_url": "https://llm.new.example/v1",
            "model": "m", "make_default": False}
    # Blank/omitted is still "unchanged" and refuses a credentialed origin move.
    assert client.post("/api/providers/custom-endpoints", json=body).status_code == 400
    assert client.post("/api/providers/custom-endpoints", json={**body, "api_key": ""}).status_code == 200

    entry = load_config()["providers"]["myep"]
    assert entry["base_url"] == "https://llm.new.example/v1"
    assert "key_env" not in entry and "api_key" not in entry
    assert not get_env_value("HERMES_CUSTOM_MYEP_API_KEY")
    row = next(e for e in client.get("/api/providers/custom-endpoints").json()["endpoints"]
               if e["id"] == "myep")
    assert row["has_api_key"] is False


def test_origin_move_with_replacement_key_still_updates_the_credential(client):
    from hermes_cli.config import get_env_value, load_config, save_config, save_env_value

    cfg = load_config()
    cfg["providers"] = {
        "myep": {
            "name": "myep", "base_url": "https://llm.old.example/v1", "model": "m",
            "key_env": "HERMES_CUSTOM_MYEP_API_KEY", "models": {"m": {}},
        }
    }
    save_config(cfg)
    save_env_value("HERMES_CUSTOM_MYEP_API_KEY", "sk-old-origin")

    response = client.post("/api/providers/custom-endpoints", json={
        "id": "myep", "name": "myep", "base_url": "https://llm.new.example/v1",
        "model": "m", "api_key": "sk-new-origin", "make_default": False,
    })
    assert response.status_code == 200, response.text
    entry = load_config()["providers"]["myep"]
    assert entry["base_url"] == "https://llm.new.example/v1"
    assert get_env_value(entry["key_env"]) == "sk-new-origin"


def test_list_form_models_round_trip_through_get_and_rename(client):
    """List-form model rows keep their IDs and structured metadata."""
    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    cfg["providers"] = {
        "listep": {
            "name": "List Endpoint", "base_url": "https://llm.list.example/v1", "model": "alpha",
            "models": [
                {"id": "alpha", "context_length": 32768, "canonical_model": "alpha"},
                {"id": "beta", "context_length": 65536},
            ],
        }
    }
    save_config(cfg)

    listed = client.get("/api/providers/custom-endpoints").json()["endpoints"]
    row = next(e for e in listed if e["id"] == "listep")
    assert row["models"] == ["alpha", "beta"]

    response = client.post("/api/providers/custom-endpoints", json={
        "id": "listep", "name": "Renamed Endpoint", "base_url": "https://llm.list.example/v1",
        "model": "alpha", "models": row["models"], "make_default": False,
    })
    assert response.status_code == 200, response.text

    entry = load_config()["providers"]["listep"]
    assert entry["name"] == "Renamed Endpoint"
    assert entry["models"] == {
        "alpha": {"context_length": 32768, "canonical_model": "alpha"},
        "beta": {"context_length": 65536},
    }
    saved_row = next(e for e in client.get("/api/providers/custom-endpoints").json()["endpoints"]
                     if e["id"] == "listep")
    assert saved_row["models"] == ["alpha", "beta"]


def test_put_config_zero_model_context_length_clears_the_stored_override(client):
    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    cfg["model"] = {"provider": "openrouter", "default": "anthropic/claude-sonnet-4.6",
                    "context_length": 131072}
    save_config(cfg)

    response = client.put("/api/config", json={"config": {"model_context_length": 0}})
    assert response.status_code == 200, response.text

    data = client.get("/api/config").json()
    assert data["model_context_length"] == 0
    assert "context_length" not in load_config()["model"]


def test_put_config_positive_context_replaces_and_omitted_keeps_override(client):
    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    cfg["model"] = {"provider": "openrouter", "default": "anthropic/claude-sonnet-4.6",
                    "context_length": 131072}
    save_config(cfg)

    response = client.put("/api/config", json={"config": {"model_context_length": 65536}})
    assert response.status_code == 200, response.text
    assert client.get("/api/config").json()["model_context_length"] == 65536
    assert load_config()["model"]["context_length"] == 65536

    # A save that omits model_context_length is "unchanged": the override survives.
    response = client.put("/api/config", json={"config": {"display": {"language": "en"}}})
    assert response.status_code == 200, response.text
    assert client.get("/api/config").json()["model_context_length"] == 65536
    assert load_config()["model"]["context_length"] == 65536


@pytest.mark.parametrize("address_field", ["base_url", "url", "api"])
def test_url_only_provider_entry_can_be_listed_and_activated(client, address_field):
    from hermes_cli.config import load_config, save_config

    url = "https://llm.urlonly.example/v1"
    cfg = load_config()
    cfg["providers"] = {
        "urlonly": {"name": "URL Only", address_field: url, "model": "m1"},
    }
    save_config(cfg)

    listed = client.get("/api/providers/custom-endpoints").json()["endpoints"]
    row = next(e for e in listed if e["id"] == "urlonly")
    assert row["base_url"] == url

    response = client.post("/api/providers/custom-endpoints/urlonly/activate", json={})
    assert response.status_code == 200, response.text
    assert response.json()["provider"] == "urlonly"
    model_cfg = load_config()["model"]
    assert model_cfg["provider"] == "urlonly"
    assert model_cfg["base_url"] == url
    assert model_cfg["default"] == "m1"
