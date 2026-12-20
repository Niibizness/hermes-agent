"""Worker output survives a late adoption, a missed EXIT trap and cleanup races."""

import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from terminal_backends.process_registry import ProcessRegistry, ProcessSession, _checkpoint_path
from terminal_backends.process_registry_output_log import output_dir, worker_output_log
from terminal_backends.process_registry_results import RESULT_RETENTION_SECONDS


def _expire(path):
    old = time.time() - RESULT_RETENTION_SECONDS - 60
    os.utime(path, (old, old))


def test_finished_log_recovers_the_actual_tail(tmp_path, monkeypatch):
    registry = ProcessRegistry()
    log = tmp_path / "proc_large.log"
    log.write_bytes(b"first\n" + b"x" * (5 << 20) + b"\nfinal diagnostic\n")
    log.with_suffix(".exit").write_bytes(b"7\n")
    session = ProcessSession(id=log.stem, command="build", task_id="t", started_at=time.time(),
                             output_log=str(log), detached=True)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    registry._log_reader_loop(session)
    assert session.exit_code == 7
    assert session.output_buffer.endswith("final diagnostic\n")
    assert session.total_output_chars < log.stat().st_size


def test_locked_expired_entry_does_not_block_cleanup_or_launch(monkeypatch):
    monkeypatch.setattr("agent.runtime_session_store.is_worker_process", lambda: True)
    directory = output_dir()
    directory.mkdir(parents=True, exist_ok=True)
    locked = directory / "proc_locked.log"
    other = directory / "proc_other.log"
    for path in (locked, other):
        path.touch()
        marker = path.with_suffix(".exit")
        marker.touch()
        _expire(marker)
    unlink = Path.unlink

    def sharing_violation(path, **kwargs):
        if path == locked:
            raise PermissionError("sharing violation")
        return unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", sharing_violation)
    assert worker_output_log("proc_next") == directory / "proc_next.log"
    assert locked.exists() and locked.with_suffix(".exit").exists()
    assert not other.exists() and not other.with_suffix(".exit").exists()


@pytest.fixture
def worker_registry(monkeypatch):
    monkeypatch.setattr("agent.runtime_session_store.is_worker_process", lambda: True)
    registry = ProcessRegistry()
    # Execute a real child without a shell EXIT trap.
    monkeypatch.setattr(registry, "_scope_argv", lambda *args: [sys.executable, "-S", "-c", "raise SystemExit(7)"])
    return registry


def test_lost_worker_log_expires_but_quiet_log_is_preserved(tmp_path, monkeypatch, worker_registry):
    registry = worker_registry
    release = threading.Event()
    reader = registry._log_reader_loop
    checkpoint = registry._write_checkpoint
    retired = []

    def wait_for_checkpoint(session):
        release.wait(90)
        reader(session)

    def observe_checkpoint():
        checkpoint()
        if not json.loads(_checkpoint_path().read_text(encoding="utf-8-sig")):
            retired.append(lost.with_suffix(".exit").exists())

    monkeypatch.setattr(registry, "_log_reader_loop", wait_for_checkpoint)
    monkeypatch.setattr(registry, "_write_checkpoint", observe_checkpoint)
    session = registry.spawn_local("build", cwd=str(tmp_path))
    lost = Path(session.output_log)
    try:
        assert json.loads(_checkpoint_path().read_text(encoding="utf-8-sig"))[0]["pid"] == session.pid
        assert session.process.wait(timeout=60) == 7
        assert not lost.with_suffix(".exit").exists()
    finally:
        release.set()
    assert session._completion_event.wait(60)
    assert retired == [True]
    quiet = worker_output_log("proc_quiet")
    quiet.write_bytes(b"unfinished")
    _expire(quiet)
    _expire(lost.with_suffix(".exit"))
    worker_output_log("proc_next")
    assert not lost.exists()
    assert quiet.exists()


def test_failed_spawn_removes_worker_log(tmp_path, monkeypatch, worker_registry):
    def fail_spawn(*args, **kwargs):
        raise OSError("launch failed")

    monkeypatch.setattr(worker_registry, "_spawn_job", fail_spawn)
    with pytest.raises(OSError, match="launch failed"):
        worker_registry.spawn_local("build", cwd=str(tmp_path))
    assert not list(output_dir().glob("proc_*.log"))
