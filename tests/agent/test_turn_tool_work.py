"""Tool-round work scales with the batch and the relevant history."""

from unittest.mock import patch

import pytest

from agent.tool_call_batches import expand_local_tool_batches
from agent.tool_executor import execute_tool_calls_segmented
from agent.turn_tool_round import run_tool_round
from run_agent import AIAgent
from tests.agent import test_run_agent as _base
from tests.agent.test_run_agent import _mock_assistant_msg, _mock_tool_call
from tools.results import BudgetConfig

agent = _base.agent
_mock_plugin_discovery = _base._mock_plugin_discovery


def test_singleton_dedup_needs_no_argument_parsing():
    calls = [_mock_tool_call(arguments='{"query":"one"}')]
    with patch("run_agent.json") as codec:
        assert AIAgent._deduplicate_tool_calls(calls) is calls
        codec.loads.assert_not_called()


def test_todo_pairing_stops_at_boundary_without_copying_prefix():
    class NoSlices(list):
        def __getitem__(self, index):
            assert not isinstance(index, slice)
            return super().__getitem__(index)

    history = NoSlices([
        {"role": "assistant", "tool_calls": [{"id": "t", "function": {"name": "todo_list"}}]},
        {"role": "tool", "tool_call_id": "other"},
        {"role": "tool", "tool_call_id": "t"},
    ])
    assert AIAgent._tool_response_matches_todo_call(history, 2)
    history.insert(1, {"role": "user", "content": "next"})
    assert not AIAgent._tool_response_matches_todo_call(history, 3)


def test_segmented_dispatch_resolves_one_budget_for_all_results(agent):
    calls = [_mock_tool_call(arguments=f'{{"query":"{i}"}}', call_id=f"c{i}") for i in range(3)]
    messages = []
    budget = BudgetConfig(turn_budget=100)
    with (
        patch("tools.calls.handle_function_call", return_value="ok"),
        patch("agent.tool_executor._budget_for_agent", return_value=budget) as resolve,
        patch("agent.tool_executor.enforce_turn_budget") as enforce,
    ):
        execute_tool_calls_segmented(
            agent, _mock_assistant_msg(tool_calls=calls), messages, "task",
            segments=[("parallel", calls[:2]), ("sequential", calls[2:])],
        )
    assert [row["tool_call_id"] for row in messages] == ["c0", "c1", "c2"]
    resolve.assert_called_once_with(agent)
    enforce.assert_called_once()
    assert enforce.call_args.kwargs["config"] is budget


def test_expanded_call_avoids_historical_id_with_one_history_pass(agent):
    class History(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    agent.valid_tool_names = {"tool_call"}
    args = '{"calls":[{"name":"read_file","arguments":{"path":"a"}},{"name":"read_file","arguments":{"path":"b"}}]}'
    parent = _mock_tool_call("tool_call", args, "parent")
    child_id = expand_local_tool_batches([parent])[1].id
    history = History([{"role": "assistant", "tool_calls": [{"id": child_id}]}])
    message = _mock_assistant_msg(content="", tool_calls=[parent])

    class Staged(Exception):
        pass

    with patch("agent.turn_tool_round.stage_tool_call_message", side_effect=Staged), pytest.raises(Staged):
        run_tool_round(
            agent, assistant_message=message, finish_reason="tool_calls", messages=history,
            conversation_history=[], api_call_count=1, effective_task_id="task", user_message="read",
            system_message="", active_system_prompt="", compression_attempts=0, max_compression_attempts=1,
            final_response=None, failed=False, _turn_exit_reason=None, truncated_tool_call_retries=0,
            current_turn_user_idx=0,
        )
    assert history.passes == 1
    assert [call.id for call in message.tool_calls] == ["parent", f"{child_id}_d2"]
    assert history[0]["tool_calls"][0]["id"] == child_id
