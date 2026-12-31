"""Real history retention and failure propagation at the public pruning callers."""
from __future__ import annotations

import os

import pytest

import agent.checkpoints.manager as checkpoints
from agent.checkpoints import maintenance as checkpoint_maintenance
from hermes_constants import get_hermes_home


@pytest.fixture
def history(tmp_path, monkeypatch):
    base = get_hermes_home() / "checkpoints"
    project = min((tmp_path / name for name in ("project-a", "project-b")),
                  key=lambda path: checkpoints._project_hash(str(path)))
    project.mkdir()
    manager = checkpoints.CheckpointManager(enabled=True, max_total_size_mb=0)
    blob = project / "old.bin"
    blob.write_bytes(os.urandom(1_300_000))
    assert manager.ensure_checkpoint(str(project), "large-oldest")
    blob.unlink()
    for index in range(5):
        (project / "small.txt").write_text(str(index), encoding="utf-8")
        manager.new_turn()
        assert manager.ensure_checkpoint(str(project), f"small-{index}")
    return base, project, manager


def test_maintenance_size_cap_retains_every_snapshot_after_the_only_large_one(history):
    base, project, manager = history
    store = checkpoints._store_path(base)
    assert checkpoints._dir_size_bytes(store) > 1024 * 1024
    result = checkpoint_maintenance.prune_checkpoints(retention_days=0, checkpoint_base=base, max_total_size_mb=1)
    assert result["errors"] == 0
    assert [row["reason"] for row in manager.list_checkpoints(str(project))] == [f"small-{i}" for i in reversed(range(5))]
    assert checkpoints._dir_size_bytes(store) <= 1024 * 1024
    assert (project / "small.txt").read_text(encoding="utf-8") == "4"


def test_snapshot_over_cap_drops_one_round_and_leaves_the_gc_to_the_prune(history):
    """A checkpoint never waits on ``git gc``: over the cap it rewrites the ref once and marks
    the store gc-pending; the periodic prune reclaims the objects and clears the marker."""
    from agent.checkpoints.pruning import GC_PENDING_NAME

    base, project, manager = history
    store = checkpoints._store_path(base)
    manager.max_total_size_mb = 1
    gc_calls = []
    original = checkpoints._run_git

    def count_gc(args, *rest, **kwargs):
        if args[0] == "gc":
            gc_calls.append(args)
        return original(args, *rest, **kwargs)

    (project / "new.txt").write_text("new snapshot", encoding="utf-8")
    manager.new_turn()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(checkpoints, "_run_git", count_gc)
        assert manager.ensure_checkpoint(str(project), "newest")
    assert gc_calls == []
    assert (store / GC_PENDING_NAME).exists()
    assert [row["reason"] for row in manager.list_checkpoints(str(project))] == \
        ["newest"] + [f"small-{i}" for i in reversed(range(5))]
    # Objects are still in the pack until the prune runs.
    assert checkpoints._dir_size_bytes(store) > 1024 * 1024

    result = checkpoint_maintenance.prune_checkpoints(retention_days=0, checkpoint_base=base, max_total_size_mb=1)
    assert result["errors"] == 0
    assert not (store / GC_PENDING_NAME).exists()
    assert checkpoints._dir_size_bytes(store) <= 1024 * 1024
    assert (project / "small.txt").read_text(encoding="utf-8") == "4"


def test_takes_drop_no_second_round_before_the_prune_reclaims_the_first(history):
    """The objects of a deferred drop stay on disk, so every later take would still measure the
    store over the cap: judged on that, each take dropped another round until every project held
    a single snapshot, whatever ``max_snapshots`` said (#138039)."""
    base, project, manager = history
    store = checkpoints._store_path(base)
    manager.max_total_size_mb = 1
    for name in ("newest", "newer", "latest"):
        (project / f"{name}.txt").write_text(name, encoding="utf-8")
        manager.new_turn()
        assert manager.ensure_checkpoint(str(project), name)
    kept = ["latest", "newer", "newest"] + [f"small-{i}" for i in reversed(range(5))]
    assert [row["reason"] for row in manager.list_checkpoints(str(project))] == kept

    result = checkpoint_maintenance.prune_checkpoints(retention_days=0, checkpoint_base=base, max_total_size_mb=1)
    assert result["errors"] == 0
    assert checkpoints._dir_size_bytes(store) <= 1024 * 1024
    assert [row["reason"] for row in manager.list_checkpoints(str(project))] == kept


