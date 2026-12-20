"""Inbound cron-fire token verification for Chronos.

NAS POSTs ``/api/cron/fire`` with a short-lived NAS-minted JWT, verified via PyJWT (never
hand-rolled) before any job runs. ``get_fire_verifier`` is the pluggable seam so an alternative
auth mode (direct per-job cron-key) can swap in without a handler change.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("cron.chronos.verify")

# Purpose claim scoping a token to the fire endpoint (a general agent JWT must not replay here).
_FIRE_PURPOSE = "cron_fire"

# Process-wide PyJWKClient cache keyed by JWKS URL: PyJWKClient caches keys on the INSTANCE, so a
# fresh client per fire re-fetched JWKS every time (portal rate-limits 403->401; relay 504s).
_JWK_CLIENTS: dict[str, Any] = {}
_JWK_CLIENTS_LOCK = threading.Lock()


def _get_jwk_client(jwks_url: str) -> Any:
    """Return the process-cached PyJWKClient for ``jwks_url`` (double-checked lock)."""
    client = _JWK_CLIENTS.get(jwks_url)
    if client is not None:
        return client
    with _JWK_CLIENTS_LOCK:
        client = _JWK_CLIENTS.get(jwks_url)
        if client is None:
            from jwt import PyJWKClient
            # Explicit Accept + User-Agent: the portal WAF 403s the default urllib fingerprint.
            client = PyJWKClient(
                jwks_url, headers={"Accept": "application/json", "User-Agent": "HermesAgent/1.0"})
            _JWK_CLIENTS[jwks_url] = client
        return client


def verify_nas_fire_token(*, token: str, expected_audience: str, jwks_or_key: Optional[str] = None,
                          issuer: Optional[str] = None, leeway_seconds: int = 30) -> Optional[dict[str, Any]]:
    """Verify a NAS-minted cron-fire JWT; return decoded claims or None (never raises, so the
    handler answers 401 without leaking which check failed). Checks asymmetric signature (JWKS
    URL or inline PEM; symmetric rejected), ``aud``, ``exp``/``nbf`` with leeway, ``iss`` when
    configured, and ``purpose == "cron_fire"``."""
    if not token or not expected_audience:
        return None
    if not jwks_or_key:  # never fall back to unsigned decode on a security boundary
        logger.warning("cron fire: no JWKS/key configured; refusing token")
        return None
    try:
        import jwt
        if jwks_or_key.startswith(("http://", "https://")):
            signing_key = _get_jwk_client(jwks_or_key).get_signing_key_from_jwt(token).key
        else:
            signing_key = jwks_or_key  # inline PEM public key (test / pinned-key deployments)
        decode_kwargs: dict[str, Any] = dict(
            algorithms=["RS256", "RS384", "RS512", "ES256", "ES384"], audience=expected_audience,
            leeway=leeway_seconds, options={"require": ["exp", "aud"]})
        if issuer:
            decode_kwargs["issuer"] = issuer
        claims = jwt.decode(token, signing_key, **decode_kwargs)
    except Exception as e:
        logger.warning("cron fire: token verification failed: %s", e)
        return None
    if claims.get("purpose") != _FIRE_PURPOSE:
        logger.warning("cron fire: token missing/!=%s purpose claim", _FIRE_PURPOSE)
        return None
    return claims


# Request-body fields a fire token may pin. NAS's contract (chronos-managed-cron-contract.md) does not
# mint them yet, so an absent claim admits any body; a present one must match, so once NAS binds its
# tokens a captured one cannot fire another job or another slot.
_BOUND_FIRE_FIELDS = ("job_id", "fire_at")


def fire_claims_match_request(claims: dict[str, Any], body: dict[str, Any]) -> bool:
    """False when a verified fire token pins a ``job_id``/``fire_at`` the request body does not carry.
    Every fire handler calls this after verifying, before touching the job."""
    return all(_bound_value(field, claims[field]) == _bound_value(field, body.get(field))
               for field in _BOUND_FIRE_FIELDS if field in claims)


def _bound_value(field: str, value: Any) -> Any:
    """``fire_at`` compared as an instant, so epoch seconds, ``Z`` and ``+00:00`` forms of one slot match
    (a naive ISO time is read as UTC); anything unparseable is compared as given."""
    if field != "fire_at" or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return value
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        instant = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return value
    return (instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)).timestamp()


def fire_verification_settings() -> dict[str, Any]:
    """Verifier kwargs (``expected_audience``, ``jwks_or_key``, ``issuer``) read from the ROOT
    config's Chronos keys (``settings.py``), whatever profile scope or launch profile is current.

    The fire token's audience and signing keys identify the instance, not a profile: NAS writes
    ``cron.chronos.*`` into the root config only. A multiplexed gateway serves
    ``/p/<profile>/api/cron/fire`` inside that profile's scope, and a gateway or dashboard launched
    as a profile has that profile as its own home; a plain ``load_config()`` returns the profile's
    config in both, which has no JWKS (every fire got a 401) or another agent's copied keys.
    There is deliberately no fallback to the profile's own values: a profile config must not be able
    to widen which issuer or audience this instance accepts. Both fire handlers (gateway and
    dashboard) call this, so they cannot disagree about where the settings live.
    """
    from .settings import chronos_settings

    settings = chronos_settings()
    return {
        "expected_audience": settings.get("expected_audience") or "",
        "jwks_or_key": settings.get("nas_jwks_url") or None,
        "issuer": settings.get("portal_url") or None,
    }


def get_fire_verifier() -> Callable[..., Optional[dict[str, Any]]]:
    """Return the active inbound-fire verifier (default: the NAS-JWT verifier)."""
    return verify_nas_fire_token
