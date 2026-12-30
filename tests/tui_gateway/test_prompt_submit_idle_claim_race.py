"""Two concurrent submits must not both claim an idle session.

Both pass prompt.submit's idle check before either claims the turn. The final
``_lock_in_submit_turn`` admission must re-check ``running`` under its lock and bounce the loser
back to the busy loop (here: queue), so only one worker starts against the session.
"""

from __future__ import annotations

import threading
import types
from concurrent.futures import ThreadPoolExecutor

from tui_gateway import server


def _session() -> dict:
    return {
        "agent": types.SimpleNamespace(clear_interrupt=lambda: None, session_id="claim-race-key"),
        "session_key": "claim-race-key", "history": [], "history_lock": threading.Lock(),
        "history_version": 0, "running": False, "attached_images": [], "attached_media": [],
        "image_counter": 0, "cols": 80, "slash_worker": None, "show_reasoning": False,
        "tool_progress_mode": "all", "inflight_turn": None, "transport": None,
    }


def test_concurrent_submitters_after_idle_check_only_one_claims_the_turn(monkeypatch):
    sid = "claim-race"
    session = _session()
    server._sessions[sid] = session
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _session, _cfg=None: False)
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *a, **k: None)
    monkeypatch.setattr(server, "_reattach_refusal", lambda *a, **k: None)
    monkeypatch.setattr(server, "current_transport", lambda: None)
    monkeypatch.setattr(server, "_persist_session_row_for_submit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_persist_queued_user_row", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_restart_completed_failed_agent_build", lambda *a, **k: False)
    monkeypatch.setattr(server, "_run_after_agent_ready", lambda *a, **k: None)

    real_claim = server._claim_submit_turn
    both_after_idle_check = threading.Barrier(2)

    def synchronized_claim(*args, **kwargs):
        both_after_idle_check.wait(timeout=5.0)
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(server, "_claim_submit_turn", synchronized_claim)

    def submit(text: str):
        return server._methods["prompt.submit"](
            f"rid-{text}", {"session_id": sid, "text": text, "queued": True})

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [f.result(timeout=10.0) for f in (pool.submit(submit, "first"),
                                                          pool.submit(submit, "second"))]
    finally:
        server._sessions.pop(sid, None)

    statuses = sorted(r["result"]["status"] for r in responses)
    assert statuses == ["queued", "streaming"], responses
    assert session["running"] is True
    # Exactly one turn was admitted; the other became a queued follow-up for it.
    assert session["inflight_turn"]["user"] in {"first", "second"}
    assert session["queued_prompt"]["text"] in {"first", "second"}
    assert session["inflight_turn"]["user"] != session["queued_prompt"]["text"]