def test_reclaim_stops_before_touching_another_projects_history(history):
    base, first, manager = history
    # Real ref sorting chooses the first victim. Pick the other project so
    # this is a discriminating reclaim-before-next-project assertion.
    other = next(first.parent / name for name in ("project-a", "project-b") if first.name != name)
    other.mkdir()
    for index in range(3):
        (other / "small.txt").write_text(str(index), encoding="utf-8")
        manager.new_turn()
        assert manager.ensure_checkpoint(str(other), f"other-{index}")
    before = manager.list_checkpoints(str(other))
    result = checkpoint_maintenance.prune_checkpoints(retention_days=0, checkpoint_base=base, max_total_size_mb=1)
    assert result["errors"] == 0
    assert manager.list_checkpoints(str(other)) == before
    assert len(manager.list_checkpoints(str(first))) == 5


@pytest.mark.parametrize("failure", ["gc", "reflog", "for-each-ref", "rev-list", "log", "update-ref", "delete-ref"])
def test_maintenance_stops_on_failed_git_without_losing_a_second_snapshot(history, monkeypatch, failure):
    import json

    base, project, manager = history
    original = checkpoint_maintenance._run_git
    rewrites = []
    retention = 0
    if failure == "delete-ref":
        meta = checkpoints._project_meta_path(checkpoints._store_path(base), checkpoints._project_hash(str(project)))
        state = json.loads(meta.read_text(encoding="utf-8"))
        state["last_touch"] = 1
        meta.write_text(json.dumps(state), encoding="utf-8")
        retention = 1

    def fail_one(args, *rest, **kwargs):
        if args[0] == failure or (failure == "delete-ref" and args[:2] == ["update-ref", "-d"]):
            return False, "", "injected Git failure"
        result = original(args, *rest, **kwargs)
        if args[0] == "update-ref" and result[0]:
            rewrites.append(args)
        return result

    with monkeypatch.context() as patcher:
        patcher.setattr(checkpoint_maintenance, "_run_git", fail_one)
        result = checkpoint_maintenance.prune_checkpoints(retention_days=retention, checkpoint_base=base, max_total_size_mb=1)
    assert result["errors"] > 0
    assert len(rewrites) <= 1
    assert len(manager.list_checkpoints(str(project))) >= 5
    if failure == "delete-ref":
        assert meta.is_file()
        assert result["deleted_stale"] == 0


def test_snapshot_pruning_stops_at_a_failed_count_rewrite(history, monkeypatch, caplog):
    """A count trim that cannot rewrite its ref aborts the take-path pruning before the size
    round runs — never a partial history, never a second rewrite on top of a failed one."""
    _, project, manager = history
    manager.max_snapshots = 5
    manager.max_total_size_mb = 1
    (project / "later.txt").write_text("newest", encoding="utf-8")
    manager.new_turn()
    original = checkpoints._run_git
    changed_refs = []

    def refuse_rewrite(args, *rest, **kwargs):
        # The rewrite re-creates commits under their original dates; the snapshot's own
        # commit-tree carries no extra_env.
        if args[0] == "commit-tree" and kwargs.get("extra_env"):
            return False, "", "injected rewrite failure"
        result = original(args, *rest, **kwargs)
        if args[0] == "update-ref" and result[0]:
            changed_refs.append(args)
        return result

    monkeypatch.setattr(checkpoints, "_run_git", refuse_rewrite)
    assert manager.ensure_checkpoint(str(project), "latest")
    assert len(changed_refs) == 1  # The new checkpoint only; the trim failed before update-ref.
    assert "injected rewrite failure" in caplog.text
    store = checkpoints._store_path(get_hermes_home() / "checkpoints")
    ref = checkpoints._ref_name(checkpoints._project_hash(str(project)))
    ok, out, _ = original(["rev-list", "--count", ref], store, str(project))
    assert ok and int(out) == 7  # Nothing trimmed: the failed rewrite left history whole.


