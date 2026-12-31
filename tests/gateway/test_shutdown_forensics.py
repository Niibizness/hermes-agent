"""Tests for gateway.shutdown_forensics — fast snapshot + async diag spawn."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from gateway import shutdown_forensics as sf

# ---------------------------------------------------------------------------
# snapshot_shutdown_context
# ---------------------------------------------------------------------------

class TestSnapshotShutdownContext:

    def test_detects_takeover_marker_for_self(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        marker = tmp_path / ".gateway-takeover.json"
        marker.write_text(
            f'{{"target_pid": {os.getpid()}, "replacer_pid": 99999}}',
            encoding="utf-8",
        )
        ctx = sf.snapshot_shutdown_context(signal.SIGTERM)
        assert "takeover_marker" in ctx
        assert ctx["takeover_marker_for_self"] is True

    def test_planned_stop_marker_fields_survive_in_snapshot_and_log_line(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        marker = tmp_path / ".gateway-planned-stop.json"
        marker.write_text(
            '{"target_pid": 4242, "stopper_pid": 999, "written_at": "2026-12-31T05:00:00+00:00", "restart": true}',
            encoding="utf-8",
        )
        ctx = sf.snapshot_shutdown_context(None)
        assert ctx["planned_stop_marker"] is not None
        assert ctx["planned_stop_stopper_pid"] == 999
        assert ctx["planned_stop_written_at"] == "2026-12-31T05:00:00+00:00"
        assert ctx["planned_stop_marker_target_pid"] == 4242
        line = sf.format_context_for_log(ctx)
        assert "planned_stop_marker_present=yes" in line
        assert "planned_stop_stopper_pid=999" in line
        assert "planned_stop_written_at=2026-12-31T05:00:00+00:00" in line
        assert "planned_stop_marker_target_pid=4242" in line
        assert "planned_stop_marker_restart=yes" in line
        assert "planned_stop_marker_for_self=no" in line  # foreign target_pid
        assert "planned_stop_marker_fresh=" in line

    def test_planned_stop_marker_ttl_and_self_target_validation(self, tmp_path, monkeypatch):
        from datetime import datetime, timedelta, UTC
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        marker = tmp_path / ".gateway-planned-stop.json"
        now = datetime.now(UTC).isoformat()
        old = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()

        # A fresh marker naming this PID is the only one counted as ours.
        marker.write_text(
            f'{{"target_pid": {os.getpid()}, "stopper_pid": 999, "written_at": "{now}"}}',
            encoding="utf-8",
        )
        ctx = sf.snapshot_shutdown_context(None)
        assert ctx["planned_stop_marker_fresh"] is True
        assert ctx["planned_stop_marker_for_self"] is True
        line = sf.format_context_for_log(ctx)
        assert "planned_stop_marker_for_self=yes" in line
        assert "planned_stop_marker_fresh=yes" in line

        # A stale marker naming this PID is not fresh and not attributed as ours.
        marker.write_text(
            f'{{"target_pid": {os.getpid()}, "stopper_pid": 999, "written_at": "{old}"}}',
            encoding="utf-8",
        )
        ctx = sf.snapshot_shutdown_context(None)
        assert ctx["planned_stop_marker_fresh"] is False
        assert ctx["planned_stop_marker_for_self"] is False
        line = sf.format_context_for_log(ctx)
        assert "planned_stop_marker_for_self=no" in line
        assert "planned_stop_marker_fresh=no" in line

        # A fresh marker naming another PID is foreign.
        marker.write_text(
            f'{{"target_pid": {os.getpid() + 1}, "stopper_pid": 999, "written_at": "{now}"}}',
            encoding="utf-8",
        )
        ctx = sf.snapshot_shutdown_context(None)
        assert ctx["planned_stop_marker_fresh"] is True
        assert ctx["planned_stop_marker_for_self"] is False
        line = sf.format_context_for_log(ctx)
        assert "planned_stop_marker_for_self=no" in line

    @pytest.mark.parametrize("env, expected", [
        ({}, "under_systemd=no supervisor=none"),  # a macOS launchd orphan: ppid 1, nothing revives it
        ({"INVOCATION_ID": "abc"}, "under_systemd=yes supervisor=systemd"),
        ({"HERMES_LAUNCHD_LABEL": "ai.hermes.gateway"}, "under_systemd=no supervisor=launchd"),
    ])
    def test_supervisor_comes_from_its_stamp_not_from_ppid_1(self, monkeypatch, env, expected):
        for key in ("INVOCATION_ID", "XPC_SERVICE_NAME", "HERMES_LAUNCHD_LABEL"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(sf.os, "getppid", lambda: 1)
        line = sf.format_context_for_log(sf.snapshot_shutdown_context(signal.SIGTERM))
        assert expected in line

# ---------------------------------------------------------------------------
# persisted snapshots must never include process argv (#112459)
# ---------------------------------------------------------------------------

_ARGV_CANARY = "lin_api_CANARY_SHUTDOWN_FORENSICS_9f3a2c"

@pytest.fixture
def child_with_secret_argv():
    """A live child whose argv carries a token-shaped value, like ``docker exec -e KEY=...``."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", f"--token={_ARGV_CANARY}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()

