"""A deferred ``/model --once`` pick must last one turn, not two.

Selecting B with ``--once`` while a turn is running stashes it for the next turn. The switch
creates the one-turn restore snapshot on the turn thread; that snapshot must move into the
current turn so the temp model runs once and is restored before the following turn.
"""

from __future__ import annotations

import contextlib
import threading
import types

import pytest

from tui_gateway import server


class _Agent:
    def __init__(self) -> None:
        self.model = "model-A"
        self.provider = "prov-a"
        self.base_url = "https://a.example/v1"
        self.api_key = "sk-a"
        self.api_mode = "chat_completions"
        self.reasoning_config = None
        self._pre_agent_fallback = False

    def clear_interrupt(self):
        return None

    def switch_model(self, new_model, new_provider, api_key, base_url, api_mode, capabilities=None):
        self.model, self.provider, self.api_key, self.base_url, self.api_mode = (
            new_model, new_provider, api_key, base_url, api_mode)


class _StopAfterSelection(Exception):
    pass


def _session(agent) -> dict:
    return {
        "agent": agent, "session_key": "deferred-once-key", "history": [], "running": False,
        "history_lock": threading.Lock(), "history_version": 0, "attached_images": [],
        "attached_media": [], "image_counter": 0, "cols": 80, "slash_worker": None,
        "show_reasoning": False, "tool_progress_mode": "all",
    }


@pytest.fixture()
def turn_env(monkeypatch):
    from tui_gateway import prompt_turn

    sync_calls = []

    monkeypatch.setattr(server, "_set_session_context", lambda *a, **k: [])
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_profile_runtime_scope_tokens", lambda profile_home, **kwargs: None)
    monkeypatch.setattr(server, "_adopt_out_of_band_turns", lambda session: None)
    monkeypatch.setattr(server, "_sync_agent_fallback_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_sync_bot_capabilities", lambda sid, session: None)
    monkeypatch.setattr(server, "_sync_agent_daybreak", lambda agent: None)
    monkeypatch.setattr(server, "user_device_sidecar", types.SimpleNamespace(sync_agent=lambda *a, **k: None))
    monkeypatch.setattr(server, "_sync_agent_model_with_config",
                        lambda sid, session: sync_calls.append("model"))
    monkeypatch.setattr(server, "_sync_agent_compression_with_config",
                        lambda sid, session: sync_calls.append("compression"))
    for name in ("_restart_slash_worker", "_persist_live_session_runtime",
                 "_persist_live_session_system_prompt", "_append_model_switch_marker",
                 "_emit_session_info", "_merge_preflight_warning"):
        monkeypatch.setattr(server, name, lambda *a, **k: None)
    monkeypatch.setattr(server, "_expensive_model_confirm", lambda *a, **k: None)
    monkeypatch.setattr(server, "_pending_switch_selection_warning", lambda *a, **k: None)
    try:
        import hermes_cli.observability.shared_metrics_events as metrics
        monkeypatch.setattr(metrics, "record_model_switch", lambda **k: None)
    except Exception:
        pass
    monkeypatch.setattr(prompt_turn, "_stage_first_contact_onboarding_note",
                        lambda *a, **k: (_ for _ in ()).throw(_StopAfterSelection()))
    monkeypatch.setattr(server, "_stage_first_contact_onboarding_note",
                        lambda *a, **k: (_ for _ in ()).throw(_StopAfterSelection()))
    return sync_calls


def _started_model(session: dict, sync_calls: list) -> str:
    st = server._TurnRun(agent=None, one_turn_restore=None, terminal_callback=None,
                         receipt_committed=False)
    try:
        with pytest.raises(_StopAfterSelection):
            server._prepare_turn_input("sid", session, st, "hello", [])
        started = st.agent.model
    finally:
        server._release_turn_scopes("sid", session, st)
    return started


def test_deferred_once_pick_models_run_a_b_a(monkeypatch, turn_env):
    from hermes_cli.model_switch import ModelSwitchResult

    sync_calls = turn_env
    def fake_switch(**kwargs):
        model = kwargs["raw_input"].split()[0]
        return ModelSwitchResult(
            success=True, new_model=model, target_provider="prov-b",
            base_url="https://b.example/v1", api_key="sk-b", api_mode="chat_completions")

    monkeypatch.setattr("hermes_cli.model_switch.switch_model", fake_switch)
    sid = "deferred-once"
    agent = _Agent()
    session = _session(agent)
    server._sessions[sid] = session
    try:
        models = [_started_model(session, sync_calls)]

        # Select B with --once while turn 1 is running: config.set stashes it for next turn.
        session["running"] = True
        resp = server.handle_request({
            "id": "cfg", "method": "config.set",
            "params": {"session_id": sid, "key": "model",
                       "value": "model-B --provider prov-b --once"},
        })
        session["running"] = False
        assert resp["result"]["deferred"] is True
        assert agent.model == "model-A"

        sync_before_turn2 = list(sync_calls)
        models.append(_started_model(session, sync_calls))  # B, then restored to A
        assert agent.model == "model-A", "the one-turn override must be restored after turn 2"
        assert sync_calls == sync_before_turn2, "config sync must be skipped for the --once override"

        models.append(_started_model(session, sync_calls))
        assert sync_calls == [*sync_before_turn2, "model", "compression"]
    finally:
        server._sessions.pop(sid, None)

    assert models == ["model-A", "model-B", "model-A"]
