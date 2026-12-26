"""Checkpoint metadata for paths omitted by the file-size cap."""
from __future__ import annotations

import json
from typing import Optional

TAKEN_AT_TRAILER = "Hermes-Taken-At"
OVERSIZE_PATHS_TRAILER = "Hermes-Oversize-Paths"


def oversize_trailer_line(paths: list[str]) -> str:
    """Commit-body trailer line for the excluded paths, empty when there are none."""
    if not paths:
        return ""
    return f"{OVERSIZE_PATHS_TRAILER}: {json.dumps(sorted(set(paths)), ensure_ascii=True, separators=(',', ':'))}"


def parse_checkpoint_oversize_paths(message: str) -> Optional[set[str]]:
    """Paths recorded in the final generated metadata block; None when that block is unreadable."""
    marker = f"\n\n{TAKEN_AT_TRAILER}: "
    start = message.rfind(marker)
    if start < 0:
        return set()
    prefix = f"{OVERSIZE_PATHS_TRAILER}: "
    for line in message[start + 2:].splitlines():
        if not line.startswith(prefix):
            continue
        try:
            raw = json.loads(line[len(prefix):])
        except (TypeError, ValueError):
            return None
        if not isinstance(raw, list) or not all(isinstance(path, str) for path in raw):
            return None
        return set(raw)
    return set()
