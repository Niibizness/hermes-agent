"""MoA aggregator cache decoration: the acting aggregator (``MoAChatCompletions``)
is re-read across iterations and stays decorated without mutating its prepared state.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace


def _response(content="synthesized guidance"):
    message = SimpleNamespace(content=content, tool_calls=[])
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(choices=[choice], usage=None, model="fake")


def test_repeated_aggregator_requests_keep_cached_provider_overrides(monkeypatch):
    from agent import moa_loop

    runtime = {"provider": "custom", "model": "x", "extra_body": {"keep": 1, "override": "slot"}}
    monkeypatch.setattr(moa_loop, "_slot_runtime", lambda slot: runtime)
    calls = []
    monkeypatch.setattr(moa_loop, "call_llm", lambda **kwargs: calls.append(kwargs["extra_body"]) or _response())
    completions = moa_loop.MoAChatCompletions.__new__(moa_loop.MoAChatCompletions)
    completions._pending_trace = None
    prepared = {"messages": [{"role": "user", "content": "hi"}], "aggregator_temperature": None,
                "aggregator": {"provider": "custom", "model": "x"}}
    completions._call_prepared_aggregator(prepared, {"extra_body": {"override": "caller"}})
    completions._call_prepared_aggregator(prepared, {})
    assert calls == [{"keep": 1, "override": "caller"}, {"keep": 1, "override": "slot"}]


def test_prepared_aggregator_plans_tools_without_decorating_prepared_state(monkeypatch):
    from agent import moa_loop

    calls = []
    monkeypatch.setattr(moa_loop, "call_llm", lambda **kwargs: calls.append(kwargs) or _response())
    monkeypatch.setattr(
        moa_loop,
        "_slot_runtime",
        lambda slot: {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
            "base_url": "https://api.anthropic.com",
            "api_mode": "anthropic_messages",
        },
    )
    completions = moa_loop.MoAChatCompletions.__new__(moa_loop.MoAChatCompletions)
    completions._pending_trace = None
    prepared = {
        "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "lookup"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "lookup", "function": {"name": "lookup", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "lookup", "content": "result"},
        ],
        "guidance": None,
        "aggregator": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
        "aggregator_temperature": None,
    }
    canonical_prepared = copy.deepcopy(prepared)
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}]

    completions._call_prepared_aggregator(prepared, {"tools": tools})

    assert "cache_control" in calls[0]["tools"][-1]
    assert "cache_control" not in tools[-1]
    assert prepared == canonical_prepared
