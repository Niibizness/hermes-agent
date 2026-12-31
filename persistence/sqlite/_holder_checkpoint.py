"""Off-writer PASSIVE WAL checkpoint maintenance for :class:`StoreHolder`.

A checkpoint is best-effort maintenance. Running it on the writer thread (and taking the
in-process writer mutex for it) charged its disk I/O to unrelated writers' lock patience.
Requests now wake one daemon worker that never takes the writer mutex: the worker runs
``PRAGMA wal_checkpoint(PASSIVE)`` on a short-lived dedicated connection (so the shared writer
connection is never used concurrently), closes it, and retires deterministically on close.
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger("hermes_state")

# Set while the maintenance worker runs its checkpoint so ``try_wal_checkpoint`` knows it may use
# the off-writer dedicated connection rather than the shared writer connection.
_WORKER_CONTEXT = threading.local()


def _checkpoint_on_dedicated_conn(holder) -> None:
    """Run PASSIVE checkpoint on a dedicated connection without holding the writer mutex."""
    if holder._quarantine_reason() is not None:
        return
    if holder._conn is None:
        return  # closed underneath the worker: nothing to checkpoint, nothing to re-guard
    conn = None
    try:
        from persistence.sqlite import _holder as holder_module
        from persistence.sqlite._state.dbfile import _connect_tracked_db
        conn = _connect_tracked_db(str(holder.db_path), check_same_thread=False, timeout=1.0,
                                   isolation_level=None)
        # Let close() interrupt a long checkpoint instead of waiting on unbounded I/O.
        conn.set_progress_handler(
            lambda _steps: 1 if getattr(holder, "_checkpoint_stop", False) else 0, 1000)
        if holder._wal_lock_guard:
            holder_module._lockguard.hold(holder.db_path, holder._wal_lock_guard)
        damage = holder_module._wal_header_damage(holder.db_path)
        if damage is not None:
            logger.warning("WAL checkpoint (PASSIVE) skipped for %s: %s", holder.db_path, damage)
            return
        result = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if result and result[1] > 0:
            logger.debug("WAL checkpoint: %d/%d pages checkpointed", result[2], result[1])
    except Exception as exc:  # health: allow BLE001 -- a failed checkpoint is logged; the write has committed
        if getattr(holder, "_checkpoint_stop", False) and "interrupt" in str(exc).lower():
            logger.debug("WAL checkpoint (PASSIVE) interrupted by shutdown: %s", exc)
        else:
            logger.warning("WAL checkpoint (PASSIVE) failed: %s", exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:  # health: allow BLE001 -- best-effort close of a temporary connection
                logger.debug("WAL checkpoint connection close failed: %s", exc)


def try_wal_checkpoint(holder) -> None:
    """Best-effort PASSIVE WAL checkpoint; never raises.

    Direct callers (maintenance/tests) run on the writer connection under the writer mutex, as
    before. The maintenance worker uses a dedicated connection so the PRAGMA no longer holds
    the writer mutex while it copies WAL frames.

    PASSIVE never blocks writers; TRUNCATE corrupted B-trees on 65K+ page databases under
    exclusive-lock I/O pressure (issue #45383, see ``StoreHolder._try_wal_checkpoint``).
    """
    if getattr(_WORKER_CONTEXT, "holder", None) is holder:
        _checkpoint_on_dedicated_conn(holder)
        return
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
        wake.clear()
        if getattr(holder, "_checkpoint_stop", False):
            return
        _WORKER_CONTEXT.holder = holder
        try:
            holder._try_wal_checkpoint()
        except Exception:  # health: allow BLE001 -- maintenance worker must never die on a probe failure
            logger.warning("WAL checkpoint worker failed", exc_info=True)
        finally:
            _WORKER_CONTEXT.holder = None
        if getattr(holder, "_checkpoint_stop", False):
            return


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


def _join_checkpoint_worker(thread) -> None:
    """Block until the maintenance worker has exited.

    ``close()`` must not return while the worker can still use a connection or the WAL guard: a
    reachable worker is never detached at a fixed timeout. Callers hold no lock the worker needs
    while joining (the worker never takes ``_checkpoint_lock``), and a worker closing its own
    holder skips the join.
    """
    if thread is None or thread is threading.current_thread() or thread.ident is None:
        return
    thread.join()


def stop_wal_checkpoint(holder) -> None:
    """Wake and retire the checkpoint worker (called from ``StoreHolder.close``)."""
    lock = getattr(holder, "_checkpoint_lock", None)
    if lock is None:
        return
    with lock:
        holder._checkpoint_stop = True
        holder._checkpoint_wake.set()
        thread = getattr(holder, "_checkpoint_thread", None)
    _join_checkpoint_worker(thread)
    with lock:
        if thread is not None and (thread is threading.current_thread() or not thread.is_alive()) and \
                getattr(holder, "_checkpoint_thread", None) is thread:
            holder._checkpoint_thread = None


def reset_wal_checkpoint(holder) -> None:
    """Re-arm checkpoint maintenance when a closed holder is auto-reopened (or opened fresh)."""
    lock = getattr(holder, "_checkpoint_lock", None)
    if lock is None:
        return
    with lock:
        thread = getattr(holder, "_checkpoint_thread", None)
        stopping = getattr(holder, "_checkpoint_stop", False)
    if thread is not None and stopping:
        _join_checkpoint_worker(thread)  # a close() raced this reopen; let the old worker retire first
    with lock:
        thread = getattr(holder, "_checkpoint_thread", None)
        if thread is None or not thread.is_alive():
            holder._checkpoint_thread = None
            holder._checkpoint_stop = False
            holder._checkpoint_wake.clear()
