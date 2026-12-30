"""Relative vision/video media paths anchor to the session workspace, not the process cwd."""

import asyncio
import base64
from pathlib import Path

from tools.image_source import ResolveContext, resolve_image_source

PNG = base64.b64decode(
    b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
CLIP_SESSION = b"\x00\x00\x00\x18ftypmp42" + b"session-video"
CLIP_PROCESS = b"\x00\x00\x00\x18ftypmp42" + b"process-video"


def _two_workspaces(tmp_path, monkeypatch):
    from tools.terminal_tool import record_session_cwd

    session = tmp_path / "session"
    process = tmp_path / "process"
    session.mkdir()
    process.mkdir()
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.chdir(process)
    record_session_cwd("sess-media", str(session))
    return session, process


def _clear_session():
    from tools.terminal_tool import clear_session_cwd

    clear_session_cwd("sess-media")


def test_relative_image_resolves_against_session_workspace(tmp_path, monkeypatch):
    session, process = _two_workspaces(tmp_path, monkeypatch)
    try:
        (session / "shot.png").write_bytes(PNG)
        (process / "shot.png").write_bytes(SVG)

        resolved = asyncio.run(resolve_image_source("shot.png", ResolveContext(task_id="sess-media")))

        assert resolved.data == PNG
        assert resolved.mime == "image/png"
        assert resolved.origin == "file"
    finally:
        _clear_session()


def test_relative_image_missing_from_process_cwd_still_finds_session_file(tmp_path, monkeypatch):
    session, _process = _two_workspaces(tmp_path, monkeypatch)
    try:
        (session / "only-session.png").write_bytes(PNG)

        resolved = asyncio.run(resolve_image_source("only-session.png", ResolveContext(task_id="sess-media")))

        assert resolved.data == PNG
    finally:
        _clear_session()


def test_relative_video_resolves_against_session_workspace(tmp_path, monkeypatch):
    from tools.vision_tools import _materialize_video

    session, process = _two_workspaces(tmp_path, monkeypatch)
    try:
        (session / "clip.mp4").write_bytes(CLIP_SESSION)
        (process / "clip.mp4").write_bytes(CLIP_PROCESS)

        materialized = asyncio.run(_materialize_video("clip.mp4", "sess-media", []))

        assert Path(materialized).resolve() == (session / "clip.mp4").resolve()
        assert Path(materialized).read_bytes() == CLIP_SESSION
    finally:
        _clear_session()


def test_repeat_identity_uses_the_same_session_workspace_file(tmp_path, monkeypatch):
    from tools import vision_tools_history_budget as budget

    session, process = _two_workspaces(tmp_path, monkeypatch)
    with budget._repeat_lock:
        budget._repeat_counts.clear()
    try:
        session_key = budget._image_key(str(session / "shot.png"))
        assert budget._image_key("shot.png", task_id="sess-media") == session_key
        assert budget._image_key("shot.png", task_id="sess-media") != budget._image_key(str(process / "shot.png"))

        budget.record_embed("shot.png", task_id="sess-media")
        assert ("", session_key) in budget._repeat_counts or budget._count_key("shot.png", "sess-media") in budget._repeat_counts
    finally:
        _clear_session()
        with budget._repeat_lock:
            budget._repeat_counts.clear()
