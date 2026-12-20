"""Guards on the text ``process_manage`` write/submit/close send to a background process's stdin.

A background shell or interpreter runs its stdin as commands or code, so that text passes:

* the command guards, judged per finished line (``write "rm -rf "`` then ``submit "/"`` is judged as
  ``rm -rf /``). A fragment with no line end yet gets only the floors (hardline, ``approvals.deny``), which
  never prompt, so a split command raises one prompt, when its line is finished;
* on a PTY, the line the terminal will actually run: backspace / DEL / Ctrl-U / Ctrl-C are applied before the
  check (the bytes as written are judged too), and for a shell or interpreter any other control key or escape
  sequence (readline cursor moves, kill/yank, history recall, Ctrl-W, whose word differs between readline and
  the kernel) is refused, because it would edit the line after it was checked;
* for a shell, an interpreter or a remote session (by the process's command line), a one-time approval per
  process (:func:`approval.gate.check_process_stdin_guard`): code such as ``shutil.rmtree(...)`` in a
  Python REPL, or a ``python3`` started from a background shell, is beyond what a command scan can read.

Known limits: a program that is none of those (an editor or pager with a shell escape, a TUI) keeps raw
keys, so only its finished lines are scanned; Tab completion on a PTY can still extend a word after the check.
"""

import re
import threading
from dataclasses import dataclass, field

from approval.gate import check_dangerous_command, check_preconfirmed_command_guards, check_process_stdin_guard
from tools.terminal_tool import _docker_has_host_access, _get_approval_callback, _get_env_config

_PENDING_LINE_CAP = 65536

# Programs whose stdin is read line by line as commands or code: shells, language REPLs, database shells,
# remote and container shells. Matched against every word of the process's command line.
_LINE_RUNNERS = re.compile(
    r"(?:ba|da|z|k|c|tc|fi|a|y|mk|r)?sh|pwsh|powershell|cmd|nu|xonsh|elvish|busybox"
    r"|python[\d.]*w?|py|pypy[\d.]*|ipython[\d.]*|bpython|node(?:js)?|deno|bun|perl[\d.]*|ruby[\d.]*|irb|pry"
    r"|php[\d.]*|lua(?:jit)?[\d.]*|tclsh[\d.]*|wish|r|rscript|julia|ghci|scala|amm|clojure|clj|lein|erl|iex"
    r"|racket|guile|sbcl|clisp|ocaml|utop|swift|jshell|groovysh|kotlinc|osascript|gdb|lldb|expect"
    r"|sqlite3?|psql|mysql|mariadb|mongosh|mongo|redis-cli|cqlsh|duckdb|clickhouse-client"
    r"|ssh|mosh|telnet|su|nc|ncat|netcat|socat|wsl")
# Programs that can run commands from what they read but take raw keys (editors, pagers, multiplexers,
# container front ends): they get the one-time approval, not the control-key refusal.
_KEY_RUNNERS = re.compile(
    r"vim?|nvim|emacs|less|more|most|man|ftp|sftp|tmux|screen|docker|podman|kubectl|lxc|nsenter|chroot|sudo|doas")
_WORD_SPLIT = re.compile(r"[\s;&|()`$<>{}'\"=]+")
_EXE_SUFFIX = re.compile(r"\.(?:exe|cmd|bat|com|ps1)$")

# PTY keys applied before the check (the edit the terminal makes), and line ends.
_ERASE_CHAR = "\b\x7f"
_KILL_LINE = "\x15\x03"   # Ctrl-U, and Ctrl-C (abandons the line)
_LINE_ENDS = "\r\n"
_PASS_CONTROLS = "\t" + _LINE_ENDS + _ERASE_CHAR + _KILL_LINE + "\x04"


def runner_kind(command: str) -> str | None:
    """``"line"`` for a shell/REPL/remote session, ``"keys"`` for a raw-key program that can still run
    commands, else None. Any word of the command line counts (``cd x && python3``, ``docker exec -it c bash``)."""
    kind = None
    for word in _WORD_SPLIT.split(command or ""):
        name = _EXE_SUFFIX.sub("", re.split(r"[\\/]", word)[-1].lower())
        if not name:
            continue
        if _LINE_RUNNERS.fullmatch(name):
            return "line"
        if _KEY_RUNNERS.fullmatch(name):
            kind = "keys"
    return kind


