"""Aggregate budget checks only inspect spill eligibility after an overrun."""

from tools.results import BudgetConfig, enforce_turn_budget


def test_exact_budget_skips_spill_marker_search():
    class UnscannedText(str):
        def __contains__(self, value):
            raise AssertionError("searched for spill markers within budget")

    text = UnscannedText("abcd")
    messages = [{"name": "read_file", "content": text}, {"name": "skill_view", "content": "pinned"}]
    assert enforce_turn_budget(messages, config=BudgetConfig(turn_budget=len(text))) is messages
    assert messages[0]["content"] is text
