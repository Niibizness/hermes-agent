"""Bound history work without losing pressure, title or exit diagnostics."""

import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent import title_generator, usage_anchor
from agent.model_metadata import estimate_tokens_rough
from agent.turn_finalizer import _log_turn_exit
from agent.turn_request_assembly import assemble_api_request


def test_anchor_prices_each_row_once_and_rechecks_earlier_sidecars():
    messages = [{"role": "user", "content": "ask", "api_content": "extra"},
                {"role": "assistant", "content": "answer"}]
    with patch.object(usage_anchor, "message_fingerprint", wraps=usage_anchor.message_fingerprint) as digest:
        anchor = usage_anchor.capture_usage_anchor(100, 8, messages)
        assert digest.call_count == len(messages)
        digest.reset_mock()
        assert usage_anchor.anchored_context_tokens(messages, anchor) == 108
        assert digest.call_count == len(messages)
    messages[0]["api_content"] = "changed"
    assert usage_anchor.anchored_context_tokens(messages, anchor) is None


def test_only_stale_anchor_needs_replay_pressure_and_real_floor():
    messages = [{"role": "user", "content": "ask"}]
    agent = SimpleNamespace(
        _usage_anchor=usage_anchor.capture_usage_anchor(100, 8, messages),
        context_compressor=SimpleNamespace(last_real_prompt_tokens=500),
        api_mode="codex_responses", provider="openai-codex", prefill_messages=[], tools=[],
        _use_prompt_caching=False, _sanitize_api_messages=lambda rows: rows,
        _drop_thinking_only_and_merge_users=lambda rows, **kwargs: rows,
    )
    suffix = "Please retry"

    def assemble():
        return assemble_api_request(
            agent, messages=messages, current_turn_user_idx=0, _ext_prefetch_cache="",
            _plugin_user_context="", active_system_prompt="", pending_moa_prepared_request=None,
            request_logger=logging.getLogger(__name__),
        )

    with (
        patch("agent.turn_request_assembly.build_api_messages", side_effect=lambda *a, **k: ([dict(messages[0])], "")),
        patch("agent.turn_request_assembly.add_empty_response_retry_hint", return_value=suffix),
        patch("agent.conversation_loop._midturn_request_pressure_tokens", return_value=200) as pressure,
    ):
        request = assemble()
        assert request.request_pressure_tokens == 108 + estimate_tokens_rough(suffix)
        assert request.approx_tokens > 0 and agent._request_pressure_anchored
        pressure.assert_not_called()
        messages[0]["content"] = "rewritten"
        assert assemble().request_pressure_tokens == 500
        assert not agent._request_pressure_anchored
        pressure.assert_called_once()


def test_derived_title_stops_after_four_real_requests():
    db = SimpleNamespace(get_session_title_source=lambda sid: "derived", get_session_title=lambda sid: "Draft")
    history = [{"role": "user", "content": ""}, {"role": "assistant", "content": "ready"}]
    history.extend({"role": "user", "content": f"Question {i}"} for i in range(10))
    with patch.object(title_generator, "_is_real_user_turn", wraps=title_generator._is_real_user_turn) as check:
        assert title_generator.maybe_auto_title(db, "s", "Next question", history) is None
    assert check.call_count == 6


def test_disabled_info_still_stamps_activity_and_warns_on_pending_tools(caplog):
    class NoScan(list):
        def __iter__(self):
            raise AssertionError("disabled turn diagnostics walked history")

    agent = SimpleNamespace(_touch_activity=Mock(), model="m", max_iterations=5, iteration_budget=None, session_id="s")
    logger = logging.getLogger(__name__)
    caplog.set_level(logging.WARNING, logger=logger.name)
    messages = [{"role": "assistant", "tool_calls": [{"function": {"name": "read_file"}}]}, {"role": "tool"}]
    _log_turn_exit(agent, NoScan(messages), "", 1, "interrupted", True, logger)
    agent._touch_activity.assert_called_once_with("turn end logged")
    _log_turn_exit(agent, messages, "", 1, "stopped", False, logger)
    assert "tool_turns=1" in caplog.text and "last_tool=read_file" in caplog.text
