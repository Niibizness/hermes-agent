"""Native Responses preflight must count the checkpoint-pruned wire (#96155)."""

from types import SimpleNamespace
from unittest.mock import patch

from agent.codex_responses_adapter import estimate_native_responses_preflight_tokens
from agent.compaction.context_accounting import capture_usage_anchor
from agent.compaction.turn.post_tool import compress_after_tool_results
from agent.compaction.turn.preflight_flow import TurnCompactionGuard
from agent.compaction.ui.display import compute_session_context_breakdown
from agent.model_metadata import estimate_request_tokens_rough
from agent.turn_context import _preflight_request_tokens


def _paused_compaction_guard():
    guard = TurnCompactionGuard()
    guard.paused = True
    return guard


def _codex_agent(**over):
    agent = SimpleNamespace(
        api_mode="codex_responses",
        provider="openai-codex",
        model="gpt-5.6",
        base_url="https://chatgpt.com/backend-api/codex",
        _base_url_hostname="chatgpt.com",
        _base_url_lower="https://chatgpt.com/backend-api/codex",
        codex_responses_native_compaction=True,
        _native_compaction_rejected=False,
        codex_responses_compact_threshold=None,
        runtime_capabilities=None,
        capabilities={},
        compression_enabled=True,
        _codex_reasoning_replay_enabled=True,
        context_compressor=SimpleNamespace(threshold_tokens=765_000),
        tools=None,
        max_tokens=None,
    )
    for key, value in over.items():
        setattr(agent, key, value)
    return agent


def _history_with_checkpoint():
    # Pre-checkpoint assistant/tool rows are dropped from the wire; user
    # asks are retained. A durable estimate that counts those dropped rows
    # is what falsely tripped local compression in #96155.
    pre = []
    for i in range(30):
        pre.append({"role": "user", "content": f"ask {i}"})
        pre.append({"role": "assistant", "content": "working " + ("tool output " * 400)})
        pre.append(
            {
                "role": "tool",
                "content": "result " + ("payload " * 400),
                "tool_call_id": f"call-{i}",
            }
        )
    checkpoint_turn = {
        "role": "assistant",
        "content": "checkpointed turn",
        "codex_reasoning_items": [
            {
                "type": "compaction",
                "encrypted_content": "blob",
                "_issuer_kind": "codex_backend",
            }
        ],
    }
    tail = [{"role": "user", "content": "follow-up after checkpoint"}]
    return pre + [checkpoint_turn] + tail


def test_post_tool_generic_pressure_counts_system_and_tools_once(monkeypatch):
    observed = []
    compressor = SimpleNamespace(context_length=128_000, last_prompt_tokens=0, should_compress=lambda n: observed.append(n))
    agent = _codex_agent(api_mode="chat_completions", context_compressor=compressor,
                         tools=[{"type": "function", "function": {"name": "lookup", "description": "tool" * 50}}])
    monkeypatch.setattr("agent.compaction._feasibility.ensure_compression_feasibility_checked", lambda *_: None)
    messages = [{"role": "user", "content": "ask"}, {"role": "tool", "content": "result"}]
    system = "system prompt " * 200
    compress_after_tool_results(
        agent, messages=messages, active_system_prompt=system, system_message=None, user_message="ask",
        conversation_history=[], compression_attempts=0, max_compression_attempts=1,
        effective_task_id=None, final_response=None, turn_exit_reason=None, current_turn_user_idx=0,
        turn_compaction_guard=_paused_compaction_guard(),
    )
    assert observed == [estimate_request_tokens_rough(messages, system_prompt=system, tools=agent.tools)]


def test_usage_anchor_skips_native_history_conversion(monkeypatch):
    from agent.turn_request_assembly import assemble_api_request

    messages = [{"role": "user", "content": "ask"}]
    agent = _codex_agent(
        _usage_anchor=capture_usage_anchor(5432, 0, messages), prefill_messages=[], _use_prompt_caching=False,
        _sanitize_api_messages=lambda rows: rows, _drop_thinking_only_and_merge_users=lambda rows, **kw: rows)
    monkeypatch.setattr("agent.turn_request_assembly.build_api_messages", lambda *a, **k: ([dict(messages[0])], ""))
    calls = []
    monkeypatch.setattr("agent.codex_responses_adapter.estimate_native_responses_preflight_tokens",
                        lambda *a, **k: calls.append(a))
    request = assemble_api_request(
        agent, messages=messages, current_turn_user_idx=0, _ext_prefetch_cache=None, _plugin_user_context=None,
        active_system_prompt="", pending_moa_prepared_request=None, request_logger=None)
    assert request.request_pressure_tokens == 5432
    assert not calls


def test_returns_none_when_api_mode_is_not_codex_responses():
    agent = _codex_agent(api_mode="chat_completions")
    assert estimate_native_responses_preflight_tokens(agent, _history_with_checkpoint()) is None


def test_returns_none_when_native_compaction_is_disabled():
    agent = _codex_agent(codex_responses_native_compaction=False)
    assert estimate_native_responses_preflight_tokens(agent, _history_with_checkpoint()) is None




def test_pruned_estimate_is_far_below_durable_transcript():
    agent = _codex_agent()
    messages = _history_with_checkpoint()
    generic = estimate_request_tokens_rough(messages)
    native = estimate_native_responses_preflight_tokens(agent, messages)

    assert native is not None
    assert generic > native * 2
    assert native < 8_000


