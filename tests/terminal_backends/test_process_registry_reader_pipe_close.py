"""The one-shot exit must not hang on a pipe its live reader still holds (#142193).

Before the Windows pipe reader polled for available bytes, a direct child
exiting while a descendant held its stdout pipe left the reader blocked in ``read()``.
``_reconcile_local_exit`` then publishes the session through ``_move_to_finished`` ->
``_publish_finished`` -> ``_release_finished_handles``, and closing the stream from the
reconciling thread waits on the buffer lock the blocked read holds: the one-shot run hung at exit
for hours, and its completion was never delivered.

These cases drive the REAL Windows path - a real process tree, a real pipe, a real reader thread -
so nothing about the host is faked: the reader hands a leftover pipe to the drain thread,
which releases it once the last writer exits.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading

import pytest

from tests.waiting import wait_until


@pytest.mark.platforms("windows")
@pytest.mark.parametrize("use_log", [False, True])
def test_poll_waits_for_the_readers_last_chunk(tmp_path, monkeypatch, use_log):
    from terminal_backends.process_registry import ProcessRegistry

    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_scope_argv", lambda *args: [
        sys.executable, "-S", "-c", "print('final-diagnostic')"])
    if use_log:
        monkeypatch.setattr("terminal_backends.process_registry.worker_output_log",
                            lambda sid: tmp_path / f"{sid}.log")
    entered = threading.Event()
    ingest = registry._ingest_output

    def pause(session, text, **kwargs):
        if "final-diagnostic" in text:
            entered.set()
            session._reader_finish_requested.wait(5)
        ingest(session, text, **kwargs)

    monkeypatch.setattr(registry, "_ingest_output", pause)
    session = registry.spawn_local("echo final-diagnostic", cwd=str(tmp_path))
    try:
        assert entered.wait(60)
        assert session.process.wait(timeout=10) == 0
        registry.arm_completion_notice(session)
        registry.poll(session.id)
        assert session._completion_event.wait(5)
        assert "final-diagnostic" in registry.completion_queue.get_nowait()["output"]
    finally:
        session._reader_finish_requested.set()
        session._reader_thread.join(timeout=10)


@pytest.mark.platforms("windows")
@pytest.mark.live_system_guard_bypass  # the orphan is reparented to init: signalling it is the point
def test_the_one_shot_linger_completes_with_a_reader_owned_pipe(tmp_path, monkeypatch):
    """The reported symptom: a live descendant holds the pipe, and the linger must still finish."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    import terminal_backends.process_registry as pr

    registry = pr.ProcessRegistry()
    # Keep the reader pending until the linger has taken its snapshot and
    # asked for the final drain, even if the test thread is descheduled.
    ingest = registry._ingest_output

    def pause_after_pid(session, text, **kwargs):
        ingest(session, text, **kwargs)
        if "\n" in text:
            session._reader_finish_requested.wait(60)

    monkeypatch.setattr(registry, "_ingest_output", pause_after_pid)
    # The direct child exits at once and leaves a descendant holding the stdout pipe.
    go, wrote = tmp_path / "go", tmp_path / "wrote"
    descendant = (
        "from pathlib import Path\n"
        "from tests.waiting import wait_until\n"
        f"wait_until(Path({str(go)!r}).exists, timeout=120)\n"
        "print('x' * 300000, flush=True)\n"
        f"Path({str(wrote)!r}).touch()\n"
    )
    child = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, '-c', {descendant!r}])\n"
        "print(p.pid, flush=True)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )
    session = registry.adopt_local(proc, command="reader-owned-pipe", cwd=str(tmp_path))
    reader = session._reader_thread
    grandchild_pid = None
    try:
        wait_until(lambda: session.process.poll() is not None, timeout=30, what="the direct child exits")
        wait_until(lambda: "\n" in session.output_buffer, timeout=30, what="the reader captures the pid")
        grandchild_pid = int(session.output_buffer.strip().split()[0])
        assert reader is not None

        returned = threading.Event()
        result = {}

        def _linger():
            result["value"] = registry.wait_for_pending_completions(timeout=20, poll_interval=0.2)
            returned.set()

        threading.Thread(target=_linger, daemon=True).start()
        assert returned.wait(25), (
            "the one-shot linger blocked closing the reader-owned pipe (#142193)")
        assert session.id in result["value"]["completed"], "the linger must complete the session"
        assert session._completion_event.is_set(), "the completion must be published"
        # Completion must not wait for the descendant or break its stdout.
        reader.join(timeout=30)
        assert not reader.is_alive(), "the reader waited for the descendant"
        go.touch()
        wait_until(wrote.exists, timeout=30, what="the descendant writes more than a pipe buffer")
        wait_until(lambda: proc.stdout.closed, timeout=30, what="the drain releases the leftover pipe")
        grandchild_pid = None
    finally:
        session._reader_finish_requested.set()
        if grandchild_pid:
            with contextlib.suppress(OSError, ProcessLookupError):
                os.kill(grandchild_pid, signal.SIGTERM)
        if reader is not None:
            reader.join(timeout=30)
