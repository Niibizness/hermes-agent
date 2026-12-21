"""Website blocklist enforcement: a policy that cannot be loaded blocks, and hosts match in IDNA form."""

from __future__ import annotations

from pathlib import Path

import pytest

import hermes_yaml as yaml
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools import website_policy


@pytest.fixture()
def home(tmp_path):
    website_policy._cached_policy = None
    token = set_hermes_home_override(tmp_path)
    try:
        yield tmp_path
    finally:
        reset_hermes_home_override(token)
        website_policy._cached_policy = None


def _write(home: Path, blocklist: dict) -> None:
    (home / "config.yaml").write_text(
        yaml.safe_dump({"security": {"website_blocklist": blocklist}}), encoding="utf-8")


@pytest.mark.parametrize("bad", [
    {"enabled": "yes", "domains": ["evil.example"]},  # wrong type
    {"enabled": True, "domains": "evil.example"},     # domains not a list
])
def test_unloadable_blocklist_blocks_instead_of_allowing_everything(home, bad):
    _write(home, bad)
    blocked = website_policy.check_website_access("https://evil.example/x")
    assert blocked is not None and "could not be loaded" in blocked["message"]
    assert website_policy.check_website_access("https://unrelated.example/") is not None


def test_valid_blocklist_still_allows_unlisted_hosts(home):
    _write(home, {"enabled": True, "domains": ["evil.example"]})
    assert website_policy.check_website_access("https://evil.example/") is not None
    assert website_policy.check_website_access("https://fine.example/") is None


@pytest.mark.parametrize("rule,url", [
    ("bücher.de", "https://xn--bcher-kva.de/"),
    ("xn--bcher-kva.de", "https://BÜCHER.de/"),
    ("evil.example", "https://ｅｖｉｌ．ｅｘａｍｐｌｅ/"),
    ("*.bücher.de", "https://shop.xn--bcher-kva.de/"),
])
def test_unicode_and_fullwidth_spellings_match_the_rule(home, rule, url):
    _write(home, {"enabled": True, "domains": [rule]})
    assert website_policy.check_website_access(url) is not None, (rule, url)
