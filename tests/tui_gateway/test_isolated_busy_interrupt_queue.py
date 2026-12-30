"""Busy replacement interrupts in isolated sessions must not invalidate the parent's queue.

With turn isolation the parent holds the queued prompt while the child runs the live turn.
A busy-mode interrupt-for-replacement used to reach the child as an ordinary Stop, which bumped
the child's queued-prompt generation; the parent then drained the replacement with its old
generation and the child rejected it. Explicit Stop must still clear/invalidate the queue.
"""

from __future__ import annotations

import io
import json
import threading
import time
import types

import pytest

from tui_gateway import server
from tui_gateway.compute_host import ComputeHost


def _frames(out: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def _wait(out: io.StringIO, predicate, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in _frames(out):
            if predicate(frame):
                return frame
        time.sleep(0.01)
    raise AssertionError(f"timed out; saw={_frames(out)}")


@pytest.fixture()
def turn_env(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(server, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_usage", lambda agent: {})


class _Agent:
    def __init__(self) -> None:
        self.session_id = "s1-key"
        self.prompts: list[str] = []
        self.stop = threading.Event()

    def clear_interrupt(self):
        return None

    def hard_interrupt(self, *a, **k):
        self.stop.set()

    def run_conversation(self, prompt, *, conversation_history=None, stream_callback=None, **_kw):
        self.prompts.append(prompt)
        first = len(self.prompts) == 1
        chunks = []
        if first:
            for i in range(500):
                if self.stop.is_set():
                    break
                chunk = f"{i:03d} "
                chunks.append(chunk)
                if stream_callback is not None:
                    stream_callback(chunk)
                time.sleep(0.01)
        else:
            final = f"{prompt} ok"
            if stream_callback is not None:
                stream_callback(final)
            chunks = [final]
        final = "".join(chunks)
        messages = [*(conversation_history or []), {"role": "user", "content": prompt},
                    {"role": "assistant", "content": final}]
        return {"final_response": final, "messages": messages}


def _session(agent) -> dict:
    return {
        "agent": agent, "session_key": "s1-key", "history": [], "history_lock": threading.Lock(),
        "history_version": 0, "running": False, "attached_images": [], "image_counter": 0,
        "cols": 80, "slash_worker": None, "show_reasoning": False, "tool_progress_mode": "all",
        "inflight_turn": None, "active_session_lease": object(),
    }


def test_busy_interrupt_preserves_generation_for_replacement_and_follower(turn_env):
    out = io.StringIO()
    host = ComputeHost(stdout=out, heartbeat_secs=0)
    sid = "s1"
    agent = _Agent()
    session = _session(agent)
    server._sessions[sid] = session
    try:
        host.handle_frame({"type": "turn.start", "sid": sid, "request_id": "turn-1", "prompt": "A"})
        _wait(out, lambda f: f["type"] == "rpc" and f["message"]["params"]["type"] == "message.delta")
        host.handle_frame({"type": "interrupt", "sid": sid, "request_id": "busy-int", "preserve_queued": True})
        ack = _wait(out, lambda f: f["type"] == "interrupt.ack" and f["request_id"] == "busy-int")
        end1 = _wait(out, lambda f: f["type"] == "turn.end" and f["request_id"] == "turn-1")
        assert ack["applied"] is True
        assert end1["interrupted"] is True
        assert session.get("_queued_prompt_generation", 0) == 0

        host.handle_frame({"type": "turn.start", "sid": sid, "request_id": "turn-2", "prompt": "B",
                           "queued_prompt_generation": 0})
        end2 = _wait(out, lambda f: f["type"] == "turn.end" and f["request_id"] == "turn-2")
        assert end2["interrupted"] is False

        host.handle_frame({"type": "turn.start", "sid": sid, "request_id": "turn-3", "prompt": "C",
                           "queued_prompt_generation": 0})
        end3 = _wait(out, lambda f: f["type"] == "turn.end" and f["request_id"] == "turn-3")
        assert end3["interrupted"] is False
    finally:
        agent.stop.set()
        server._sessions.pop(sid, None)
        host.close()

    assert agent.prompts == ["A", "B", "C"]


def test_explicit_stop_interrupt_still_clears_queue_and_bumps_generation(turn_env, monkeypatch):
    monkeypatch.setenv("HERMES_COMPUTE_HOST_CHILD", "1")
    out = io.StringIO()
    host = ComputeHost(stdout=out, heartbeat_secs=0)
    sid = "s1"
    agent = _Agent()
    session = _session(agent)
    session.update(running=True, queued_prompt={"text": "queued", "transport": None},
                   queued_prompts=[{"text": "later", "transport": None}])
    server._sessions[sid] = session
    try:
        host._handle_interrupt({"sid": sid, "request_id": "stop"})
    finally:
        server._sessions.pop(sid, None)
        host.close()

    ack = _frames(out)[-1]
    assert ack["type"] == "interrupt.ack" and ack["applied"] is True
    assert session["queued_prompt"] is None and "queued_prompts" not in session
    assert session["_queued_prompt_generation"] == 1
    assert session["_turn_cancel_requested"] is True


def test_parent_busy_interrupt_marks_isolated_interrupt_as_replacement(monkeypatch):
    calls = []
    fired = threading.Event()

    class _Supervisor:
        def interrupt(self, sid, *, request_id=None, preserve_queued=False):
            calls.append((sid, request_id, preserve_queued))
            fired.set()

    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "interrupt")
    monkeypatch.setattr(server, "_session_compression_in_flight", lambda session: False)
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda session, _cfg=None: True)
    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda cfg=None: _Supervisor())
    session = {
        "agent": None, "agent_ready": threading.Event(), "session_key": "s1-key", "history": [],
        "history_version": 0, "history_lock": threading.Lock(), "running": True,
        "attached_images": [], "attached_media": [], "image_counter": 0, "cols": 80,
        "slash_worker": None, "show_reasoning": False, "tool_progress_mode": "all",
        "inflight_turn": {"user": "A"}, "created_at": time.time(), "last_active": time.time(),
    }

    resp = server._handle_busy_submit("r1", "sid", session, "B", "ws-1")

    assert resp["result"]["status"] == "queued"
    assert fired.wait(2.0), "replacement interrupt was not issued"
    assert calls == [("sid", None, True)]
    assert session["queued_prompt"]["text"] == "B"
    assert session.get("_queued_prompt_generation", 0) == 0
