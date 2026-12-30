"""Background log polling for sandbox/remote process sessions."""

import logging
import shlex
import time

from terminal_backends.process_registry_env_log import (
    LOG_DELTA_WINDOW_BYTES,
    fallback_exit_code,
    log_delta_command,
    parse_log_delta_reply,
    unreachable_tick,
)

logger = logging.getLogger(__name__)


def run_env_poller_loop(registry, session, env, log_path: str, pid_path: str, exit_path: str) -> None:
    """Background thread: poll a sandbox log file for non-local backends.

    One ``execute()`` per tick, bounded to ``LOG_DELTA_WINDOW_BYTES`` of log output below the
    backend transport's output cap; the read also reports the process status (see
    ``log_delta_command``). Sandboxes rate-limit exec starts."""
    q = shlex.quote
    prev_output_bytes = 0  # byte offset already read from the log (bytes, not chars: the shell counts bytes)
    while not session.exited:
        time.sleep(2)
        try:
            result = env.execute(  # new bytes + status; absolute paths: "/" survives the job deleting its cwd
                log_delta_command(q(log_path), prev_output_bytes, q(pid_path), q(exit_path),
                                  max_bytes=LOG_DELTA_WINDOW_BYTES),
                cwd="/", timeout=10)
            if unreachable_tick(env, result, session):  # the poll never reached the process: not an exit
                continue
            reply = parse_log_delta_reply(result.get("output", ""))
            delta = reply.delta if reply else ""
            if reply:
                if reply.offset < prev_output_bytes:  # log rotated/truncated: what we hold no longer lines up
                    with session._lock:
                        if session.exited:
                            return
                        session.output_buffer = session.output_dropped = ""
                        session._scrubber.flush()  # with any value prefix held back from the old log
                # Advance only through bytes actually delivered: a transport that shortened
                # the delta leaves the rest to be fetched from the next offset.
                expected = max(0, reply.size - reply.offset)
                delivered = len(delta.encode("utf-8", errors="replace"))
                prev_output_bytes = reply.offset + delivered if delivered < expected else reply.size
            if delta:
                # A kill that landed after this fetch already published its output
                # snapshot: leave the output as the kill reported it (as the PTY reader does).
                with session._lock:
                    if session.exited:
                        return
                    session._append_locked(delta)
                registry._check_watch_patterns(session, delta)
                registry._emit_output(session, delta)

            # Unreadable reply: separate liveness and exit-code reads, as before the combined read.
            exit_code = reply.exit_code if reply else fallback_exit_code(env, q(pid_path), q(exit_path))
            if exit_code is not None:
                # A full window may be one of several: keep polling to drain the rest of the
                # log (and scan its watch patterns) before publishing the final result. A
                # window trimmed back to a UTF-8 boundary is up to 3 bytes shorter than the cap.
                if reply is not None and reply.size - reply.offset >= LOG_DELTA_WINDOW_BYTES - 3:
                    continue
                registry._finish_exited(session, exit_code)
                return
        except Exception:
            # Environment might be gone (sandbox reaped, etc.). A kill that already
            # settled the session keeps its result.
            logger.exception("Background log poll failed for session %s; marking it lost", session.id)
            registry._finish_exited(session, -1, reason="lost", source="backend_lost")
            return
