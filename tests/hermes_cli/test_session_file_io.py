"""Bounded file operations during discovery, export, backup and config validation."""

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from hermes_cli import backup, config_backend, foreign_sessions, session_export_md


def test_foreign_picker_stops_at_newest_valid_log_across_sources(tmp_path):
    project = tmp_path / "projects" / "example"
    project.mkdir(parents=True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    empty, newest, older = project / "empty.jsonl", sessions / "rollout-new.jsonl", project / "old.jsonl"
    message = {"role": "user", "content": "hello"}
    empty.write_text("invalid", encoding="utf-8")
    event = {"type": "response_item", "payload": {"type": "message", **message}}
    newest.write_text(json.dumps(event), encoding="utf-8")
    older.write_text(json.dumps({"type": "user", "message": message}), encoding="utf-8")
    for path, stamp in ((empty, 1_700_000_300), (newest, 1_700_000_200), (older, 1_700_000_100)):
        os.utime(path, (stamp, stamp))

    with patch.object(foreign_sessions, "_read_json_lines", wraps=foreign_sessions._read_json_lines) as read:
        rows = foreign_sessions.gather_foreign_sessions(claude_root=project.parent, codex_root=sessions, limit=1)
    assert [row.path for row in rows] == [newest.resolve()]
    assert [call.args[0] for call in read.call_args_list] == [empty.resolve(), newest.resolve()]


def test_manifest_hashes_exact_file_bytes_without_a_whole_file_read(tmp_path):
    path = tmp_path / "export.md"
    data = "雪\r\n".encode("utf-8") * 100_000
    path.write_bytes(data)
    with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")):
        manifest = session_export_md.append_manifest_entry(tmp_path, {"id": "s"}, path, fmt="md")
    assert json.loads(manifest.read_text(encoding="utf-8"))["sha256"] == hashlib.sha256(data).hexdigest()


def test_config_one_stat_per_lookup_still_detects_same_tick_rewrite(tmp_path, monkeypatch):
    path = tmp_path / "fixture.yaml"
    path.write_text("a: 1", encoding="utf-8")
    stat, frozen = Path.stat, path.stat()
    lookups = []

    def same_tick(p, *args, **kwargs):
        if p == path:
            lookups.append(p)
            return frozen
        return stat(p, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", same_tick)
    monkeypatch.setattr("utils.files.mtime_is_racy", lambda ns: True)
    first = config_backend.config_cache_version(path)
    path.write_text("a: 2", encoding="utf-8")
    second = config_backend.config_cache_version(path)
    assert first[:-1] == second[:-1] and first[-1] != second[-1]
    assert len(lookups) == 2
