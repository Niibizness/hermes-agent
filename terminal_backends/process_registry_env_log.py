"""Incremental sandbox log reads for ProcessRegistry's non-local poller."""

import re
import shlex
import time
from collections.abc import Iterator
from typing import Any, NamedTuple

_HEADER = re.compile(r"([0-9]{1,20}) ([0-9]{1,20}) (?:(run|more)|exit:([0-9]{0,9}))")
_PAGE_BYTES = 64 * 1024


class LogDelta(NamedTuple):
    """One parsed ``log_delta_command`` reply. ``exit_code`` is ``None`` while the
    process runs; once it has exited it is the recorded code, or -1 when the
    wrapper recorded none."""
    size: int
    offset: int
    exit_code: int | None
    delta: str
    more: bool = False


def log_delta_command(quoted_log_path: str, offset: int, quoted_pid_path: str, quoted_exit_path: str) -> str:
    """Shell command that reads only the log bytes written since ``offset``
    (``cat``-ing the whole file every poll re-sends all output over docker/SSH)
    and reports the process status in the same exec (sandboxes rate-limit exec
    starts, so one poll must cost one).

    Prints one header line ``"<size> <offset> <status>"`` then the bytes in
    [offset, size). The status is ``run`` while ``kill -0`` on the pid file
    succeeds, else ``exit:<code>`` (``exit:`` with no digits when the exit file
    is missing or unreadable). It sits in the header line, ahead of the delta, so
    log content cannot forge it.

    The status is taken BEFORE the size: the wrapper shell writes the exit file
    only after the command it wraps has returned, so once the wrapper is gone its
    output is in the log. A full page with unread bytes reports ``more`` instead
    of the status so even an exited process drains through the final byte.
    The size is read before the tail and the tail cut at that same size, so a
    growing file never sends a byte twice; a file that shrank was rotated or
    truncated, so the offset drops to 0 and the reader starts over.

    Except on the final page after exit, the window end is pulled back to a UTF-8 character
    boundary (the backend decodes each ``execute()`` result on its own, so a
    straddling multibyte char would become U+FFFD and break watch patterns at the
    seam): up to 3 trailing continuation bytes are held for the next poll and the
    header reports the trimmed size. After an exit no poll follows, so nothing is
    held back and a truncated trailing sequence is delivered (decoded as U+FFFD)."""
    return (
        f'if kill -0 "$(cat {quoted_pid_path} 2>/dev/null)" 2>/dev/null; then T=run; '
        f"else T=\"exit:$(cat {quoted_exit_path} 2>/dev/null | tr -dc '0-9')\"; fi; "
        f"O={offset}; "
        f"S=$({{ wc -c < {quoted_log_path}; }} 2>/dev/null | tr -dc '0-9'); "
        f"S=${{S:-0}}; "
        f'if [ "$S" -lt "$O" ]; then O=0; fi; '
        f'if [ "$S" -gt $((O+{_PAGE_BYTES})) ]; then S=$((O+{_PAGE_BYTES})); T=more; fi; '
        f'case "$T" in exit:*) ;; *) '
        # Scan back up to 3 continuation bytes (octal 200-277) to the lead byte; if
        # the lead's declared length (3xx=2, 34x-35x=3, 36x-37x=4) exceeds the bytes
        # present, trim to before it. Complete sequences and ASCII tails untouched.
        f'N=0; P=$S; while [ "$P" -gt "$O" ] && [ "$N" -lt 3 ]; do '
        f"B=$(tail -c +$P {quoted_log_path} 2>/dev/null | head -c 1 | od -An -to1 | tr -dc '0-9'); "
        f'case "$B" in 2[0-7][0-7]) P=$((P-1)); N=$((N+1));; *) break;; esac; done; '
        f'if [ "$N" -gt 0 ] || [ "$P" -eq "$S" ]; then '
        f"B=$(tail -c +$P {quoted_log_path} 2>/dev/null | head -c 1 | od -An -to1 | tr -dc '0-9'); "
        f'case "$B" in 3[0-3][0-7]) L=2;; 3[4-5][0-7]) L=3;; 3[6-7][0-7]) L=4;; *) L=1;; esac; '
        f'if [ "$L" -gt $((N+1)) ]; then S=$((P-1)); fi; fi; '
        f"esac; "
        f'echo "$S $O $T"; '
        f'if [ "$S" -gt "$O" ]; then '
        f"tail -c +$((O+1)) {quoted_log_path} 2>/dev/null | head -c $((S-O)); fi"
    )


