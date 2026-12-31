"""The ``_primary_runtime`` snapshot: the route a fallback turn restores on the next turn.

Agent construction and deliberate model switches both record the custom entry that owns
the route's credential, resolved against the config the route runs on. Restoring scopes the
credential pool by that record, never by a live ``config.yaml`` lookup, so an entry edited or
removed mid-session can't hand the session another account's key.
"""

from __future__ import annotations

from typing import Any

from agent.custom_entry_pool import SNAPSHOT_OWNER_KEY, runtime_entry_owner
from hermes_cli.route_identity import normalize_route_base_url


def explicit_credential_route(agent) -> bool:
    """Whether the route's credential is the caller's own key and no pool serves it: resolution sent
    that key and attached no pool, so a restore after a fallback must make the same choice rather than
    reselect a stored pool entry over it (#180741)."""
    return (str(getattr(agent, "credential_source", "") or "").strip().lower() == "explicit"
            and getattr(agent, "_credential_pool", None) is None)


def _snapshot_primary_runtime(agent):
    agent._primary_runtime = _build_primary_runtime_snapshot(agent, agent.api_mode)


def save_primary_env_credentials(agent: Any, prior_base_url: str) -> None:
    """Keep an accepted Settings edit across rebuilds without rebinding a different route."""
    rt = getattr(agent, "_primary_runtime", None)
    if not rt or any(rt.get(key) != getattr(agent, key, None)
                     for key in ("provider", "requested_provider", "model", "api_mode")):
        return
    old_url = normalize_route_base_url(rt["base_url"])
    if old_url != normalize_route_base_url(prior_base_url):
        return
    updated = dict(rt, base_url=agent.base_url, api_key=agent.api_key, client_kwargs=dict(agent._client_kwargs))
    if old_url != normalize_route_base_url(agent.base_url):
        updated[SNAPSHOT_OWNER_KEY] = runtime_entry_owner(agent.provider, agent.requested_provider, agent.base_url)
    if (rt.get("compressor_provider") == agent.provider and rt.get("compressor_api_key") == rt["api_key"]
            and normalize_route_base_url(rt.get("compressor_base_url")) == old_url):
        updated.update(compressor_base_url=agent.base_url, compressor_api_key=agent.api_key)
    agent._primary_runtime = updated


def live_pool_entry(agent, rt: dict[str, Any]) -> Any:
    """The pool entry the primary holds now when a rotation replaced ``rt``'s key since the snapshot
    was taken; None when nothing rotated or the bound pool is not the primary's. A custom route's
    pool is matched against the owner the snapshot saved, never the live config, so an entry edited
    or removed after the rotation doesn't resend the rotated-out key."""
    if rt.get("explicit_credential"):
        return None  # the route's own key: no pool entry of it to carry across a rebuild
    pool, entry_id = getattr(agent, "_credential_pool", None), getattr(agent, "_credential_pool_entry_id", None)
    if pool is None or not entry_id or getattr(agent, "api_key", None) == rt.get("api_key"):
        return None
    from agent.credential_pool import _pool_keys_for_custom_entry, credential_pool_matches_provider
    if owner := rt.get(SNAPSHOT_OWNER_KEY):
        if str(getattr(pool, "provider", "") or "").strip().lower() not in _pool_keys_for_custom_entry(owner["name"], owner):
            return None
    elif not credential_pool_matches_provider(pool, rt.get("provider"), base_url=rt.get("base_url")):
        return None
    return next((e for e in pool.entries() if getattr(e, "id", None) == entry_id), None)


def _build_primary_runtime_snapshot(agent, api_mode) -> dict[str, Any]:
    """The preferred runtime to reinstall after a fallback turn."""
    cc = getattr(agent, "context_compressor", None) or None
    reasoning = getattr(agent, "reasoning_config", None)
    rt = {
        "model": agent.model,
        "provider": agent.provider,
        "requested_provider": agent.requested_provider,
        SNAPSHOT_OWNER_KEY: runtime_entry_owner(agent.provider, agent.requested_provider, agent.base_url),
        "base_url": agent.base_url,
        "api_mode": agent.api_mode,
        "api_key": getattr(agent, "api_key", ""),
        # An explicit key or per-request token can deliberately bypass the provider's pool.
        "credential_pool_bound": getattr(agent, "_credential_pool", None) is not None,
        "client_kwargs": dict(agent._client_kwargs),
        "use_prompt_caching": agent._use_prompt_caching,
        "use_native_cache_layout": agent._use_native_cache_layout,
        # Provenance rides with the route: a provider switch resets it (that key is resolved from
        # config), a same-provider re-pick keeps the session's own.
        "explicit_credential": explicit_credential_route(agent),
        "reasoning_config": dict(reasoning) if reasoning is not None else None,
        "reasoning_echo_flag": getattr(agent, "_reasoning_echo_flag", False),
        # Overrides must travel with the switched-to identity or a later recovery/restore resurrects
        # PRE-switch overrides from the stale init snapshot.
        # See #75091.
        "request_overrides": dict(getattr(agent, "request_overrides", {}) or {}),
        "runtime_capabilities": dict(getattr(agent, "runtime_capabilities", {}) or {}),
        "compressor_model": getattr(cc, "model", agent.model),
        "compressor_base_url": getattr(cc, "base_url", agent.base_url),
        "compressor_api_key": getattr(cc, "api_key", ""),
        "compressor_provider": getattr(cc, "provider", agent.provider),
        "compressor_context_length": cc.context_length if cc else 0,
        "config_context_length": getattr(agent, "_config_context_length", None),
        "compressor_api_mode": getattr(cc, "api_mode", agent.api_mode),
        "compressor_threshold_tokens": cc.threshold_tokens if cc else 0,
    }
    if api_mode == "anthropic_messages":
        rt.update({
            "anthropic_api_key": agent._anthropic_api_key,
            "anthropic_base_url": agent._anthropic_base_url,
            "is_anthropic_oauth": agent._is_anthropic_oauth,
        })
    return rt
