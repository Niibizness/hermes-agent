"""A snapshot whose manifest lists a missing database must refuse before changing config."""

import json
import sqlite3
from contextlib import closing

import pytest

from hermes_cli import backup


def _database(path, rows):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, data TEXT)")
        conn.executemany("INSERT INTO sessions VALUES (?, ?)", rows)
        conn.commit()


def test_missing_database_refuses_before_config_changes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model: live\n", encoding="utf-8")
    _database(home / "state.db", [("live", "current")])

    snap_dir = home / "state-snapshots" / "damaged"
    snap_dir.mkdir(parents=True)
    (snap_dir / "config.yaml").write_text("model: snapshot\n", encoding="utf-8")
    files = {
        "state.db": 0,
        "config.yaml": (snap_dir / "config.yaml").stat().st_size,
    }
    (snap_dir / "manifest.json").write_text(
        json.dumps({"id": "damaged", "files": files}), encoding="utf-8"
    )

    assert backup.restore_quick_snapshot("damaged", hermes_home=home) is False
    assert (home / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT id FROM sessions").fetchall() == [("live",)]


@pytest.mark.parametrize("payload", [b"", b"not a sqlite database at all\n"])
def test_corrupt_database_refuses_before_config_changes(tmp_path, monkeypatch, payload):
    """A present but corrupt snapshot DB must fail preflight: config and the live DB stay intact."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model: live\n", encoding="utf-8")
    _database(home / "state.db", [("live", "current")])

    snap_dir = home / "state-snapshots" / "corrupt"
    snap_dir.mkdir(parents=True)
    (snap_dir / "config.yaml").write_text("model: snapshot\n", encoding="utf-8")
    (snap_dir / "state.db").write_bytes(payload)
    files = {
        "state.db": len(payload),
        "config.yaml": (snap_dir / "config.yaml").stat().st_size,
    }
    (snap_dir / "manifest.json").write_text(
        json.dumps({"id": "corrupt", "files": files}), encoding="utf-8"
    )

    assert backup.restore_quick_snapshot("corrupt", hermes_home=home) is False
    assert (home / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT id FROM sessions").fetchall() == [("live",)]
