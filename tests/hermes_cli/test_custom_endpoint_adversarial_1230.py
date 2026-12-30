"""Regression tests for custom-endpoint deletion detachment and legacy secret refs."""

import pytest
import hermes_yaml as yaml


class TestCustomEndpointAdversarialFixes:
    @pytest.fixture(autouse=True)
    def _setup_test_client(self, monkeypatch, _isolate_hermes_home):
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")

        from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

        self.client = TestClient(app)
        self.client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    @pytest.mark.parametrize("shared_key", [None, "shared-secret-1234567890"])
    def test_deleting_inactive_legacy_row_same_host_keeps_active_model_route(self, shared_key):
        """Two legacy rows on one host (keyless or sharing a key) with different models:
        deleting the inactive row must not detach the active bare ``provider: custom`` route."""
        from hermes_cli.config import get_config_path, load_config

        rows = [
            {"name": "Fast", "base_url": "http://127.0.0.1:1234/v1", "model": "model-a"},
            {"name": "Other", "base_url": "http://127.0.0.1:1234/v1", "model": "model-b"},
        ]
        if shared_key:
            for row in rows:
                row["api_key"] = shared_key
        get_config_path().write_text(
            yaml.safe_dump({
                "custom_providers": rows,
                "model": {
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "default": "model-a",
                    **({"api_key": shared_key} if shared_key else {}),
                },
            }),
            encoding="utf-8",
        )

        deleted = self.client.request("DELETE", "/api/providers/custom-endpoints/other")
        assert deleted.status_code == 200, deleted.text

        cfg = load_config()
        model_cfg = cfg.get("model") or {}
        assert model_cfg.get("provider") == "custom"
        assert model_cfg.get("base_url") == "http://127.0.0.1:1234/v1"
        assert model_cfg.get("default") == "model-a"
        if shared_key:
            assert model_cfg.get("api_key") == shared_key
        assert [e["name"] for e in cfg.get("custom_providers") or []] == ["Fast"]

    def test_deleting_active_legacy_row_still_detaches_model_route(self):
        """Deleting the row that actually backs the bare custom route still detaches the mirror."""
        from hermes_cli.config import get_config_path, load_config

        get_config_path().write_text(
            yaml.safe_dump({
                "custom_providers": [
                    {"name": "Fast", "base_url": "http://127.0.0.1:1234/v1", "model": "model-a"},
                    {"name": "Other", "base_url": "http://127.0.0.1:1234/v1", "model": "model-b"},
                ],
                "model": {
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "default": "model-a",
                },
            }),
            encoding="utf-8",
        )

        deleted = self.client.request("DELETE", "/api/providers/custom-endpoints/fast")
        assert deleted.status_code == 200, deleted.text

        cfg = load_config()
        model_cfg = cfg.get("model") or {}
        assert not model_cfg.get("provider")
        assert not model_cfg.get("base_url")
        assert model_cfg.get("default") == "model-a"

    def test_deleting_inactive_providers_entry_same_host_keeps_active_model_route(self):
        """Same guard for a ``providers`` entry whose model differs from the active bare route."""
        from hermes_cli.config import get_config_path, load_config

        get_config_path().write_text(
            yaml.safe_dump({
                "providers": {
                    "fast": {"base_url": "http://127.0.0.1:1234/v1", "model": "model-a"},
                    "other": {"base_url": "http://127.0.0.1:1234/v1", "model": "model-b"},
                },
                "model": {
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "default": "model-a",
                },
            }),
            encoding="utf-8",
        )

        deleted = self.client.request("DELETE", "/api/providers/custom-endpoints/other")
        assert deleted.status_code == 200, deleted.text

        cfg = load_config()
        model_cfg = cfg.get("model") or {}
        assert model_cfg.get("provider") == "custom"
        assert model_cfg.get("base_url") == "http://127.0.0.1:1234/v1"
        assert set((cfg.get("providers") or {})) == {"fast"}

    @pytest.mark.parametrize("key_field", ["key_env", "api_key_env"])
    def test_editing_legacy_row_with_env_ref_and_key_env_keeps_template(self, monkeypatch, key_field):
        """A legacy row carrying both ``api_key: ${VAR}`` and ``key_env``/``api_key_env`` must
        keep the raw reference on edit instead of persisting the expanded secret."""
        from hermes_cli.config import get_config_path, load_config

        secret = "legacy-key-env-secret-1234567890"
        rotated = "legacy-key-env-secret-B-0987654321"
        monkeypatch.setenv("MY_LEGACY_KEY_1230", secret)
        get_config_path().write_text(
            yaml.safe_dump({
                "custom_providers": [{
                    "name": "Foo",
                    "base_url": "https://x.test/v1",
                    "model": "m",
                    "api_key": "${MY_LEGACY_KEY_1230}",
                    key_field: "MY_LEGACY_KEY_1230",
                }],
            }),
            encoding="utf-8",
        )

        saved = self.client.post("/api/providers/custom-endpoints", json={
            "id": "foo",
            "name": "Foo",
            "base_url": "https://x.test/v1",
            "model": "m2",
        })
        assert saved.status_code == 200, saved.text

        raw_text = get_config_path().read_text(encoding="utf-8")
        raw = yaml.safe_load(raw_text)
        assert raw["providers"]["foo"]["api_key"] == "${MY_LEGACY_KEY_1230}"
        assert raw["providers"]["foo"]["key_env"] == "MY_LEGACY_KEY_1230"
        assert secret not in raw_text

        monkeypatch.setenv("MY_LEGACY_KEY_1230", rotated)
        assert load_config()["providers"]["foo"]["api_key"] == rotated

    @pytest.mark.parametrize("key_field", ["key_env", "api_key_env"])
    def test_activating_legacy_row_with_env_ref_and_key_env_keeps_template(self, monkeypatch, key_field):
        """Activation must not persist the expanded secret when the legacy row also names key_env."""
        from hermes_cli.config import get_config_path, load_config

        secret = "legacy-activate-secret-1234567890"
        monkeypatch.setenv("MY_LEGACY_KEY_ACT_1230", secret)
        get_config_path().write_text(
            yaml.safe_dump({
                "custom_providers": [{
                    "name": "Foo",
                    "base_url": "https://x.test/v1",
                    "model": "m",
                    "api_key": "${MY_LEGACY_KEY_ACT_1230}",
                    key_field: "MY_LEGACY_KEY_ACT_1230",
                }],
            }),
            encoding="utf-8",
        )

        activated = self.client.post("/api/providers/custom-endpoints/foo/activate", json={})
        assert activated.status_code == 200, activated.text

        raw_text = get_config_path().read_text(encoding="utf-8")
        raw = yaml.safe_load(raw_text)
        assert raw["providers"]["foo"]["api_key"] == "${MY_LEGACY_KEY_ACT_1230}"
        assert raw["providers"]["foo"]["key_env"] == "MY_LEGACY_KEY_ACT_1230"
        assert raw["model"]["key_env"] == "MY_LEGACY_KEY_ACT_1230"
        assert secret not in raw_text
        assert load_config()["providers"]["foo"]["api_key"] == secret
