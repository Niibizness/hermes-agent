"""The unlink+move restore fallback must not destroy a live database on failure.

The live database and its sidecars are moved aside (never unlinked first) and put back if
publication fails, so the original stays readable with its committed rows.
"""

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from persistence.sqlite.admin import _backup


def _make_db(path: Path, marker: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES (?)", (marker,))
        conn.commit()


def _make_wal_db(path: Path, marker: str) -> None:
    """Create *path* with committed rows in a real -wal/-shm pair left beside it."""
    work = path.parent / f".wal-seed-{path.name}"
    work.mkdir()
    seed = work / path.name
    conn = sqlite3.connect(seed)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.commit()
        conn.execute("INSERT INTO t VALUES (?)", (marker,))
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(seed) + suffix)
            if src.exists():
                shutil.copy2(src, Path(str(path) + suffix))
    finally:
        conn.close()
        shutil.rmtree(work, ignore_errors=True)
    assert all(Path(str(path) + suffix).exists() for suffix in ("", "-wal", "-shm"))


@pytest.mark.parametrize("failure", ["sidecar", "final"])
def test_failure_keeps_live_database_and_sidecars_readable(tmp_path, monkeypatch, failure):
    src, dst = tmp_path / "snapshot.db", tmp_path / "state.db"
    _make_db(src, "snapshot")
    _make_wal_db(dst, "live")
    wal = Path(str(dst) + "-wal")
    before_main = dst.read_bytes()
    before_wal = wal.read_bytes()

    monkeypatch.setattr(_backup, "foreign_state_db_holders", lambda path: [])
    target = Path(os.path.realpath(dst))
    tmp_file = target.parent / f".{target.name}.snap_restore"
    real_replace = os.replace

    def flaky_replace(src_path, dst_path):
        src_s = str(src_path)
        if failure == "sidecar" and src_s == str(wal):
            raise OSError("simulated sidecar removal failure")
        if failure == "final" and src_s == str(tmp_file):
            raise OSError("simulated final replacement failure")
        return real_replace(src_path, dst_path)

    monkeypatch.setattr(os, "replace", flaky_replace)

    assert _backup._replace_db_file(src, dst, None, 0o700) is False
    assert dst.read_bytes() == before_main
    assert wal.read_bytes() == before_wal
    assert not tmp_file.exists()
    with closing(sqlite3.connect(dst)) as conn:
        assert conn.execute("SELECT v FROM t").fetchall() == [("live",)]


def test_successful_fallback_publishes_snapshot_and_cleans_backup(tmp_path, monkeypatch):
    src, dst = tmp_path / "snapshot.db", tmp_path / "state.db"
    _make_db(src, "snapshot")
    _make_db(dst, "live")
    monkeypatch.setattr(_backup, "foreign_state_db_holders", lambda path: [])

    assert _backup._replace_db_file(src, dst, None, 0o700) is True
    with closing(sqlite3.connect(dst)) as conn:
        assert conn.execute("SELECT v FROM t").fetchall() == [("snapshot",)]
    assert not list(tmp_path.glob(".state.db.restore-backup-*"))