def test_restore_keeps_its_target_alive_while_taking_the_safety_snapshot(history):
    _, project, manager = history
    target = manager.list_checkpoints(str(project))[-1]["hash"]
    manager.max_snapshots = 1
    (project / "small.txt").write_text("changed before restore", encoding="utf-8")
    result = manager.restore(str(project), target)
    assert result["success"], result
    assert (project / "old.bin").stat().st_size == 1_300_000


import json
import subprocess
from pathlib import Path

from agent.checkpoints.manager import (
    CheckpointManager,
    _project_hash,
    _project_meta_path,
    _ref_name,
    _store_path,
)


@pytest.fixture()
def work_dir(tmp_path):
    d = tmp_path / "project"
    d.mkdir()
    (d / "main.py").write_text("print('hello')\n")
    (d / "README.md").write_text("# Project\n")
    return d


@pytest.fixture()
def checkpoint_base():
    """The active profile's checkpoint base (conftest isolates HERMES_HOME per test)."""
    return get_hermes_home() / "checkpoints"


@pytest.fixture()
def mgr(work_dir, checkpoint_base, monkeypatch):
    return CheckpointManager(enabled=True, max_snapshots=50)


def _tree(work_dir: Path) -> set[str]:
    return set(subprocess.run(
        ["git", f"--git-dir={_store_path()}", "ls-tree", "-r", "--name-only",
         _ref_name(_project_hash(str(work_dir)))],
        capture_output=True, text=True, check=True,
    ).stdout.split())


def _on_add(monkeypatch, effect):
    """Run ``effect`` once, just before the take's ``git add`` reads the worktree."""
    import agent.checkpoints.manager as cm

    real_git = cm._run_git
    fired = [False]

    def spy(args, *a, **kw):
        if args and args[0] == "add" and not fired[0]:
            fired[0] = True
            effect()
        return real_git(args, *a, **kw)

    monkeypatch.setattr(cm, "_run_git", spy)
    return fired


def _failing(monkeypatch, matches):
    """Make every git call whose argv ``matches`` fail as if it timed out."""
    import agent.checkpoints.manager as cm

    real = cm._run_git

    def spy(args, *a, **kw):
        if matches(list(args)):
            return False, "", "timed out"
        return real(args, *a, **kw)

    monkeypatch.setattr(cm, "_run_git", spy)


