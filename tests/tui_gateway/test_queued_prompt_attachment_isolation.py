"""A queued text-only prompt must not consume media staged for a later message.

Draining a queued batch with no images must pass an explicit empty attachment list: a missing
(None) list means "consume the session's currently staged attachments", which let a text-only
queued prompt steal an image/clip staged after it was queued. Verify both the inline admission
path and the isolated compute-host frame path.
"""

from __future__ import annotations

import threading
import types

from tui_gateway import server


def _session(**extra) -> dict:
    base = {
        "agent": types.SimpleNamespace(clear_interrupt=lambda: None, session_id="k"),
        "session_key": "k", "history": [], "history_lock": threading.Lock(),
        "history_version": 0, "running": False, "transport": None,
        "attached_images": [], "attached_media": [], "image_counter": 0, "cols": 80,
        "inflight_turn": {"user": "running", "assistant": "", "streaming": True},
        "created_at": 0.0, "last_active": 0.0,
    }
    base.update(extra)
    return base


def _queued_text(text: str = "queued text") -> dict:
    return {"text": text, "transport": None}


def test_queued_text_drain_keeps_later_staged_media_for_next_inline_submit(monkeypatch):
    session = _session(queued_prompt=_queued_text(),
                       attached_images=["/tmp/later.png"], attached_media=["/tmp/later.mp4"])
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _session, _cfg=None: False)
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_compression_in_flight", lambda _s: False)
    sent = []

    def run(rid, sid, sess, text, **kwargs):
        admitted = server._admit_prompt_turn(
            sid, sess, text, kwargs.get("image_paths"), kwargs.get("queued_prompt_generation"),
            kwargs.get("display_kind"), kwargs.get("display_metadata"))
        assert admitted is not None
        sent.append((text, admitted[0]))
        return True

    monkeypatch.setattr(server, "_run_prompt_submit", run)

    assert server._drain_queued_prompt("r1", "sid", session) is True
    assert sent == [("queued text", [])]
    assert session["attached_images"] == ["/tmp/later.png"]
    assert session["attached_media"] == ["/tmp/later.mp4"]

    # The next explicit submit still receives the media staged for it.
    next_images, _agent = server._admit_prompt_turn("sid", session, "next", None, None, None, None)
    assert next_images == ["/tmp/later.png", "/tmp/later.mp4"]
    assert session["attached_images"] == [] and session["attached_media"] == []


def test_queued_text_drain_keeps_later_staged_media_for_next_isolated_submit(monkeypatch):
    session = _session(agent=None, agent_ready=threading.Event(), queued_prompt=_queued_text(),
                       attached_images=["/tmp/later.png"], attached_media=["/tmp/later.mp4"],
                       _compute_host_active=True)
    frames = []

    class _Supervisor:
        def submit_turn(self, frame, *, on_complete=None):
            frames.append(dict(frame))
            return frame["request_id"]

    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _session, _cfg=None: True)
    monkeypatch.setattr(server, "_load_cfg", lambda: {})
    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda cfg=None: _Supervisor())

    assert server._drain_queued_prompt("r1", "sid", session) is True
    assert len(frames) == 1
    assert frames[0]["attached_images"] == []
    assert frames[0]["attached_media"] == []
    assert session["attached_images"] == ["/tmp/later.png"]
    assert session["attached_media"] == ["/tmp/later.mp4"]
    assert session["running"] is True

    # The next explicit submit carries and consumes the staged media.
    with session["history_lock"]:
        session["running"] = False
    response = server._submit_prompt_to_compute_host("r2", "sid", session, "next")
    assert response["result"]["status"] == "streaming"
    assert len(frames) == 2
    assert frames[1]["attached_images"] == ["/tmp/later.png"]
    assert frames[1]["attached_media"] == ["/tmp/later.mp4"]
    assert session["attached_images"] == [] and session["attached_media"] == []
