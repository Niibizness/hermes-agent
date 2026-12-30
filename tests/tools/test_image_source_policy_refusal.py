"""Media path resolution falls back when a refusal scope makes policy unreadable.

A gateway/multiplexed profile whose terminal policy cannot be read gets a
TerminalPolicyRefusal scope; terminal_env() then raises TerminalPolicyUnavailable.
Resolving a media path never touches the terminal, so it must not crash the tool call.
"""

import asyncio
from pathlib import Path

import pytest

from terminal_backends.terminal_scope import (
    TerminalPolicyRefusal,
    reset_terminal_scope,
    set_terminal_scope,
)
from tools import vision_tools_history_budget as budget
from tools.image_source import (
    ResolveContext,
    SourceNotFound,
    anchor_local_media_path,
    resolve_image_source,
)


def test_media_paths_fall_back_under_refusal_scope():
    token = set_terminal_scope(TerminalPolicyRefusal("unreadable terminal policy"))
    try:
        anchored = anchor_local_media_path("pic.png")
        assert anchored == Path("pic.png")

        assert budget._image_key("pic.png") == "file:" + str(Path("pic.png").resolve())

        with pytest.raises(SourceNotFound):
            asyncio.run(resolve_image_source("pic.png", ResolveContext()))
    finally:
        reset_terminal_scope(token)
