"""The Nous picker row never starts a pricing fetch: the picker only uses the ids the Portal
unions append, and a cold pricing cache must not hold the picker open (salvage of #102099)."""

import hermes_cli.models_pricing as mp
from hermes_cli import model_switch_providers as msp


def test_nonblocking_nous_warms_tier_recommendations_and_policy_off_request(monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import models, nous_account

    work, calls = [], []
    monkeypatch.setattr(models, "_free_tier_cache", {})
    monkeypatch.setattr(models, "_nous_recommended_cache", {})
    monkeypatch.setattr(models, "_read_nous_recommended_disk", lambda base: None)
    monkeypatch.setattr(models, "_write_nous_recommended_disk", lambda *args: None)
    monkeypatch.setattr(models, "_spawn_swr_refresh", lambda key, fn: work.append(fn))
    monkeypatch.setattr(nous_account, "get_nous_portal_account_info",
                        lambda **kw: calls.append("tier") or SimpleNamespace(is_free_tier=True))
    monkeypatch.setattr(models, "_get_json", lambda *a, **kw: calls.append("portal") or {
        "freeRecommendedModels": [{"modelName": "allowed"}]})
    monkeypatch.setattr(nous_account, "nous_policy_present", lambda: True)
    monkeypatch.setattr(mp, "_resolve_nous_pricing_credentials",
                        lambda: calls.append("policy") or ("key", "https://example.test"))
    monkeypatch.setattr("hermes_cli.auth.get_provider_auth_state", lambda slug: {"agent_key": "key"})
    monkeypatch.setattr(mp, "_get_json", lambda *a: {"data": [{"id": "allowed", "pricing": {}}]})
    monkeypatch.setattr(mp, "_pricing_provider_cache_keys", {})
    monkeypatch.setattr(mp, "_pricing_cache", {})

    def open_picker():
        return msp._nous_picker_model_ids({"nous": ["blocked", "allowed"]}, False, non_blocking=True)

    assert open_picker() == []
    assert not calls
    work.pop()()
    assert set(calls) == {"tier", "portal", "policy"}
    calls.clear()
    assert open_picker() == ["allowed"]
    assert not calls

    # A cached paid entitlement must not expose another account's catalog.
    monkeypatch.setattr(models, "get_cached_nous_free_tier", lambda: False)
    monkeypatch.setattr("hermes_cli.auth.get_provider_auth_state", lambda slug: {"agent_key": "other"})
    assert open_picker() == []


def test_nonblocking_listing_filters_configured_and_current_nous_models(monkeypatch):
    from hermes_cli import auth, models, nous_account

    monkeypatch.setattr("agent.models_dev.fetch_models_dev", dict)
    monkeypatch.setattr(auth, "_load_auth_store", lambda: {"providers": {"nous": {"agent_key": "key"}}})
    monkeypatch.setattr(models, "_spawn_swr_refresh", lambda *args: None)
    monkeypatch.setattr(models, "get_cached_nous_free_tier", lambda: False)
    monkeypatch.setattr(nous_account, "nous_policy_present", lambda: True)
    monkeypatch.setattr(mp, "_pricing_provider_cache_keys", {})
    monkeypatch.setattr(msp, "_build_curated_lists", lambda *a, **kw: {"nous": ["blocked", "allowed"]})
    incomplete = set()

    def listing():
        rows = msp.list_authenticated_providers(
            current_provider="nous", current_model="blocked", non_blocking_catalogs=True,
            user_providers={"nous": {"models": ["configured"]}}, incomplete_catalogs=incomplete)
        return next(row["models"] for row in rows if row["slug"] == "nous")

    assert listing() == []
    assert "nous" in incomplete
    monkeypatch.setattr(mp, "nous_policy_allowed_ids", lambda **kw: {"allowed"})
    assert listing() == ["allowed"]


def test_nonblocking_curated_lists_warm_cold_manifest_and_override(monkeypatch):
    from hermes_cli import model_catalog as catalog, models

    scheduled, overrides, fetched = [], [], []
    url, override = "https://manifest.test", "https://override.test"
    monkeypatch.setattr(catalog, "_load_catalog_config", lambda: {
        "enabled": True, "url": url, "ttl_hours": 1, "providers": {"nous": {"url": override}}})
    monkeypatch.setattr(catalog, "_read_disk_cache", lambda: None)
    monkeypatch.setattr(catalog, "_spawn_catalog_swr_refresh", scheduled.append)
    monkeypatch.setattr(catalog, "_override_cache", {})
    monkeypatch.setattr(models, "_spawn_swr_refresh", lambda key, fn: overrides.append(fn))
    body = {"providers": {"nous": {"models": [{"id": "custom"}]}}}
    monkeypatch.setattr(catalog, "_fetch_manifest", lambda url, timeout: (
        fetched.append(url) or catalog.Changed(body, "", url)))

    first = msp._build_curated_lists("", "", "", non_blocking=True)
    assert first["nous"] == models._PROVIDER_MODELS["nous"]
    assert scheduled == [url] and not fetched
    overrides.pop()()
    assert fetched == [override]
    assert msp._build_curated_lists("", "", "", non_blocking=True)["nous"] == ["custom"]
    assert fetched == [override]


def test_nous_picker_model_ids_reads_pricing_cache_only(monkeypatch):
    seen: list[bool] = []

    def fake_pricing(provider, *, force_refresh=False, cached_only=False):
        seen.append(cached_only)
        return {}

    monkeypatch.setattr(mp, "get_pricing_for_provider", fake_pricing)
    # Keep the sibling Portal calls off the network; only the pricing call shape is under test.
    monkeypatch.setattr("hermes_cli.models.check_nous_free_tier", lambda **kw: False)
    monkeypatch.setattr("hermes_cli.models.fetch_nous_recommended_models", lambda *a, **kw: None)
    monkeypatch.setattr(mp, "nous_policy_allowed_ids", lambda **kw: None)

    assert msp._nous_picker_model_ids({"nous": ["nous/a"]}, False) == ["nous/a"]
    assert seen == [True]
