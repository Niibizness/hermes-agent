"""Retention pruning helpers for Hermes backup archives."""

import logging
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_INCOMPLETE_ZIP_SUFFIX = ".incomplete.zip"


def _newest_first(root: Path, keep_entry) -> list[Path]:
    """Entries of *root* passing ``keep_entry``, newest (by name) first; ``[]`` if *root* is missing."""
    if not root.exists():
        return []
    return sorted(filter(keep_entry, root.iterdir()), key=lambda p: p.name, reverse=True)


def _prune_oldest(newest_first: list[Path], keep: int, remove, what: str) -> int:
    """``remove(path)`` every entry past the first *keep*; return how many succeeded."""
    deleted = 0
    for p in newest_first[keep:]:
        try:
            remove(p)
            deleted += 1
        except OSError as exc:
            logger.warning("Failed to prune %s %s: %s", what, p.name, exc)
    return deleted


def _prune_prefixed_zips(
    backup_dir: Path, prefix: str, keep: int, what: str, *,
    name_matches: Optional[Callable[[str], bool]] = None,
    preserve: Optional[Path] = None,
) -> int:
    """Remove oldest ``<prefix>*.zip`` in *backup_dir* beyond *keep*; return count deleted.

    Only prefix-matched files are touched, so hand-made zips or other backup kinds survive.
    ``name_matches`` further narrows which same-prefix names count as retention candidates;
    ``preserve`` is never deleted and counts toward *keep* when it is a candidate.
    """
    def _is_candidate(p: Path) -> bool:
        return (p.is_file() and p.name.startswith(prefix) and p.suffix.lower() == ".zip"
                and not p.name.lower().endswith(_INCOMPLETE_ZIP_SUFFIX)
                and (name_matches is None or name_matches(p.name)))

    backups = _newest_first(backup_dir, _is_candidate)
    if preserve is not None:
        preserved = next((p for p in backups if p.name == preserve.name), None)
        if preserved is not None:
            backups = [p for p in backups if p != preserved]
            keep = max(keep - 1, 0)
    return _prune_oldest(backups, keep, Path.unlink, what)


def _prune_incomplete_zips(backup_dir: Path, prefix: str, what: str) -> int:
    """Keep only the newest ``<prefix>*.incomplete.zip`` salvage archive; return count deleted.

    Salvage archives never count toward normal retention, so repeated failing runs would
    otherwise pile up without bound.
    """
    salvage = _newest_first(backup_dir, lambda p: p.is_file() and p.name.startswith(prefix)
                            and p.name.lower().endswith(_INCOMPLETE_ZIP_SUFFIX))
    return _prune_oldest(salvage, 1, Path.unlink, f"incomplete {what}")
