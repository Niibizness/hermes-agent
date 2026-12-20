"""Worker output survives a late adoption, a missed EXIT trap and cleanup races."""

import os
from pathlib import Path
import time

from terminal_backends.process_registry import ProcessRegistry, ProcessSession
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


def test_lost_worker_log_expires_but_quiet_log_is_preserved(monkeypatch):
    monkeypatch.setattr("agent.runtime_session_store.is_worker_process", lambda: True)
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    lost = worker_output_log("proc_lost")
    quiet = worker_output_log("proc_quiet")
    for path in (lost, quiet):
        path.write_bytes(b"unfinished")
        _expire(path)
    session = ProcessSession(id=lost.stem, command="build", task_id="t", started_at=time.time(),
                             output_log=str(lost), detached=True)
    registry._log_reader_loop(session)
    assert session.completion_reason == "lost"
    monkeypatch.setattr(time, "time", lambda now=time.time(): now + RESULT_RETENTION_SECONDS + 60)
    worker_output_log("proc_next")
    assert not lost.exists()
    assert quiet.exists()
