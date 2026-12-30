"""Agent-write ledger storage for checkpoints."""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_LEDGERS_DIRNAME = "ledgers"
_LEDGER_MAX_ENTRIES = 2000
_LEDGER_MISSING = "missing"
_LEDGER_VALID = "valid"
_LEDGER_UNREADABLE = "unreadable"


def _ledger_path(store: Path, dir_hash: str) -> Path:
    return store / _LEDGERS_DIRNAME / f"{dir_hash}.json"


def _mark_ledger_unreadable(store: Path, dir_hash: str) -> None:
    """Remember that this project's ledger was unreadable, so deleting the file later cannot
    turn it into "no history" and silently re-enable a full-tree restore."""
    try:
        marker = _ledger_path(store, dir_hash).with_suffix(".unreadable")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("unreadable\n", encoding="utf-8")
    except OSError:
        logger.debug("Failed to record unreadable ledger marker for %s", dir_hash, exc_info=True)


def _clear_ledger_unreadable(store: Path, dir_hash: str) -> None:
    try:
        _ledger_path(store, dir_hash).with_suffix(".unreadable").unlink(missing_ok=True)
    except OSError:
        logger.debug("Failed to clear unreadable ledger marker for %s", dir_hash, exc_info=True)


def _load_ledger_state(store: Path, dir_hash: str) -> tuple[dict[str, dict], str]:
    """Load the ledger and classify it as missing, valid or unreadable."""
    try:
        raw = _ledger_path(store, dir_hash).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if _ledger_path(store, dir_hash).with_suffix(".unreadable").exists():
            return {}, _LEDGER_UNREADABLE
        return {}, _LEDGER_MISSING
    except (OSError, ValueError):
        _mark_ledger_unreadable(store, dir_hash)
        return {}, _LEDGER_UNREADABLE
    try:
        data = json.loads(raw)
    except ValueError:
        _mark_ledger_unreadable(store, dir_hash)
        return {}, _LEDGER_UNREADABLE
    if not isinstance(data, dict):
        _mark_ledger_unreadable(store, dir_hash)
        return {}, _LEDGER_UNREADABLE
    _clear_ledger_unreadable(store, dir_hash)
    return data, _LEDGER_VALID


def _load_ledger(store: Path, dir_hash: str) -> dict[str, dict]:
    """Load the agent-write ledger: {relpath: {"sha256": ..., "ts": ...}}.

    The ledger records the content hash of every file the last successful
    ``write_file`` / ``patch`` produced, so restores can tell "Hermes wrote
    this" apart from "the user hand-edited this afterwards".
    """
    return _load_ledger_state(store, dir_hash)[0]


def _save_ledger(store: Path, dir_hash: str, ledger: dict[str, dict]) -> None:
    """Persist the agent-write ledger, capped to the newest entries."""
    try:
        if len(ledger) > _LEDGER_MAX_ENTRIES:
            newest = sorted(
                ledger.items(),
                key=lambda kv: kv[1].get("ts", 0) if isinstance(kv[1], dict) else 0,
                reverse=True,
            )[:_LEDGER_MAX_ENTRIES]
            ledger = dict(newest)
        path = _ledger_path(store, dir_hash)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ledger), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("Failed to save agent-write ledger for %s", dir_hash, exc_info=True)
