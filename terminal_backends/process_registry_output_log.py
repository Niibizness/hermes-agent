"""File-backed output for background processes a registered worker starts.

A managed worker is a per-turn interpreter. A stdout pipe whose read end that worker's reader
thread owns closes when the worker exits, so the child's next write raises SIGPIPE
(``broken_pipe``) and everything it printed is gone. Under a worker the child writes to a
profile-scoped log instead and its shell records the exit status beside it (the contract the
env-backend wrapper already uses), so whichever interpreter adopts the checkpoint entry next
(the session's next worker, the owner at startup) tails the same file and collects the exit.
"""
import codecs
from contextlib import contextmanager, suppress
import logging
import os
from pathlib import Path
import time
from typing import TYPE_CHECKING, Optional
from hermes_dir_acl import make_user_dir

from hermes_constants import get_hermes_home

logger = logging.getLogger("terminal_backends.process_registry")

_TAIL_SECONDS = 0.2
# After the process ended: an orphaned grandchild may keep appending; stop draining after this.
_FINAL_DRAIN_MAX_BYTES = 1 << 20


def output_dir() -> Path:
    return get_hermes_home() / "logs" / "process-output"


def worker_output_log(session_id: str) -> Optional[Path]:
    """The log a worker-spawned process writes to; None outside a registered worker."""
    from agent.runtime_session_store import is_worker_process
    if not is_worker_process():
        return None
    directory = output_dir()
    make_user_dir(directory, mode=0o700, parents=True, exist_ok=True)
    from terminal_backends.process_registry_results import RESULT_RETENTION_SECONDS
    # Only a recorded exit retires a log: a quiet process can run longer than the retention.
    cutoff = time.time() - RESULT_RETENTION_SECONDS
    for exited in directory.glob("proc_*.exit"):
        try:
            if exited.stat().st_mtime < cutoff:
                exited.with_suffix(".log").unlink(missing_ok=True)
                exited.unlink()
        except FileNotFoundError:
            continue  # another worker already swept it
        except OSError as exc:
            logger.debug("Deferring process log cleanup for %s: %s", exited, exc)
    return directory / f"{session_id}.log"


def adoptable_log(path) -> str:
    """A checkpointed log path, only when it names this profile's output directory."""
    log = Path(str(path or ""))
    return str(log) if path and log.parent == output_dir() and log.suffix == ".log" else ""


@contextmanager
def open_output_log(log: Path):
    """Close the parent's descriptor before removing a failed spawn's log on Windows."""
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    spawned = False
    try:
        yield fd
        spawned = True
    finally:
        os.close(fd)
        if not spawned:
            try:
                log.unlink(missing_ok=True)
            except OSError:
                retire_lost_log(log)


def _exit_path(log) -> Path:
    return Path(log).with_suffix(".exit")


def retire_lost_log(log) -> None:
    """A confirmed-dead shell can miss its EXIT trap. Start retention without
    inventing a status or overwriting a real one. An empty marker still reads as lost."""
    try:
        _exit_path(log).touch(exist_ok=False)
    except FileExistsError:
        return
    except OSError as exc:
        logger.debug("Could not mark lost process log %s for cleanup: %s", log, exc)


def record_exit_command(log: Path, command: str) -> str:
    """Prefix ``command`` so the shell writes its exit status beside the log: an interpreter
    that adopts the process after the spawner exited has no Popen to wait on."""
    import shlex
    target = shlex.quote(_exit_path(log).as_posix())
    return f"__hermes_exit_file={target}; trap 'printf \"%s\\n\" \"$?\" > \"$__hermes_exit_file\"' EXIT\n{command}"


def recorded_exit_code(log) -> Optional[int]:
    try:
        return int(_exit_path(log).read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError):
        return None


class ProcessOutputLogMixin:
    """Worker log tailing and shared reader finalization for ProcessRegistry."""

    if TYPE_CHECKING:
        def _finish_exited(self, session, exit_code, reason: str = "exited", source: str = "") -> bool: ...

    @staticmethod
    def _reader_finalizing(session) -> bool:
        """An observed exit cannot be consumed while the reader still owns the final drain."""
        reader = session._reader_thread
        return (session._reader_finish_requested.is_set() and not session._completion_event.is_set()
                and reader is not None and reader.is_alive())

    def _finish_reader(self, session, decoder, append, label, wait, exit_code) -> None:
        """Flush the decoder and reap the child. Closing stdout can precede exit by hours."""
        with suppress(Exception):
            tail = decoder.decode(b"", final=True)
            if tail:
                append(tail)
        try:
            wait()
        except Exception as e:
            # A PTY child reaped by isalive() already has its exitstatus; only an
            # unknown status must stay tracked for later reconciliation.
            if exit_code() is None:
                logger.warning("%s wait failed; leaving process tracked: %s", label, e, exc_info=True)
                return
            logger.warning("%s wait failed; recording known exit status: %s", label, e, exc_info=True)
        self._finish_exited(session, exit_code())

    def _log_reader_loop(self, session) -> None:
        """Tail ``session.output_log`` until its process ends. The spawner decides the exit from
        its Popen; an adopter (no Popen) from the recorded status, else ``lost`` (-1)."""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        proc = session.process
        # poll()/wait() reconcile asks this reader to finish instead of reading a pipe itself.
        session._reader_selectable = True

        head_noise = True

        def ingest(text: str) -> None:
            nonlocal head_noise
            if head_noise:  # ``bash -lic`` startup warnings, as the pipe reader strips them
                text = self._clean_shell_noise(text)
                head_noise = not text.strip()
            self._ingest_output(session, text)

        def running() -> bool:
            if session._reader_finish_requested.is_set():
                return False
            if proc is not None:
                return proc.poll() is None
            return self._detached_host_fate(session.pid, session.host_start_time) == "running"
        try:
            with open(session.output_log, "rb") as stream:
                while running():
                    if chunk := stream.read(65536):
                        if text := decoder.decode(chunk):
                            ingest(text)
                    else:
                        session._reader_finish_requested.wait(_TAIL_SECONDS)
                # Freeze EOF once. A late adopter needs the suffix, even if a
                # surviving descendant keeps appending after the shell exits.
                end = os.fstat(stream.fileno()).st_size
                if stream.tell() < end - _FINAL_DRAIN_MAX_BYTES:
                    stream.seek(end - _FINAL_DRAIN_MAX_BYTES)
                    decoder.reset()
                    session._watch_tail = ""
                while stream.tell() < end:
                    chunk = stream.read(min(65536, end - stream.tell()))
                    if not chunk:
                        break
                    if text := decoder.decode(chunk):
                        ingest(text)
        except OSError as exc:
            logger.warning("Process output log %s unreadable: %s", session.output_log, exc)
        if proc is not None:
            self._finish_reader(session, decoder, ingest, "Log", proc.wait, lambda: proc.returncode)
            return
        if tail := decoder.decode(b"", final=True):
            ingest(tail)
        code = recorded_exit_code(session.output_log)
        if code is None:
            # SIGKILL / exec past the trap: the spawner is gone and no status was recorded.
            if not running():
                retire_lost_log(session.output_log)
            self._finish_exited(session, -1, reason="lost", source="backend_lost")
        else:
            self._finish_exited(session, code)
