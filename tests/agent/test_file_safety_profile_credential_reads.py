"""The read guard denies every profile credential store, not only the few it used to name.

``get_read_block_error`` kept its own list of credential files and directories, which drifted from
``PROFILE_CREDENTIAL_PATHS`` (the inventory the profile export scrub uses): a quick state snapshot's
copy of ``auth.json`` under ``state-snapshots/<id>/``, ``slack_tokens.json``, ``honcho.json``,
``mem0.json``, ``proxy/`` (the iron-proxy CA key), ``chrome-debug/`` and the saved-gateway token
stores were all readable by ``read_file`` / ``search_files``. The read guard now denies every store
in that inventory (a file, or a tree and everything under it), except ``home/``, the terminal's
working HOME in containers and profile home mode.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture()
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _create(home: Path, rel: str) -> Path:
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"token": "dummy"}', encoding="utf-8")
    return path


def test_a_quick_snapshot_copy_of_auth_json_is_read_denied(hermes_home):
    from agent.file_safety import get_read_block_error
    from hermes_cli.backup import create_quick_snapshot

    _create(hermes_home, "auth.json")
    snapshot_id = create_quick_snapshot(hermes_home=hermes_home)
    assert snapshot_id
    copy = hermes_home / "state-snapshots" / snapshot_id / "auth.json"
    assert copy.is_file()

    assert get_read_block_error(str(copy)) is not None
    assert get_read_block_error(str(copy.parent)) is not None


@pytest.mark.parametrize("rel", [
    "slack_tokens.json",
    "honcho.json",
    "mem0.json",
    "npmrc",
    "gateway-connections.json",
    "gateway-connection-tokens.json",
    "proxy/ca.key",
    "chrome-debug/Default/Cookies",
    "backups/hermes-backup.zip",
    "weixin/accounts/bot.json",
    "workspace/meetings/node_token.json",
])
def test_profile_credential_stores_are_read_denied(hermes_home, rel):
    from agent.file_safety import get_read_block_error

    target = _create(hermes_home, rel)
    error = get_read_block_error(str(target))
    assert error is not None and "credential" in error


def test_every_profile_credential_store_but_the_working_home_is_read_denied(hermes_home):
    """One inventory: a store added to PROFILE_CREDENTIAL_PATHS is read-denied with no second list to edit."""
    from agent.file_safety import PROFILE_CREDENTIAL_PATHS, get_read_block_error

    allowed = {"home"}
    readable = [rel for rel in sorted(PROFILE_CREDENTIAL_PATHS - allowed)
                if get_read_block_error(str(hermes_home / rel)) is None]
    assert readable == []


@pytest.mark.parametrize("rel", [
    "home/project/README.md",       # the terminal's working HOME: the agent's own clones and edits
    "workspace/notes.md",
    "memories/MEMORY.md",
    "proxy.md",                      # shares a prefix with proxy/, is not under it
])
def test_ordinary_hermes_home_files_stay_readable(hermes_home, rel):
    from agent.file_safety import get_read_block_error

    target = _create(hermes_home, rel)
    assert get_read_block_error(str(target)) is None