class TestArgvFreePersistence:

    @pytest.mark.platforms("linux")
    def test_snapshot_and_log_line_identify_process_without_argv(self, child_with_secret_argv):
        """/proc-backed summaries keep pid/name/ppid/state but never the command line, so neither
        the JSON snapshot nor the warning line can carry a credential from a parent's argv."""
        summary = sf._proc_summary(child_with_secret_argv.pid)
        assert summary["pid"] == child_with_secret_argv.pid
        assert summary["name"]  # identity survives
        assert "cmdline" not in summary

        ctx = sf.snapshot_shutdown_context(signal.SIGTERM)
        ctx["parent"] = summary
        line = sf.format_context_for_log(ctx)
        assert _ARGV_CANARY not in line and _ARGV_CANARY not in sf.context_as_json(ctx)
        assert f"parent_pid={child_with_secret_argv.pid}" in line

# ---------------------------------------------------------------------------
# spawn_async_diagnostic
# ---------------------------------------------------------------------------

class TestSpawnAsyncDiagnostic:
    @pytest.mark.platforms("linux")
    def test_spawns_subprocess_and_writes_output(self, tmp_path):
        self._assert_diagnostic_written(tmp_path)

    @pytest.mark.platforms("macos")
    def test_spawns_without_gnu_timeout_on_macos(self, tmp_path):
        """Stock macOS has no ``timeout`` binary and BSD ``ps``; the diagnostic still lands."""
        self._assert_diagnostic_written(tmp_path)

    @staticmethod
    def _assert_diagnostic_written(tmp_path):
        log_path = tmp_path / "diag.log"
        pid = sf.spawn_async_diagnostic(log_path, "SIGTERM", timeout_seconds=3.0)
        assert pid is not None and pid > 0

        # Wait briefly for the subprocess to write — bounded by its own timeout.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if log_path.exists() and log_path.stat().st_size > 0:
                # Wait a touch longer for the script to finish writing
                time.sleep(0.2)
                break
            time.sleep(0.1)

        # Reap the subprocess so it doesn't show up as a zombie.
        try:
            os.waitpid(pid, 0)
        except (ChildProcessError, OSError):
            pass

        assert log_path.exists()
        contents = log_path.read_text(encoding="utf-8", errors="replace")
        assert "shutdown diagnostic" in contents
        assert "SIGTERM" in contents
        lines = contents.splitlines()
        ps_section = lines[lines.index("--- ps (top 60 by cpu, comm only) ---") + 1:]
        assert ps_section and ps_section[0].split()[:2] == ["PID", "PPID"], \
            "ps column header must lead the listing, not sort as a 0.0-cpu row"

    @pytest.mark.platforms("linux")
    def test_diagnostic_log_omits_child_argv_and_is_owner_only(self, tmp_path, child_with_secret_argv):
        """The detached ps/pstree walk must not write any process's argv to disk, and the log
        (even one created 0644 by an earlier release) ends up owner-only."""
        log_path = tmp_path / "diag.log"
        log_path.write_text("prior\n", encoding="utf-8")
        os.chmod(log_path, 0o644)

        pid = sf.spawn_async_diagnostic(log_path, "SIGTERM", timeout_seconds=5.0)
        assert pid is not None
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    break
            except ChildProcessError:
                break
            time.sleep(0.1)

        contents = log_path.read_text(encoding="utf-8", errors="replace")
        assert "shutdown diagnostic" in contents
        assert _ARGV_CANARY not in contents
        assert (log_path.stat().st_mode & 0o777) == 0o600

# ---------------------------------------------------------------------------
# parse_systemd_duration_to_us
# ---------------------------------------------------------------------------

class TestParseSystemdDuration:
    def test_seconds(self):
        assert sf.parse_systemd_duration_to_us("90s") == 90 * 1_000_000

    def test_minutes(self):
        assert sf.parse_systemd_duration_to_us("3min") == 180 * 1_000_000
