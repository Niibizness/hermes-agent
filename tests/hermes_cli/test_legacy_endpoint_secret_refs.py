"""Legacy custom-endpoint credential-reference preservation tests."""

import pytest
import hermes_yaml as yaml


class TestLegacyEndpointSecretRefs:
    @pytest.fixture(autouse=True)
    def _setup_test_client(self, monkeypatch, _isolate_hermes_home):
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")

        from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

        self.client = TestClient(app)
        self.client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    def test_activating_a_legacy_entry_preserves_its_env_ref_and_rotation(self, monkeypatch):
        """Promoting a legacy row with ``api_key: ${VAR}`` must keep the template in both
        the new ``providers`` entry and the ``model`` mirror, not persist the expanded secret
        (which would stop following the variable on rotation)."""
        from hermes_cli.config import get_config_path, load_config

        secret = "legacy-promo-secret-A-1234567890"
        rotated_secret = "legacy-promo-secret-B-0987654321"
        monkeypatch.setenv("LEGACY_PROMO_KEY_1230", secret)
        get_config_path().write_text(
            yaml.safe_dump({
                "custom_providers": [{
                    "name": "Old Ref",
                    "base_url": "http://127.0.0.1:9/v1",
                    "model": "qwen",
                    "api_key": "${LEGACY_PROMO_KEY_1230}",
                }],
            }),
            encoding="utf-8",
        )

        activated = self.client.post("/api/providers/custom-endpoints/old-ref/activate", json={})
        assert activated.status_code == 200, activated.text

        raw_text = get_config_path().read_text(encoding="utf-8")
        raw = yaml.safe_load(raw_text)
        assert raw["providers"]["old-ref"]["api_key"] == "${LEGACY_PROMO_KEY_1230}"
        assert raw["model"]["api_key"] == "${LEGACY_PROMO_KEY_1230}"
        assert secret not in raw_text

        cfg = load_config()
        assert cfg["providers"]["old-ref"]["api_key"] == secret
        assert cfg["model"]["api_key"] == secret

        monkeypatch.setenv("LEGACY_PROMO_KEY_1230", rotated_secret)
        rotated = load_config()
        assert rotated["providers"]["old-ref"]["api_key"] == rotated_secret
        assert rotated["model"]["api_key"] == rotated_secret

    def test_editing_a_legacy_entry_preserves_its_env_ref_and_rotation(self, monkeypatch):
        """An ordinary Save on a legacy row with ``api_key: ${VAR}`` keeps the raw reference
        instead of migrating the expanded value into a new per-endpoint variable."""
        from hermes_cli.config import get_config_path, get_env_value, load_config
        from hermes_cli.config_secret_refs import provider_name_key_env

        secret = "legacy-edit-secret-A-1234567890"
        rotated_secret = "legacy-edit-secret-B-0987654321"
        monkeypatch.setenv("LEGACY_EDIT_KEY_1230", secret)
        get_config_path().write_text(
            yaml.safe_dump({
                "custom_providers": [{
                    "name": "Old Edit",
                    "base_url": "http://127.0.0.1:8/v1",
                    "model": "qwen",
                    "api_key": "${LEGACY_EDIT_KEY_1230}",
                }],
            }),
            encoding="utf-8",
        )

        saved = self.client.post("/api/providers/custom-endpoints", json={
            "id": "old-edit",
            "name": "Old Edit",
            "base_url": "http://127.0.0.1:8/v1",
            "model": "qwen2",
        })
        assert saved.status_code == 200, saved.text

        raw_text = get_config_path().read_text(encoding="utf-8")
        raw = yaml.safe_load(raw_text)
        assert raw.get("custom_providers") == []
        assert raw["providers"]["old-edit"]["api_key"] == "${LEGACY_EDIT_KEY_1230}"
        assert secret not in raw_text
        assert not get_env_value(provider_name_key_env("old-edit"))

        cfg = load_config()
        assert cfg["providers"]["old-edit"]["api_key"] == secret
        monkeypatch.setenv("LEGACY_EDIT_KEY_1230", rotated_secret)
        assert load_config()["providers"]["old-edit"]["api_key"] == rotated_secret

    def test_deleting_a_registered_legacy_endpoint_clears_its_model_assignment(self):
        """Desktop registers a bare ``provider: custom`` endpoint as a legacy
        ``custom_providers`` row; deleting that row must also detach the model mirror and
        remove its credential, not leave a ``direct-config`` endpoint behind."""
        from hermes_cli.config import get_env_value, load_config
        from hermes_cli.config_secret_refs import endpoint_api_key_env

        registered = self.client.post("/api/model/set", json={
            "scope": "main",
            "provider": "custom",
            "model": "gpt-oss-120b",
            "base_url": "https://text.example.com/v1",
            "api_key": "registered-secret-1234567890",
        })
        assert registered.status_code == 200, registered.text

        listed = self.client.get("/api/providers/custom-endpoints").json()["endpoints"]
        legacy = [e for e in listed if e["source"] == "custom_providers"]
        assert len(legacy) == 1
        endpoint_id = legacy[0]["id"]
        assert endpoint_id == "text-example-com"
        assert legacy[0]["is_current"] is True

        env_var = endpoint_api_key_env("https://text.example.com/v1")
        assert get_env_value(env_var) == "registered-secret-1234567890"

        deleted = self.client.request("DELETE", f"/api/providers/custom-endpoints/{endpoint_id}")
        assert deleted.status_code == 200, deleted.text

        cfg = load_config()
        assert cfg.get("custom_providers") == []
        model_cfg = cfg.get("model") or {}
        assert not model_cfg.get("provider")
        assert not model_cfg.get("base_url")
        assert not model_cfg.get("api_key")
        assert not model_cfg.get("key_env")
        assert [e["id"] for e in deleted.json()["endpoints"]] == []
        assert [e["id"] for e in self.client.get("/api/providers/custom-endpoints").json()["endpoints"]] == []
        assert not get_env_value(env_var), "deleted endpoint's key still in .env"

