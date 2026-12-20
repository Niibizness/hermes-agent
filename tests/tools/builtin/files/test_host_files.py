"""Host file safety, page snapshots and task-relative search roots."""

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_backends.local import LocalEnvironment
from tests.waiting import wait_until
from tools.builtin.files import state
from tools.builtin.files import tracking as file_tools_read_tracking
from tools.builtin.files.models import SearchResult
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.state import FileLedger, Refusal, Version, get_ledger
from tools.builtin.files.tool import read_file_tool, search_tool, write_file_tool
from tools.terminal_tool import clear_session_cwd, record_session_cwd


@pytest.mark.parametrize("race", ["sharing", "changed"])
def test_unverifiable_overwrite_is_refused(tmp_path, monkeypatch, race):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    target = tmp_path / "shared.txt"
    target.write_bytes(b"unseen")
    digest = file_tools_read_tracking.hashlib.file_digest

    def interrupted(stream, algorithm):
        if race == "sharing":
            raise PermissionError("sharing violation")
        result = digest(stream, algorithm)
        target.write_bytes(b"concurrent edit")
        return result

    monkeypatch.setattr(file_tools_read_tracking.hashlib, "file_digest", interrupted)
    result = json.loads(write_file_tool(str(target), "replacement", task_id="race"))
    assert result.get("stale_write_blocked"), result
    assert target.read_bytes() == (b"unseen" if race == "sharing" else b"concurrent edit")


@pytest.mark.platforms("windows")
def test_host_case_aliases_share_locks_views_and_claims(tmp_path):
    ledger = FileLedger()
    path = str(tmp_path / "Mixed.txt")
    alias = path.swapcase()
    version = Version("v1")
    ledger.saw("parent", path, version, complete=True)
    assert ledger.has_complete_view("parent", alias, version)
    ledger.wrote("child", alias, version)
    verdict = ledger.decide("parent", path, version, whole_file=True)
    assert verdict and verdict[0] is Refusal.SIBLING_WROTE
    assert len(state.lock_targets([path, alias])) == 1
    with ledger.lock(path):
        entered = threading.Event()

        def acquire_alias():
            with ledger.lock(alias):
                entered.set()

        waiter = threading.Thread(target=acquire_alias, daemon=True)
        waiter.start()
        wait_until(lambda: entered.is_set() or 2 in ledger._path_lock_users.values(),
                   timeout=5, what="alias lock attempt")
        assert not entered.is_set()
    waiter.join(timeout=5)
    assert entered.is_set()
    ledger.saw("remote", "/work/Mixed", version, complete=True)
    assert ledger.view_of("remote", "/work/mixed") is None


def test_shell_write_rejects_directory_without_depositing_temp_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "0")
    destination = tmp_path / "folder"
    destination.mkdir()
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)))
    result = ops._atomic_write("folder", "do not deposit")
    assert result.exit_code and "directory" in result.stdout, result
    assert not list(destination.iterdir())
    assert not list(tmp_path.glob(".hermes-tmp.*"))


@pytest.mark.platforms("windows")
def test_native_pages_hash_once_per_page_and_detect_same_size_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1")
    path = tmp_path / "pages.txt"
    path.write_bytes(b"one\r\ntwo\r\n")
    original = path.stat()
    hashed = 0

    class CountingDigest:
        def __init__(self):
            self.digest_impl = file_tools_read_tracking.hashlib.sha256()

        def update(self, chunk):
            nonlocal hashed
            hashed += len(chunk)
            self.digest_impl.update(chunk)

        def digest(self):
            return self.digest_impl.digest()

    with monkeypatch.context() as mp:
        mp.setattr("tools.builtin.files.operations.hashlib", SimpleNamespace(sha256=CountingDigest))
        mp.setattr("tools.builtin.files.tool._file_version", lambda *a, **k: pytest.fail("second hash pass"))
        for offset, line in enumerate(("one", "two"), 1):
            spelling = str(path if offset == 1 else path.with_name("PAGES.txt"))
            page = json.loads(read_file_tool(spelling, task_id="pages", offset=offset, limit=1))
            assert page["content"] == f"{offset}|{line}", page
            assert 0 < hashed <= offset * original.st_size
    view = get_ledger().view_of("pages", str(path))
    assert view and view.complete
    path.write_bytes(b"new\r\ntwo\r\n")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    result = json.loads(write_file_tool(str(path), "replacement", task_id="pages"))
    assert result.get("stale_write_blocked"), result


@pytest.mark.parametrize("host", [True, False])
def test_search_and_hidden_probe_use_the_same_task_root(tmp_path, monkeypatch, host):
    monkeypatch.setenv("TERMINAL_ENV", "local" if host else "docker")
    ops = ShellFileOperations(SimpleNamespace(cwd="/child", uses_host_filesystem=host))
    monkeypatch.setattr("tools.builtin.files.tool._get_file_ops", lambda task_id: ops)
    roots = []

    def search(**kwargs):
        roots.append(kwargs["path"])
        return SearchResult()

    monkeypatch.setattr(ops, "search", search)
    monkeypatch.setattr(ops, "hidden_match_counts", lambda pattern, path, glob: roots.append(path))
    record_session_cwd("parent-search", str(tmp_path) if host else "/parent")
    try:
        result = json.loads(search_tool("needle", path="src", task_id="parent-search"))
        assert not result.get("error"), result
        assert roots == [str(tmp_path.resolve() / "src") if host else "src"] * 2
    finally:
        clear_session_cwd("parent-search")


@pytest.mark.parametrize("query", ["src, tests", "src tests", "src, unit tests", "missing"])
def test_search_fallback_only_splits_the_callers_input(tmp_path, monkeypatch, query):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    parent, child = tmp_path / "parent workspace", tmp_path / "child"
    for base in (parent, child):
        for root in ("src", "tests", "unit tests"):
            directory = base / root
            directory.mkdir(parents=True)
            (directory / f"{base.name}-{root}.txt").write_bytes(b"needle\n")
    # Splitting the absolute path at the workspace space would search this directory.
    unrelated = child / "workspace" / "missing"
    unrelated.mkdir(parents=True)
    (unrelated / "unrelated.txt").write_bytes(b"needle\n")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(child)))
    monkeypatch.setattr("tools.builtin.files.tool._get_file_ops", lambda task_id: ops)
    record_session_cwd("multi-search", str(parent))
    try:
        result = json.loads(search_tool("needle", path=query, output_mode="count", task_id="multi-search"))
    finally:
        clear_session_cwd("multi-search")
    if query == "missing":
        assert result.get("error", "").startswith("Path not found:"), result
    else:
        assert not result.get("error"), result
        second = "unit tests" if "unit" in query else "tests"
        assert sorted(Path(p).name for p in result["counts"]) == [
            "parent workspace-src.txt", f"parent workspace-{second}.txt"], result
