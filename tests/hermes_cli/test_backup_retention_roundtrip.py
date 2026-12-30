"""Tests for hermes backup retention (--keep) and the session-store import round trip."""

from argparse import Namespace
from pathlib import Path

import pytest

import hermes_cli.gateway_setup_service as service_setup
from tests.hermes_cli.test_backup import _make_hermes_tree


@pytest.fixture(autouse=True)
def _no_real_gateway_service(monkeypatch):
    """run_import() may start an existing gateway service post-restore; tests must
    never touch the host's systemd/launchd."""
    import hermes_cli.gateway as gateway_mod

    monkeypatch.setattr(service_setup, "ensure_gateway_service", lambda **kw: False)
    monkeypatch.setattr(gateway_mod, "_is_service_running", lambda: False)


def test_run_backup_prunes_older_default_named_zips_but_not_others(tmp_path, monkeypatch):
    """Hourly `hermes backup` callers accumulated 150+ zips; --keep bounds the default-named
    ones and leaves custom-named or foreign zips alone (#81317)."""
    from argparse import Namespace
    from hermes_cli import backup as backup_mod

    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: x\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for i in range(4):
        (tmp_path / f"hermes-backup-2026-01-0{i + 1}-000000.zip").write_bytes(b"old")
    (tmp_path / "my-archive.zip").write_bytes(b"mine")

    backup_mod.run_backup(Namespace(output=None, keep=2))

    kept = sorted(p.name for p in tmp_path.glob("hermes-backup-*.zip"))
    assert len(kept) == 2 and kept[0] == "hermes-backup-2026-01-04-000000.zip"
    assert (tmp_path / "my-archive.zip").exists()


def test_retention_does_not_delete_custom_prefix_sharing_output(tmp_path, monkeypatch):
    """A custom -o name starting with hermes-backup- must survive retention pruning."""
    import zipfile
    from argparse import Namespace
    from hermes_cli import backup as backup_mod

    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: x\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    older = tmp_path / "hermes-backup-2026-01-01-000000.zip"
    newer = tmp_path / "hermes-backup-2026-01-02-000000.zip"
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    out_zip = tmp_path / "hermes-backup-0.zip"

    assert backup_mod.run_backup(Namespace(output=str(out_zip), keep=1)) is True

    assert out_zip.exists(), "retention must not delete the archive just created"
    assert newer.exists(), "timestamped retention keeps the newest generated archive"
    assert not older.exists(), "timestamped retention still prunes older generated archives"
    with zipfile.ZipFile(out_zip) as zf:
        assert "config.yaml" in zf.namelist()


def test_retention_prunes_older_dashboard_generated_names_but_not_hand_made(tmp_path, monkeypatch):
    """Dashboard backups carry a ``-<8hex>`` suffix; --keep must bound them too, while still
    leaving hand-made zips that merely share the prefix alone."""
    import zipfile
    from argparse import Namespace
    from hermes_cli import backup as backup_mod

    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: x\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    older = tmp_path / "hermes-backup-2026-01-01-000000-abcd1234.zip"
    newer = tmp_path / "hermes-backup-2026-01-02-000000-deadbeef.zip"
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    out_zip = tmp_path / "hermes-backup-0.zip"

    assert backup_mod.run_backup(Namespace(output=str(out_zip), keep=1)) is True

    assert out_zip.exists(), "retention must not delete the archive just created"
    assert newer.exists(), "timestamped retention keeps the newest dashboard archive"
    assert not older.exists(), "dashboard-generated archives are retention candidates"
    with zipfile.ZipFile(out_zip) as zf:
        assert "config.yaml" in zf.namelist()


@pytest.fixture
def hermes_home(tmp_path):
    from persistence_assembly import close_stores_under

    home = tmp_path / ".hermes"
    home.mkdir()
    try:
        yield home
    finally:
        close_stores_under(home)


def test_import_restores_the_session_store_with_its_message_uids(tmp_path, monkeypatch, hermes_home):
    """A backup ships state.db as a SQLite snapshot and an import puts it back byte-for-byte: the durable
    message ids come back with the rows."""
    from persistence_assembly import close_stores_under, open_persistence, profile_scope
    from tests.fixtures.storage_read import conversation
    from tests.fixtures.storage_seed import seed_messages, seed_session

    _make_hermes_tree(hermes_home)
    with open_persistence(profile_scope(home=hermes_home)) as store:
        seed_session(store, "s", "cli", model="m")
        seed_messages(store, "s", {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"})
        uids = [m["message_uid"] for m in conversation(store, "s")]
    assert len(uids) == 2 and all(len(u) == 32 for u in uids)

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from hermes_cli.backup import run_backup, run_import

    out_zip = tmp_path / "backup.zip"
    run_backup(Namespace(output=str(out_zip)))
    # Closing the store leaves its POSIX header probe cached until profile teardown.
    close_stores_under(hermes_home)
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        (hermes_home / name).unlink(missing_ok=True)
    assert run_import(Namespace(zipfile=str(out_zip), force=True)) is None

    with open_persistence(profile_scope(home=hermes_home)) as restored:
        assert [m["message_uid"] for m in conversation(restored, "s")] == uids
