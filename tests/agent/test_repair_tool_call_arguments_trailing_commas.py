"""Trailing-comma repair must not rewrite commas inside JSON string values."""

import json

from agent.message_sanitization import _repair_tool_call_arguments


def test_commas_inside_string_values_survive_repair():
    raw = '{"path": "data.txt", "content": "a,]b and , } c",}'
    out = json.loads(_repair_tool_call_arguments(raw, "write_file"))
    assert out == {"path": "data.txt", "content": "a,]b and , } c"}


def test_structural_trailing_commas_are_still_removed():
    out = json.loads(_repair_tool_call_arguments('{"items": [1, 2,],}', "todo_list"))
    assert out == {"items": [1, 2]}


def test_escaped_quotes_do_not_break_string_tracking():
    raw = r'{"content": "he said \", }\" ok",}'
    out = json.loads(_repair_tool_call_arguments(raw, "write_file"))
    assert out == {"content": 'he said ", }" ok'}
