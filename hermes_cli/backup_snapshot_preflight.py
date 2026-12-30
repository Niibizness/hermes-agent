"""Whole-profile preflight checks for quick snapshot restores."""

import logging

logger = logging.getLogger(__name__)


def snapshot_epochs_restorable(files, entry_paths, restore_destination_epoch) -> bool:
    """False (logged) when any listed ``state.db`` destination cannot prove its runtime epoch."""
    for rel in files:
        entry = entry_paths(rel)
        if entry and entry[0].exists() and "state.db" in (entry[1].name, entry[1].resolve().name):
            try:
                restore_destination_epoch(entry[1])
            except OSError as exc:
                logger.error("%s", exc)
                return False
    return True


def snapshot_db_sources_present(files, entry_paths, sqlite_sidecar_suffixes) -> bool:
    """False (logged) when any database the manifest declares is missing, blocked or corrupt."""
    from hermes_cli.backup_integrity import verify_sqlite_integrity

    for rel in files:
        if rel.endswith(sqlite_sidecar_suffixes):
            continue
        entry = entry_paths(rel)
        is_db = str(rel).endswith(".db") or (
            entry is not None and "state.db" in (entry[1].name, entry[1].resolve().name)
        )
        if not is_db:
            continue
        if entry is None:
            logger.error("Manifest database path blocked: %s", rel)
            return False
        src, _dst = entry
        if not src.is_file():
            logger.error("Snapshot database listed in manifest is missing: %s", src)
            return False
        check = verify_sqlite_integrity(src)
        if check.get("valid") is not True:
            logger.error("Snapshot database listed in manifest is not restorable: %s (%s)",
                         src, check.get("message"))
            return False
    return True
