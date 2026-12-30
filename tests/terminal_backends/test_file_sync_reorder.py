"""Sync-back must not redirect a remote edit to another skill root after a config reorder."""

from __future__ import annotations

import io
import json
import logging
import tarfile
from pathlib import Path

from terminal_backends.file_sync import FileSyncManager, SyncEntry, iter_sync_files


def _configure(home: Path, *roots: Path) -> None:
    (home / "config.yaml").write_text(
        "skills:\n  project_discovery: false\n  external_dirs: "
        + json.dumps([str(root) for root in roots]) + "\n",
        encoding="utf-8")


def _download(contents: dict[str, bytes]):
    def download(dest: Path) -> None:
        with tarfile.open(dest, "w") as tar:
            for name, content in contents.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return download


def test_sync_back_preserves_both_roots_when_mapping_was_reordered(tmp_path, monkeypatch, caplog):
    home = tmp_path / ".hermes"
    (home / "skills").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    first, second = tmp_path / "ext-a", tmp_path / "ext-b"
    first.mkdir()
    second.mkdir()
    _configure(home, first, second)

    first_file = first / "note.txt"
    second_file = second / "note.txt"
    first_file.write_bytes(b"first-original")
    second_file.write_bytes(b"second-original")

    mapping = iter_sync_files("/root/.hermes")
    assert SyncEntry(str(first_file), "/root/.hermes/external_skills/0/note.txt", "note.txt") in mapping
    assert SyncEntry(str(second_file), "/root/.hermes/external_skills/1/note.txt", "note.txt") in mapping

    mgr = FileSyncManager(
        get_files_fn=lambda: iter_sync_files("/root/.hermes"),
        upload_fn=lambda source, destination: None,
        delete_fn=lambda paths: None,
        bulk_download_fn=_download({"root/.hermes/external_skills/0/note.txt": b"remote-edit"}),
    )
    mgr.sync(force=True)
    assert mgr._committed_mapping["/root/.hermes/external_skills/0/note.txt"].host_path == str(first_file)
    assert mgr._pushed_hashes["/root/.hermes/external_skills/0/note.txt"]

    # Reorder the roots after upload/commit: the same remote path now names a different host root.
    _configure(home, second, first)
    reordered = iter_sync_files("/root/.hermes")
    assert next(e for e in reordered
                if e.remote_path == "/root/.hermes/external_skills/0/note.txt").host_path == str(second_file)

    with caplog.at_level(logging.WARNING, logger="terminal_backends.file_sync"):
        mgr.sync_back(hermes_home=home)

    # Neither root is overwritten: the remote edit is refused because the committed mapping changed.
    assert second_file.read_bytes() == b"second-original"
    assert first_file.read_bytes() == b"first-original"
    assert any("changed since upload" in r.getMessage() for r in caplog.records)