class TestTakeSizeRuleAndFailClosed:
    """Checkpoint exclusion and safe-restore protection share one on-disk size rule."""

    def test_encoded_file_under_cap_on_disk_round_trips_through_safe_restore(
        self, work_dir, checkpoint_base,
    ):
        # working-tree-encoding stores a 750 KiB Latin-1 file as a 1.5 MiB UTF-8 blob.
        mgr = CheckpointManager(enabled=True, max_snapshots=50, max_file_size_mb=1)
        wd = str(work_dir)
        (work_dir / ".gitattributes").write_text("*.txt working-tree-encoding=ISO-8859-1\n")
        data = work_dir / "data.txt"
        original = "é".encode("latin-1") * (750 * 1024)
        data.write_bytes(original)
        assert mgr.ensure_checkpoint(wd, "initial") is True
        mgr.new_turn()
        base = mgr.list_checkpoints(wd)[0]["hash"]
        assert "data.txt" in _tree(work_dir)

        data.write_bytes(b"agent edit\n")
        mgr.record_agent_write(str(data))
        result = mgr.restore(wd, base, safe=True)

        assert result["success"] is True
        assert data.read_bytes() == original
        assert "data.txt" in result["restored_files"]
        assert "data.txt" not in result.get("skipped_oversize", [])

    def test_first_checkpoint_is_skipped_when_its_only_file_grows_past_the_cap(
        self, tmp_path, checkpoint_base, monkeypatch,
    ):
        mgr = CheckpointManager(enabled=True, max_snapshots=50, max_file_size_mb=1)
        project = tmp_path / "fresh"
        project.mkdir()
        download = project / "download.bin"
        download.write_bytes(b"\0" * 1024)
        with monkeypatch.context() as m:
            fired = _on_add(m, lambda: download.write_bytes(b"\0" * (2 * 1024 * 1024)))
            assert mgr.ensure_checkpoint(str(project), "grew during add") is False
        assert fired[0]
        assert mgr.list_checkpoints(str(project)) == []

        download.write_bytes(b"done\n")
        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(project), "after it shrank") is True
        assert _tree(project) == {"download.bin"}

    def test_a_preflight_oversize_file_that_shrinks_before_add_keeps_its_stored_copy(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        # Base re-stats at drop time: a tracked file under the cap again keeps the
        # entry ``add`` left untouched, so safe restore still has a copy to revert to.
        mgr = CheckpointManager(enabled=True, max_snapshots=50, max_file_size_mb=1)
        wd = str(work_dir)
        report = work_dir / "report.txt"
        report.write_text("stored\n")
        assert mgr.ensure_checkpoint(wd, "initial") is True
        report.write_bytes(b"x" * (2 * 1024 * 1024))
        (work_dir / "main.py").write_text("print('edit')\n")
        _on_add(monkeypatch, lambda: report.write_text("rewritten\n"))

        mgr.new_turn()
        assert mgr.ensure_checkpoint(wd, "rewritten during add") is True
        assert "report.txt" in _tree(work_dir)

    def test_failed_post_add_diff_aborts_without_moving_the_ref(self, mgr, work_dir, monkeypatch):
        wd = str(work_dir)
        assert mgr.ensure_checkpoint(wd, "first") is True
        before = mgr.list_checkpoints(wd)
        _failing(monkeypatch, lambda argv: argv[0] == "diff-index")
        mgr.new_turn()
        (work_dir / "main.py").write_text("print('two')\n")
        assert mgr.ensure_checkpoint(wd, "diff failed") is False
        assert mgr.list_checkpoints(wd) == before

    def test_failed_first_take_listing_aborts(self, mgr, work_dir, monkeypatch):
        with monkeypatch.context() as m:
            # exactly the post-add listing, not the exclude or preflight listings
            _failing(m, lambda argv: argv in (["ls-files", "--cached", "-z"], ["ls-files", "--cached"]))
            assert mgr.ensure_checkpoint(str(work_dir), "listing failed") is False
        assert mgr.list_checkpoints(str(work_dir)) == []

    def test_unreadable_project_metadata_is_never_overwritten_with_cache_keys(
        self, mgr, work_dir, monkeypatch,
    ):
        import pathlib

        wd = str(work_dir)
        assert mgr.ensure_checkpoint(wd, "first") is True
        meta_path = _project_meta_path(_store_path(), _project_hash(wd))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert {"workdir", "workdir_parent_dev", "workdir_parent_ino"} <= meta.keys()

        real_read = pathlib.Path.read_text

        def flaky_read(self, *args, **kwargs):
            if self == meta_path:
                raise OSError(5, "Input/output error")
            return real_read(self, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(pathlib.Path, "read_text", flaky_read)
            mgr.new_turn()
            (work_dir / "main.py").write_text("print('two')\n")
            assert mgr.ensure_checkpoint(wd, "metadata unreadable") is True

        after = json.loads(meta_path.read_text(encoding="utf-8"))
        assert after["workdir"] == meta["workdir"]
        assert after["workdir_parent_dev"] == meta["workdir_parent_dev"]
        assert after["workdir_parent_ino"] == meta["workdir_parent_ino"]