def test_context_breakdown_counts_only_a_replayable_checkpoint_and_preserves_the_tail():
    agent = _codex_agent()
    messages = _history_with_checkpoint()
    messages[-2]["codex_reasoning_items"][0]["_issuer_model"] = agent.model
    messages.append({"role": "assistant", "content": "new output " * 400})
    with patch("agent.system_prompt.build_system_prompt_parts", return_value={"stable": "fixture"}):
        compact = compute_session_context_breakdown(agent, messages)
        agent._native_compaction_rejected = True
        rejected = compute_session_context_breakdown(agent, messages)
        agent._native_compaction_rejected = False
        agent.model = "other-model"
        foreign = compute_session_context_breakdown(agent, messages)

    assert 500 < compact["context_used"] == compact["estimated_total"] < 8000
    assert rejected["estimated_total"] == foreign["estimated_total"] > compact["estimated_total"] * 2


def test_checkpoint_invalidates_the_pre_compaction_meter_until_usage_arrives():
    from agent.compaction.ui.display import context_usage_fields
    from agent.compaction.context_compressor import ContextCompressor

    comp = ContextCompressor(model="fixture", config_context_length=100_000, quiet_mode=True)
    agent = _codex_agent(context_compressor=comp)
    messages = _history_with_checkpoint()
    comp.update_from_response({"prompt_tokens": 98_000})
    comp.note_native_compaction_checkpoint()
    with patch("agent.system_prompt.build_system_prompt_parts", return_value={"stable": "fixture"}):
        waiting = compute_session_context_breakdown(agent, messages)
        assert waiting["context_used"] == waiting["estimated_total"] < 8000
        assert waiting["context_source"] == "local_estimate"
        assert "context_used" not in context_usage_fields(comp)
        comp.update_from_response({"prompt_tokens": 12_345})
        measured = compute_session_context_breakdown(agent, messages)
        assert measured["context_used"] == 12_345
        assert measured["context_source"] == "provider_usage"


def test_checkpoint_estimates_price_retained_api_content_without_rewriting_history():
    agent = _codex_agent()
    messages = _history_with_checkpoint()
    saved = {"role": "user", "content": "visible", "api_content": "memory " * 4000}
    messages.append(dict(saved))
    wire = [*messages[:-1], {"role": "user", "content": saved["api_content"]}]
    with patch("agent.system_prompt.build_system_prompt_parts", return_value={"stable": "fixture"}):
        expected = compute_session_context_breakdown(agent, wire)["estimated_total"]
        assert compute_session_context_breakdown(agent, messages)["estimated_total"] == expected
    native = estimate_native_responses_preflight_tokens(agent, messages)
    assert native is not None and native == estimate_native_responses_preflight_tokens(agent, wire)
    assert messages[-1] == saved


def test_context_estimate_never_refreshes_the_account_catalog_for_a_priority_request():
    agent = _codex_agent(api_key="fixture", request_overrides={"service_tier": "priority"})
    messages = _history_with_checkpoint()
    with (
        patch("agent.system_prompt.build_system_prompt_parts", return_value={"stable": "fixture"}),
        patch("agent.model_metadata._codex_catalog_probe_allowed", return_value=True),
        patch("agent.model_metadata.fetch_codex_catalog_entries", return_value=([], 200)) as fetch,
    ):
        assert compute_session_context_breakdown(agent, messages)["estimated_total"] < 8000
        fetch.assert_not_called()


def test_preflight_wrapper_uses_pruned_estimate_when_eligible():
    agent = _codex_agent()
    messages = _history_with_checkpoint()
    native = estimate_native_responses_preflight_tokens(agent, messages)
    wrapped = _preflight_request_tokens(agent, messages, "")

    assert native is not None
    assert wrapped == native


def test_preflight_wrapper_falls_back_to_generic_when_ineligible():
    agent = _codex_agent(api_mode="chat_completions")
    messages = _history_with_checkpoint()
    generic = estimate_request_tokens_rough(messages)

    assert _preflight_request_tokens(agent, messages, "") == generic


# ── Mid-turn pre-API guard parity (#96995) ────────────────────────────────
# The mid-turn guard in conversation_loop must measure the same pruned wire
# payload the turn-prologue preflight does (#96644/#96155); before #96995 it
# used the generic durable-history estimate and false-tripped 600s local
# compression on compacted native-Codex sessions.


def test_midturn_pressure_uses_pruned_estimate_when_eligible():
    from agent.conversation_loop import _midturn_request_pressure_tokens
    from agent.model_metadata import estimate_messages_tokens_rough

    agent = _codex_agent()
    messages = [{"role": "system", "content": "be brief"}] + _history_with_checkpoint()
    native = estimate_native_responses_preflight_tokens(
        agent, messages, system_prompt="be brief"
    )
    generic = estimate_messages_tokens_rough(messages)

    assert native is not None
    assert generic > native * 2
    # The assembled api_messages carry the system row; the helper must not
    # double-count it (converter skips system rows, system_prompt adds it once).
    assert _midturn_request_pressure_tokens(
        agent, messages, "be brief", generic
    ) == native


def test_midturn_pressure_falls_back_to_generic_plus_tools_when_ineligible():
    from agent.conversation_loop import (
        _estimate_tools_tokens_rough,
        _midturn_request_pressure_tokens,
    )
    from agent.model_metadata import estimate_messages_tokens_rough

    agent = _codex_agent(
        api_mode="chat_completions",
        tools=[{"type": "function", "function": {"name": "t", "parameters": {}}}],
    )
    messages = [{"role": "system", "content": "be brief"}] + _history_with_checkpoint()
    approx = estimate_messages_tokens_rough(messages)

    assert _midturn_request_pressure_tokens(
        agent, messages, "be brief", approx
    ) == approx + _estimate_tools_tokens_rough(agent.tools)
