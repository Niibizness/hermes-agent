"""An in-process writer mutex held by slow (or trying) I/O must not pin unrelated threads.

A checkpoint is best-effort maintenance and a degraded read is a request thread's work: waiting
unbounded on ``StoreHolder._lock`` behind a writer stuck on a full disk kept both alive forever.
The checkpoint is skipped instead, and the read refuses with the transient ``StoreContention``
so the caller's retry policy can act on it.
"""

from __future__ import annotations

import threading
import time

import pytest

from persistence.core.errors import StoreContention
from persistence.sqlite import _holder as holder_module
from persistence.sqlite._holder import StoreHolder


@pytest.fixture()
def holder(tmp_path):
    store = StoreHolder(tmp_path / "state.db")
    try:
        yield store
    finally:
        store.close()


def test_checkpoint_is_skipped_instead_of_waiting_on_a_held_writer_mutex(holder, monkeypatch):
    monkeypatch.setattr(holder_module, "_CHECKPOINT_LOCK_TIMEOUT_S", 0.05)
    failures, done = [], threading.Event()

    def checkpoint():
        try:
            holder._try_wal_checkpoint()
        except BaseException as exc:  # never raises by contract
            failures.append(exc)
        finally:
            done.set()

    holder._lock.acquire()
    try:
        started = time.monotonic()
        worker = threading.Thread(target=checkpoint, name="checkpoint-probe", daemon=True)
        worker.start()
        assert done.wait(5), "the checkpoint blocked on the writer mutex"
        elapsed = time.monotonic() - started
    finally:
        holder._lock.release()

    assert failures == []
    assert elapsed < 2.0, f"the checkpoint waited {elapsed:.1f}s on a held writer mutex"


def test_read_degraded_to_the_writer_connection_refuses_contention(holder, monkeypatch):
    monkeypatch.setattr(holder_module, "_READ_WRITER_LOCK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(holder, "_checkout_read_conn", lambda: None)

    holder._lock.acquire()
    try:
        with pytest.raises(StoreContention):
            with holder._read_ctx() as conn:
                pytest.fail("a read entered the writer connection while its mutex was held")
    finally:
        holder._lock.release()

    # The mutex is free again, so the ordinary read path still works (the refusal is not sticky).
    with holder._read_ctx() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_periodic_checkpoint_does_not_run_on_the_writers_thread(holder):
    """The 50-write checkpoint request returns while the checkpoint worker is still busy."""
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_checkpoint():
        started.set()
        release.wait(10)
        finished.set()

    holder._try_wal_checkpoint = slow_checkpoint
    n = holder._CHECKPOINT_EVERY_N_WRITES

    for i in range(n):
        holder._execute_write(lambda conn, _i=i: conn.execute(
            "INSERT INTO sessions (id, source, started_at) VALUES (?, ?, ?)",
            (f"probe_{_i}", "test", 1.0)))
    assert started.wait(5), "off-thread checkpoint never started"
    assert not finished.is_set(), "the triggering write waited for the checkpoint to finish"
    release.set()
    assert finished.wait(5)


def test_checkpoint_worker_is_rearmed_after_close_and_auto_reopen(tmp_path):
    from persistence.sqlite._holder_checkpoint import request_wal_checkpoint
    holder = StoreHolder(tmp_path / "state.db")
    try:
        holder._execute_write(lambda conn: conn.execute(
            "INSERT INTO sessions (id, source, started_at) VALUES ('a', 'test', 1.0)"))
        holder.close()
        assert holder._checkpoint_stop is True
        # A closed handle can auto-reopen on the next write (append-message-after-close contract).
        holder._execute_write(lambda conn: conn.execute(
            "INSERT INTO sessions (id, source, started_at) VALUES ('b', 'test', 1.0)"))
        assert holder._checkpoint_stop is False
        request_wal_checkpoint(holder)
        thread = holder._checkpoint_thread
        assert thread is not None and thread.is_alive()
        holder.close()
        assert not thread.is_alive(), "close() did not deterministically retire the checkpoint worker"
    finally:
        try:
            holder.close()
        except Exception:
            pass


def test_checkpoint_worker_logs_probe_failures_at_warning(holder, caplog):
    from persistence.sqlite._holder_checkpoint import request_wal_checkpoint
    import logging
    from tests.waiting import wait_until

    def boom():
        raise RuntimeError("probe exploded")

    holder._try_wal_checkpoint = boom
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        request_wal_checkpoint(holder)
        wait_until(lambda: any("WAL checkpoint worker failed" in r.getMessage() for r in caplog.records),
                   timeout=5.0, what="the worker failure warning")
    holder.close()


def test_worker_checkpoint_runs_off_the_writer_mutex_via_dedicated_connection(holder, monkeypatch):
    from persistence.sqlite import _holder_checkpoint as checkpoint_module
    from persistence.sqlite._holder_checkpoint import request_wal_checkpoint

    ran = threading.Event()
    real = checkpoint_module._checkpoint_on_dedicated_conn

    def traced(h):
        try:
            real(h)
        finally:
            ran.set()

    monkeypatch.setattr(checkpoint_module, "_checkpoint_on_dedicated_conn", traced)
    holder._lock.acquire()
    try:
        request_wal_checkpoint(holder)
        assert ran.wait(5), "worker checkpoint did not run while the writer mutex was held"
    finally:
        holder._lock.release()
    holder.close()


def test_close_waits_for_a_slow_checkpoint_worker(tmp_path):
    """A >5 s checkpoint cannot leave a live worker touching the DB after close() returns."""
    from persistence.sqlite._holder_checkpoint import request_wal_checkpoint

    holder = StoreHolder(tmp_path / "state.db")
    started, release = threading.Event(), threading.Event()

    def slow_checkpoint():
        started.set()
        release.wait(15)

    holder._try_wal_checkpoint = slow_checkpoint
    request_wal_checkpoint(holder)
    thread = holder._checkpoint_thread
    try:
        assert thread is not None and started.wait(5), "the checkpoint worker never started"
        # Longer than the old bounded join timeout: close() must still retire the worker.
        timer = threading.Timer(5.4, release.set)
        timer.start()
        try:
            holder.close()
        finally:
            timer.cancel()
        assert not thread.is_alive(), "close() returned with the checkpoint worker still alive"
    finally:
        release.set()
        try:
            holder.close()
        except Exception:
            pass
