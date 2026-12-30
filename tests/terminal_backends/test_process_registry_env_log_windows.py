"""Bounded sandbox log windows for background processes.

A multi-megabyte log on the user's Desktop device used to be requested whole, exceeding the
device transport's ~1 MiB output cap; the truncated reply lost its header, the delta was
dropped, and finalization could discard the entire burst (and its watch patterns).
"""

import os
import re
import shlex
import shutil
import subprocess
import time

import pytest

from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from terminal_backends.process_registry_env_log import (
    LOG_DELTA_WINDOW_BYTES, log_delta_command, parse_log_delta_reply)


@pytest.mark.skipif(not shutil.which("sh"), reason="needs a POSIX sh")
def test_bounded_log_command_delivers_one_window_at_a_time(tmp_path):
    log = tmp_path / "bg.log"
    log.write_text("0123456789abcdefghijKLMNO", encoding="ascii")  # 25 ASCII bytes
    pid = tmp_path / "bg.pid"
    pid.write_text(f"{os.getpid()}\n", encoding="ascii")
    q = shlex.quote

    first = subprocess.run(
        ["sh", "-c", log_delta_command(q(str(log)), 0, q(str(pid)), q(str(tmp_path / "bg.exit")), max_bytes=10)],
        capture_output=True, timeout=30, check=False).stdout.decode("ascii")
    reply = parse_log_delta_reply(first)
    assert reply is not None
    assert (reply.offset, reply.size, reply.delta) == (0, 10, "0123456789")

    second = subprocess.run(
        ["sh", "-c", log_delta_command(q(str(log)), reply.size, q(str(pid)), q(str(tmp_path / "bg.exit")), max_bytes=10)],
        capture_output=True, timeout=30, check=False).stdout.decode("ascii")
    reply2 = parse_log_delta_reply(second)
    assert reply2 is not None
    assert (reply2.offset, reply2.size, reply2.delta) == (10, 20, "abcdefghij")

    third = subprocess.run(
        ["sh", "-c", log_delta_command(q(str(log)), reply2.size, q(str(pid)), q(str(tmp_path / "bg.exit")), max_bytes=10)],
        capture_output=True, timeout=30, check=False).stdout.decode("ascii")
    reply3 = parse_log_delta_reply(third)
    assert reply3 is not None
    assert (reply3.offset, reply3.size, reply3.delta) == (20, 25, "KLMNO")


class _CappedLogEnv:
    """A device-like env capped at ~1 MiB: oversized replies keep only the tail plus a notice."""

    def __init__(self, log: bytes, cap: int = 1024 * 1024):
        self.log = log
        self.cap = cap
        self.calls = 0
        self.max_chunk = 0

    def execute(self, command, **_kwargs):
        if "wc -c" not in command:
            # Only reached when the reply header was unreadable; let fallback finalize quickly.
            return {"output": "1\n" if "kill -0" in command else "0\n"}
        self.calls += 1
        offset_match = re.search(r"O=(\d+);", command)
        offset = int(offset_match.group(1)) if offset_match else 0
        window_match = re.search(r"O\+(\d+)\)\)", command)
        limit = int(window_match.group(1)) if window_match else len(self.log)
        if offset > len(self.log):
            offset = 0
        end = min(len(self.log), offset + limit)
        delta = self.log[offset:end]
        self.max_chunk = max(self.max_chunk, len(delta))
        raw = f"{end} {offset} exit:0\n".encode("ascii") + delta
        text = raw.decode("ascii")
        if len(raw) > self.cap:
            text = "[earlier output was cut by the Hermes Desktop app]\n" + raw[-self.cap:].decode("ascii")
        return {"output": text}


@pytest.fixture
def quiet_registry(monkeypatch):
    monkeypatch.setattr("hermes_cli.process_identity._update_supervised_pgids", lambda verb, pgids: None)
    registry = ProcessRegistry()
    monkeypatch.setattr("terminal_backends.process_registry.time.sleep", lambda _s: None)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)
    monkeypatch.setattr("terminal_backends.process_registry.save_completed_result",
                        lambda *_a, **_k: None)
    return registry


def test_device_poller_drains_multi_megabyte_log_and_fires_watch_pattern(quiet_registry):
    registry = quiet_registry
    filler_line = b"x" * 63 + b"\n"  # 64-byte lines
    log = filler_line * 30000 + b"MARKER_NEAR_END\n"  # ~1.9 MiB, marker near the end
    assert len(log) > 1024 * 1024
    env = _CappedLogEnv(log)
    session = ProcessSession(
        id="proc_big_device", command="big-output", task_id="t1", started_at=time.time(),
        watch_patterns=["MARKER_NEAR_END"],
    )
    registry._running[session.id] = session

    registry._env_poller_loop(session, env, "/tmp/big.log", "/tmp/big.pid", "/tmp/big.exit")

    assert session.exited is True and session.exit_code == 0
    assert "MARKER_NEAR_END" in session.output_buffer
    assert env.calls > 1
    assert env.max_chunk <= LOG_DELTA_WINDOW_BYTES
    events = [registry.completion_queue.get_nowait() for _ in range(registry.completion_queue.qsize())]
    assert any(evt.get("type") == "watch_match" and "MARKER_NEAR_END" in evt.get("output", "")
               for evt in events), events
