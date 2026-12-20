"""A token endpoint's error body is capped before it reaches an exception message.

The xAI token refresh, the xAI device-code request and device-token poll, and the Qwen token refresh
pasted the whole ``response.text`` into the ``AuthError`` text, which is shown to the user and
logged; the OpenRouter and MiniMax flows already capped it. A huge or hostile body now shows at
most ``_ERROR_BODY_LIMIT`` characters.
"""

from __future__ import annotations

import pytest

from hermes_cli.auth_constants import AuthError

_MARK = "§"
_HUGE = _MARK * 200_000


class _Response:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def json(self):
        raise ValueError("not json")


class _Client:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        return self._response


@pytest.mark.parametrize("status", [400, 403, 500])
def test_xai_refresh_error_body_is_capped(monkeypatch, status):
    from hermes_cli import auth_xai

    monkeypatch.setattr(auth_xai.httpx, "Client", lambda *a, **kw: _Client(_Response(status, _HUGE)))
    with pytest.raises(AuthError) as excinfo:
        auth_xai.refresh_xai_oauth_pure("at", "rt", token_endpoint="https://auth.x.ai/oauth2/token")

    assert 0 < str(excinfo.value).count(_MARK) <= auth_xai._ERROR_BODY_LIMIT


def test_xai_device_code_error_body_is_capped():
    from hermes_cli import auth_xai

    with pytest.raises(AuthError) as excinfo:
        auth_xai._xai_oauth_request_device_code(_Client(_Response(500, _HUGE)))

    assert 0 < str(excinfo.value).count(_MARK) <= auth_xai._ERROR_BODY_LIMIT


def test_qwen_refresh_error_body_is_capped(monkeypatch):
    from hermes_cli import auth_qwen

    monkeypatch.setattr(auth_qwen.httpx, "post", lambda *a, **kw: _Response(400, _HUGE))
    with pytest.raises(AuthError) as excinfo:
        auth_qwen._refresh_qwen_cli_tokens({"access_token": "at", "refresh_token": "rt"})

    assert excinfo.value.code == "qwen_refresh_failed"
    assert 0 < str(excinfo.value).count(_MARK) <= auth_qwen._ERROR_BODY_LIMIT
