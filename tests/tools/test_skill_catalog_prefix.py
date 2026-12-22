"""Catalog scans only need a decoded prefix of each skill."""

from pathlib import Path
from unittest.mock import Mock

from agent.skill_utils import TIER_LOCAL
from tools import skills_tool


def test_catalog_bounds_text_read_and_preserves_bom_and_replacement(tmp_path, monkeypatch):
    skill = tmp_path / "example" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_bytes(b"\xef\xbb\xbf---\nname: bounded\ndescription: caf\xc3\xa9\xff\n---\n" + b"x" * 50_000)
    monkeypatch.setattr(skills_tool, "skill_search_dirs", lambda: ([(TIER_LOCAL, tmp_path)], tmp_path))
    monkeypatch.setattr(skills_tool, "_SKILLS_CACHE", {})
    original_open = Path.open
    reads = []

    def observe(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        if path == skill:
            stream.read = Mock(wraps=stream.read)
            reads.append(stream.read)
        return stream

    monkeypatch.setattr(Path, "open", observe)
    rows = skills_tool.find_all_skills(skip_disabled=True)
    assert [(row["name"], row["description"]) for row in rows] == [("bounded", "café\ufffd")]
    assert len(reads) == 1
    reads[0].assert_called_once_with(4000)
