"""Regressions for backup traversal failures and preserving an existing good archive."""

import os
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import backup as backup_mod


def _make_home(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: test\n")
    private = home / "skills" / "private"
    private.mkdir(parents=True)
    (private / "secret.txt").write_text("must not be silently omitted\n")
    return home, private


def _deny_scandir(monkeypatch, denied: Path) -> None:
    """Make only *denied* raise PermissionError from os.scandir, exercising os.walk onerror."""
    real_scandir = os.scandir
    denied_key = os.path.normcase(os.path.abspath(str(denied)))

    def scandir(path="."):
        raw = os.fspath(path)
        if os.path.normcase(os.path.abspath(raw)) == denied_key:
            raise PermissionError(13, "Permission denied", raw)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)


def _point_home(monkeypatch, tmp_path, home):
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def test_unreadable_directory_fails_manual_backup_and_preserves_existing_archive(tmp_path, monkeypatch):
    home, private = _make_home(tmp_path)
    _point_home(monkeypatch, tmp_path, home)
    _deny_scandir(monkeypatch, private)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out_zip = out_dir / "custom-backup.zip"
    out_zip.write_bytes(b"previous good archive")

    assert backup_mod.run_backup(Namespace(output=str(out_zip), keep=1)) is False

    assert out_zip.read_bytes() == b"previous good archive", "failed run must not replace the good archive"
    salvage = out_dir / "custom-backup.incomplete.zip"
    assert salvage.exists(), "readable files must still be salvaged separately"
    with zipfile.ZipFile(salvage) as zf:
        names = zf.namelist()
        assert "config.yaml" in names
        assert not any("secret.txt" in name for name in names)


def test_unreadable_directory_fails_automatic_backup_and_preserves_existing_archive(tmp_path, monkeypatch):
    home, private = _make_home(tmp_path)
    _point_home(monkeypatch, tmp_path, home)
    _deny_scandir(monkeypatch, private)

    archive = tmp_path / "automatic.zip"
    archive.write_bytes(b"previous good archive")

    assert backup_mod._write_full_zip_backup(archive, home) is None

    assert archive.read_bytes() == b"previous good archive"
    salvage = tmp_path / "automatic.incomplete.zip"
    assert salvage.exists()
    with zipfile.ZipFile(salvage) as zf:
        assert "config.yaml" in zf.namelist()


def _fail_zip_member(monkeypatch, member: str) -> None:
    real_write = zipfile.ZipFile.write

    def flaky_write(self, filename, arcname=None, compress_type=None, compresslevel=None):
        if str(arcname) == member:
            raise OSError(5, "simulated source read failure")
        return real_write(self, filename, arcname, compress_type, compresslevel)

    monkeypatch.setattr(zipfile.ZipFile, "write", flaky_write)


def test_failed_manual_backup_does_not_replace_existing_archive(tmp_path, monkeypatch):
    home, _private = _make_home(tmp_path)
    # Keep the traversal clean here: this test isolates an entry read failure.
    (home / "broken.txt").write_text("cannot read\n")
    _point_home(monkeypatch, tmp_path, home)
    _fail_zip_member(monkeypatch, "broken.txt")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out_zip = out_dir / "archive.zip"
    out_zip.write_bytes(b"previous good archive")

    assert backup_mod.run_backup(Namespace(output=str(out_zip))) is False

    assert out_zip.read_bytes() == b"previous good archive"
    salvage = out_dir / "archive.incomplete.zip"
    assert salvage.exists()
    with zipfile.ZipFile(salvage) as zf:
        assert "config.yaml" in zf.namelist()
        assert "broken.txt" not in zf.namelist()


def test_failed_manual_backup_at_new_destination_publishes_incomplete_archive(tmp_path, monkeypatch):
    home, _private = _make_home(tmp_path)
    (home / "broken.txt").write_text("cannot read\n")
    _point_home(monkeypatch, tmp_path, home)
    _fail_zip_member(monkeypatch, "broken.txt")

    out_zip = tmp_path / "fresh.zip"

    assert backup_mod.run_backup(Namespace(output=str(out_zip))) is False

    assert out_zip.exists(), "a free destination keeps the existing incomplete-archive behavior"
    with zipfile.ZipFile(out_zip) as zf:
        assert "config.yaml" in zf.namelist()
        assert "broken.txt" not in zf.namelist()