def parse_log_delta_reply(raw: str) -> LogDelta | None:
    """Parse a ``log_delta_command`` reply. ``None`` when it has no usable header
    (command failed, shell missing a tool): the caller drops that reply rather
    than act on a half-read value."""
    header, _, delta = raw.partition("\n")
    # ASCII digits only (``\d`` and ``str.isdigit`` accept other scripts), bounded
    # so ``int()`` cannot hit the interpreter's digit limit on a mangled reply.
    match = _HEADER.fullmatch(header.strip())
    if match is None:
        return None
    size, offset, status, code = match.groups()
    exit_code = None if status else int(code) if code else -1
    return LogDelta(int(size), int(offset), exit_code, delta, status == "more")


def fallback_exit_code(env: Any, quoted_pid_path: str, quoted_exit_path: str) -> int | None:
    """Separate liveness and exit-code reads for a reply the combined command
    could not deliver, so a backend that mangles it still sees the exit.
    ``None`` while the process looks alive, else the recorded code (-1 if none)."""
    check = env.execute(
        f"kill -0 \"$(cat {quoted_pid_path} 2>/dev/null)\" 2>/dev/null; echo $?", cwd="/", timeout=5)
    check_output = check.get("output", "").strip()
    if not check_output or check_output.splitlines()[-1].strip() == "0":
        return None
    exit_str = env.execute(f"cat {quoted_exit_path} 2>/dev/null", cwd="/", timeout=5).get("output", "").strip()
    try:
        return int(exit_str.splitlines()[-1].strip())
    except (ValueError, IndexError):
        return -1


def poll_log_pages(session: Any, env: Any, log_path: str, pid_path: str, exit_path: str) -> Iterator[LogDelta]:
    """Drain a burst immediately. A failed read backs off without forgetting promised bytes."""
    log, pid, status = map(shlex.quote, (log_path, pid_path, exit_path))
    offset = 0
    draining = immediate = False
    failed_since = None
    while not session.exited:
        if not immediate:
            time.sleep(2)
        immediate = False
        result = env.execute(log_delta_command(log, offset, pid, status), cwd="/", timeout=10)
        if unreachable_tick(env, result, session):
            continue
        reply = parse_log_delta_reply(result.get("output", ""))
        if reply is None:
            if draining:
                # Liveness can establish exit, but cannot supply the unread tail.
                if failed_since is None:
                    failed_since = time.monotonic()
                elif time.monotonic() - failed_since >= UNREACHABLE_GIVE_UP_S:
                    raise ConnectionError("could not drain the sandbox log")
                continue
            reply = LogDelta(offset, offset, fallback_exit_code(env, pid, status), "")
        yield reply
        failed_since = None
        offset = reply.size
        draining = immediate = reply.more


# How long a background command's polls may fail to reach it (the user's computer: app restarting, connection
# blip, a grant being re-asked) before it is reported lost.
UNREACHABLE_GIVE_UP_S = 120.0
_unreachable_since: dict[str, float] = {}


def unreachable_tick(env: Any, result: dict, session: Any) -> bool:
    """True when this poll never reached the process: the backend says the command did not run
    (``DeviceEnvironment.not_run``), which is no exit. Once that persists past ``UNREACHABLE_GIVE_UP_S`` it is
    written to the process's output and raised, so the poller reports the process lost."""
    not_run = getattr(env, "not_run", None)
    if not_run is None or not not_run(result):
        _unreachable_since.pop(session.id, None)
        return False
    since = _unreachable_since.setdefault(session.id, time.monotonic())
    if time.monotonic() - since < UNREACHABLE_GIVE_UP_S:
        return True
    _unreachable_since.pop(session.id, None)
    note = f"\n[the user's computer is not reachable: {str(result.get('output') or '').strip()}]\n"
    with session._lock:
        session._append_locked(note)
    raise ConnectionError("the user's computer is not reachable")
