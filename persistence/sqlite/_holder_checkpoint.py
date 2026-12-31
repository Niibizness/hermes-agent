"""Off-writer PASSIVE WAL checkpoint maintenance for :class:`StoreHolder`.

A checkpoint is best-effort maintenance. Running it on the writer thread (and taking the
in-process writer mutex for it) charged its disk I/O to unrelated writers' lock patience.
Requests now wake one daemon worker that only runs when it can take the mutex without waiting;
if writers are busy the checkpoint is skipped and retried on the next request.
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger("hermes_state")


def try_wal_checkpoint(holder) -> None:
    """Best-effort PASSIVE WAL checkpoint; never raises. Skips while the writer mutex is held.

    PASSIVE never blocks writers; TRUNCATE corrupted B-trees on 65K+ page databases under
    exclusive-lock I/O pressure (issue #45383, see ``StoreHolder._try_wal_checkpoint``).
    """
    if holder._quarantine_reason() is not None:
        return
    if not holder._lock.acquire(blocking=False):
        logger.debug("WAL checkpoint (PASSIVE) skipped: the writer mutex stayed busy")
        return
    try:
        if holder._conn is None:
            return  # closed underneath the worker: nothing to checkpoint, nothing to re-guard
        from persistence.sqlite import _holder as holder_module
        if holder._wal_lock_guard:
            holder_module._lockguard.hold(holder.db_path, holder._wal_lock_guard)  # a -shm minted after open
        damage = holder_module._wal_header_damage(holder.db_path)
        if damage is not None:
            logger.warning("WAL checkpoint (PASSIVE) skipped for %s: %s", holder.db_path, damage)
            return
        result = holder._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if result and result[1] > 0:
            logger.debug("WAL checkpoint: %d/%d pages checkpointed", result[2], result[1])
    except Exception as exc:  # health: allow BLE001 -- a failed checkpoint is logged; the write has committed
        logger.warning("WAL checkpoint (PASSIVE) failed: %s", exc)
    finally:
        holder._lock.release()


def _checkpoint_worker(holder, wake: threading.Event) -> None:
    while True:
        wake.wait()
        if getattr(holder, "_checkpoint_stop", False):
            return
        wake.clear()
        try:
            holder._try_wal_checkpoint()
        except Exception:  # health: allow BLE001 -- maintenance worker must never die on a probe failure
            logger.debug("WAL checkpoint worker failed", exc_info=True)


def request_wal_checkpoint(holder) -> None:
    """Schedule one off-thread checkpoint attempt (single-flight daemon worker, never blocks)."""
    if getattr(holder, "read_only", False):
        return
    lock = getattr(holder, "_checkpoint_lock", None)
    if lock is None:
        return
    with lock:
        if getattr(holder, "_checkpoint_stop", False):
            return
        wake = holder._checkpoint_wake
        wake.set()
        thread = getattr(holder, "_checkpoint_thread", None)
        if thread is None or not thread.is_alive():
            thread = threading.Thread(  # health: allow HX012 -- maintenance worker reads no profile state
                target=_checkpoint_worker, args=(holder, wake), daemon=True, name="state-db-checkpoint"
            )
            holder._checkpoint_thread = thread
            thread.start()


def stop_wal_checkpoint(holder) -> None:
    """Wake and retire the checkpoint worker (called from ``StoreHolder.close``)."""
    lock = getattr(holder, "_checkpoint_lock", None)
    if lock is None:
        return
    with lock:
        holder._checkpoint_stop = True
        holder._checkpoint_wake.set()
