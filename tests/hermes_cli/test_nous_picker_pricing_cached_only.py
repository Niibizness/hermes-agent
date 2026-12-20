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

    assert open_picker() == ["blocked", "allowed"]
    assert not calls
    work.pop()()
    assert set(calls) == {"tier", "portal", "policy"}
    calls.clear()
    assert open_picker() == ["allowed"]
    assert not calls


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