def _apply_pty_edits(text: str, *, backspace_erases: bool = True) -> tuple[str, str | None]:
    """The text a PTY line editor ends up with, and the first control key it cannot model (None when
    every key was applied). Ctrl-D on an empty line is EOF; on a non-empty line it edits it.
    ``backspace_erases=False`` is the kernel's canonical reader with default settings (no readline):
    DEL erases, Ctrl-U and Ctrl-C kill the line, and Ctrl-H is plain data."""
    out: list[str] = []
    for ch in text:
        line_empty = not out or out[-1] in _LINE_ENDS
        if ch == "\b" and not backspace_erases:
            out.append(ch)
        elif ch in _ERASE_CHAR:
            if not line_empty:
                out.pop()
        elif ch in _KILL_LINE:
            while out and out[-1] not in _LINE_ENDS:
                out.pop()
        elif ch == "\x04":
            if not line_empty:
                return "", ch
        elif (ch < " " and ch not in _PASS_CONTROLS) or "\x7f" <= ch <= "\x9f":
            return "", ch
        else:
            out.append(ch)
    return "".join(out), None


@dataclass
class _StdinState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: str = ""          # raw text written since the last line end
    approved: bool = False     # the one-time process approval was given


_states: dict[str, _StdinState] = {}
_states_lock = threading.Lock()


def _state(session_id: str) -> _StdinState:
    with _states_lock:
        return _states.setdefault(session_id, _StdinState())


def forget(session_id: str) -> None:
    """Drop a session's buffered line and approval (its stdin was closed or the process killed)."""
    with _states_lock:
        _states.pop(session_id, None)


def _refusal(approval: dict) -> dict:
    body = {key: value for key, value in approval.items() if key != "approved"}
    body.setdefault("status", "blocked")
    body["error"] = approval.get("message") or f"Input denied: {approval.get('description', 'flagged')}"
    return body


def _control_refusal(char: str) -> dict:
    return {"status": "blocked", "error": (
        f"Input refused: control key {char!r} edits a shell or interpreter's line after it is checked. "
        "Send whole lines as plain text (backspace, Ctrl-U and Ctrl-C are accepted; Ctrl-D only on "
        "an empty line).")}


def _verdict(text: str, *, finished: bool) -> dict:
    config = _get_env_config()
    host = _docker_has_host_access(config)
    if finished:
        return check_dangerous_command(text, config["env_type"], approval_callback=_get_approval_callback(),
                                       has_host_access=host)
    return check_preconfirmed_command_guards(text, config["env_type"], has_host_access=host)


def _check(session, state: _StdinState, action: str, data: str) -> tuple[dict | None, str]:
    """``(refusal or None, pending line after the send)``."""
    pty = getattr(session, "_pty", None) is not None
    kind = runner_kind(getattr(session, "command", "") or "")
    if action == "submit":
        data += "\n"
    if action == "close":
        # A pipe's EOF runs an unterminated last line; a PTY's EOF may flush it to the reader.
        data = "\n" if state.pending.strip() else ""
    text = state.pending + data
    # Every reading of the bytes is judged: readline's and the kernel's (``rm -rf / \bx`` is ``rm -rf /x`` to
    # readline but ``rm -rf /`` plus ``\bx`` to a canonical-mode sh). A pipe has no line editing.
    readings = [text]
    if pty:
        edited, bad = _apply_pty_edits(text)
        if bad is not None and kind == "line":
            return _control_refusal(bad), state.pending
        # A raw-key program's keys are not a line edit we can model: judge the text as written.
        if bad is None:
            readings = [edited, _apply_pty_edits(text, backspace_erases=False)[0]]
    judged: set[tuple[str, bool]] = set()
    for reading in readings:
        head, _sep, tail = reading.replace("\r", "\n").rpartition("\n")
        for part, finished in ((head, True), (tail, False)):
            if not part.strip() or (part, finished) in judged:
                continue
            judged.add((part, finished))
            if not (verdict := _verdict(part, finished=finished))["approved"]:
                return _refusal(verdict), state.pending
    # The raw bytes since the last line end: both readings are rebuilt from them on the next send.
    tail = text.replace("\r", "\n").rpartition("\n")[2]
    if kind and data.strip() and not state.approved:
        config = _get_env_config()
        verdict = check_process_stdin_guard(
            f"{getattr(session, 'id', '?')} ({(session.command or '')[:200]})", config["env_type"],
            has_host_access=_docker_has_host_access(config), approval_callback=_get_approval_callback())
        if not verdict["approved"]:
            return _refusal(verdict), state.pending
        state.approved = True
    return None, tail[-_PENDING_LINE_CAP:]


def guarded_send(session, session_id: str, action: str, data: str, send) -> dict:
    """Run the stdin guards for ``write``/``submit``/``close`` and, when they pass, ``send()`` — under the
    session's lock, so concurrent writes to one process cannot lose or reorder its buffered line."""
    if session is None:
        return send()
    state = _state(session_id)
    with state.lock:
        refusal, pending = _check(session, state, action, data)
        if refusal is not None:
            return refusal
        result = send()
        if isinstance(result, dict) and result.get("status") == "ok":
            state.pending = pending
    if action == "close":
        forget(session_id)
    return result
