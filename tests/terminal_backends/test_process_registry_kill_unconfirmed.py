"""A sandbox kill that timed out/refused/failed is not a confirmed kill.

The remote ``execute()`` result must be inspected: an unconfirmed kill leaves the
session running (and killable), and the poller reconciles its real exit separately.
"""

import time

import pytest

from terminal_backends.process_registry import ProcessRegistry, ProcessSession


class _Env:
    """Non-local backend double: returns queued kill results, then a fixed poll reply."""

    def __init__(self, kill_results, poll_output="5 0 exit:7\nhello"):
        self.kill_results = list(kill_results)
        self.poll_output = poll_output
        self.commands = []
        self.not_run = staticmethod(lambda result: bool(result.get("refused")))

    def execute(self, command, **_kwargs):
        self.commands.append(command)
        if command.startswith("kill "):
            return self.kill_results.pop(0)
        return {"output": self.poll_output}


def _session(env):
    return ProcessSession(
        id="proc_kill_unconfirmed", command="sleep 60", task_id="t1", started_at=time.time(),
        pid=4242, pid_scope="sandbox", env_ref=env, notify_on_complete=True,
    )


@pytest.fixture
def quiet_registry(monkeypatch):
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)
    monkeypatch.setattr("terminal_backends.process_registry.save_completed_result",
                        lambda *_a, **_k: None)
    return registry


@pytest.mark.parametrize("failure", [
    {"output": "[Command timed out after 5s]\n", "returncode": 124, "hermes_timed_out": True},
    {"output": "[device did not run: refused]\n", "returncode": 126, "refused": True},
    {"output": "kill: Operation not permitted\n", "returncode": 1},
], ids=["timeout", "refusal", "failure"])
def test_unconfirmed_kill_keeps_session_running_then_retry_succeeds(quiet_registry, failure):
    registry = quiet_registry
    env = _Env([dict(failure), {"output": "", "returncode": 0}])
    session = _session(env)
    registry._running[session.id] = session

    first = registry.kill_process(session.id)

    assert first["status"] == "error", first
    assert first.get("process_running") is True
    assert session.id in registry._running and session.id not in registry._finished
    assert session.exited is False and session.exit_code is None
    assert session.completion_reason != "killed"
    assert session.env_ref is env

    second = registry.kill_process(session.id)

    assert second["status"] == "killed", second
    assert session.exited is True and session.exit_code == -15
    assert session.id not in registry._running and session.id in registry._finished


def test_failed_kill_lets_the_poller_reconcile_the_real_exit(quiet_registry, monkeypatch):
    registry = quiet_registry
    env = _Env(
        [{"output": "[Command timed out after 5s]\n", "returncode": 124, "hermes_timed_out": True}],
        poll_output="5 0 exit:7\nhello",
    )
    session = _session(env)
    registry._running[session.id] = session
    monkeypatch.setattr("terminal_backends.process_registry.time.sleep", lambda _s: None)

    result = registry.kill_process(session.id)
    assert result["status"] == "error", result

    registry._env_poller_loop(session, env, "/tmp/bg.log", "/tmp/bg.pid", "/tmp/bg.exit")

    assert session.exited is True
    assert (session.exit_code, session.completion_reason, session.termination_source) == (7, "exited", "")
    assert session.output_buffer == "hello"
    assert session.id in registry._finished
