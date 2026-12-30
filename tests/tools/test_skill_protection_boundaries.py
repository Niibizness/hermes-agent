"""Regression tests for skill deletion/removal protection boundaries.

Categorized names resolve to pins, remove_file cannot strip a skill's root SKILL.md, and
recursive delete/archive refuses a tree containing a separately locked nested skill.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import skill_usage
from tools.skill_manager_tool import (
    _create_skill,
    _delete_skill,
    _find_skill,
    _remove_file,
    skill_manage,
)


@contextmanager
def _isolated(skills: Path):
    with patch("tools.skills_tool.SKILLS_DIR", skills), \
         patch("agent.skill_utils.get_all_skills_dirs", return_value=[skills]):
        yield


@pytest.fixture
def skills(tmp_path, monkeypatch):
    home = tmp_path / "home"
    skills = home / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    yield skills
    for module in [m for m in sys.modules if m.startswith("_hermes_user_")]:
        sys.modules.pop(module, None)


def _content(name: str) -> str:
    return (
        "---\n"
        f"name: {name}\n"
        "description: Boundary regression test skill.\n"
        "---\n\n"
        f"# {name}\n\n"
        "Step 1.\n"
    )


def test_categorized_delete_honours_pin_recorded_under_bare_name(skills):
    with _isolated(skills):
        created = _create_skill("pinned-cat", _content("pinned-cat"), category="ops")
        assert created["success"], created
        assert skill_usage.set_pinned("pinned-cat", True)

        result = json.loads(skill_manage(action="delete", name="ops/pinned-cat"))

    assert result["success"] is False
    assert "pinned" in result["error"].lower()
    assert (skills / "ops" / "pinned-cat" / "SKILL.md").exists()


def test_remove_file_cannot_remove_root_skill_md_but_still_removes_supporting_file(skills):
    with _isolated(skills):
        assert _create_skill("protected-skill", _content("protected-skill"))["success"]
        from tools.skill_manager_tool import _write_file
        assert _write_file("protected-skill", "references/note.md", "note")["success"]

        refused = _remove_file("protected-skill", "SKILL.md")
        removed_support = _remove_file("protected-skill", "references/note.md")

    assert refused["success"] is False
    assert "SKILL.md" in refused["error"]
    assert (skills / "protected-skill" / "SKILL.md").exists()
    assert removed_support["success"] is True
    assert not (skills / "protected-skill" / "references" / "note.md").exists()


def test_remove_file_root_skill_md_refused_for_pinned_skill(skills):
    with _isolated(skills):
        assert _create_skill("pinned-remove", _content("pinned-remove"))["success"]
        assert skill_usage.set_pinned("pinned-remove", True)
        result = json.loads(skill_manage(
            action="remove_file", name="pinned-remove", file_path="SKILL.md"))

    assert result["success"] is False
    assert "SKILL.md" in result["error"]
    assert (skills / "pinned-remove" / "SKILL.md").exists()


def test_remove_file_root_skill_md_refused_for_essential_skill(skills):
    with _isolated(skills):
        assert _create_skill(
            "hermes-agent", _content("hermes-agent"), category="autonomous-ai-agents")["success"]
        result = _remove_file("autonomous-ai-agents/hermes-agent", "SKILL.md")

    assert result["success"] is False
    assert "SKILL.md" in result["error"]
    assert (skills / "autonomous-ai-agents" / "hermes-agent" / "SKILL.md").exists()


def test_remove_file_root_skill_md_refused_in_background_review(skills):
    from tools.skill_manager_guards import mark_background_review_skill_read
    from tools.skill_provenance import (
        BACKGROUND_REVIEW, reset_current_write_origin, set_current_write_origin,
    )

    with _isolated(skills):
        assert _create_skill("bg-remove", _content("bg-remove"))["success"]
        token = set_current_write_origin(BACKGROUND_REVIEW)
        try:
            mark_background_review_skill_read(skills / "bg-remove" / "SKILL.md")
            result = json.loads(skill_manage(
                action="remove_file", name="bg-remove", file_path="SKILL.md"))
        finally:
            reset_current_write_origin(token)

    assert result["success"] is False
    assert "SKILL.md" in result["error"]
    assert (skills / "bg-remove" / "SKILL.md").exists()


def test_delete_refuses_parent_with_locked_nested_skill(skills):
    with _isolated(skills):
        assert _create_skill("outer", _content("outer"))["success"]
        child = skills / "outer" / "nested-child"
        child.mkdir()
        (child / "SKILL.md").write_text(_content("nested-child"), encoding="utf-8")
        assert skill_usage.set_locked("nested-child", True)

        result = json.loads(skill_manage(action="delete", name="outer"))

    assert result["success"] is False
    assert "locked" in result["error"].lower()
    assert "nested-child" in result["error"]
    assert (skills / "outer" / "SKILL.md").exists()
    assert (skills / "outer" / "nested-child" / "SKILL.md").exists()


def test_archive_refuses_parent_with_locked_nested_skill(skills):
    with _isolated(skills):
        assert _create_skill("outer-archive", _content("outer-archive"))["success"]
        child = skills / "outer-archive" / "nested-child"
        child.mkdir()
        (child / "SKILL.md").write_text(_content("nested-child"), encoding="utf-8")
        assert skill_usage.set_locked("nested-child", True)

        ok, message = skill_usage.archive_skill("outer-archive")

    assert ok is False
    assert "locked" in message.lower()
    assert "nested-child" in message
    assert (skills / "outer-archive" / "SKILL.md").exists()
    assert (skills / "outer-archive" / "nested-child" / "SKILL.md").exists()


def test_background_review_delete_refuses_parent_with_user_owned_nested_skill(skills):
    from tools.skill_provenance import reset_current_write_origin, set_current_write_origin

    with _isolated(skills):
        assert _create_skill("outer-bg-owned", _content("outer-bg-owned"))["success"]
        assert _create_skill("umbrella", _content("umbrella"))["success"]
        child = skills / "outer-bg-owned" / "nested-user"
        child.mkdir()
        (child / "SKILL.md").write_text(_content("nested-user"), encoding="utf-8")
        skill_usage.record_created("outer-bg-owned", agent_created=True)

        token = set_current_write_origin("background_review")
        try:
            result = json.loads(skill_manage(
                action="delete", name="outer-bg-owned", absorbed_into="umbrella"))
        finally:
            reset_current_write_origin(token)

    assert result["success"] is False
    assert "nested-user" in result["error"]
    assert "user-owned" in result["error"]
    assert (skills / "outer-bg-owned" / "SKILL.md").exists()
    assert (skills / "outer-bg-owned" / "nested-user" / "SKILL.md").exists()


@pytest.mark.parametrize("context", ["background_review", "curator"])
def test_autonomous_archive_refuses_parent_with_user_owned_nested_skill(skills, context):
    from tools.skill_ledger import reset_ledger_actor, set_ledger_actor
    from tools.skill_provenance import reset_current_write_origin, set_current_write_origin

    with _isolated(skills):
        assert _create_skill("outer-auto-owned", _content("outer-auto-owned"))["success"]
        child = skills / "outer-auto-owned" / "nested-user"
        child.mkdir()
        (child / "SKILL.md").write_text(_content("nested-user"), encoding="utf-8")
        skill_usage.record_created("outer-auto-owned", agent_created=True)

        if context == "background_review":
            token = set_current_write_origin("background_review")
            try:
                ok, message = skill_usage.archive_skill("outer-auto-owned")
            finally:
                reset_current_write_origin(token)
        else:
            token = set_ledger_actor("curator")
            try:
                ok, message = skill_usage.archive_skill("outer-auto-owned")
            finally:
                reset_ledger_actor(token)

    assert ok is False
    assert "nested-user" in message
    assert "user-owned" in message
    assert (skills / "outer-auto-owned" / "SKILL.md").exists()
    assert (skills / "outer-auto-owned" / "nested-user" / "SKILL.md").exists()
