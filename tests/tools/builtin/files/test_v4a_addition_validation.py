"""Addition-only V4A hunks share their insertion with validation.

Validation simulates each addition-only insertion so a later hunk sees the post-insert
content, exactly as apply will: a whole patch is rejected before any file is touched when
the first insertion makes the second hunk's context hint ambiguous.
"""

from terminal_backends.local import LocalEnvironment
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.v4a import apply_v4a_operations, parse_v4a_patch


def _ops(tmp_path):
    return ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))


def test_addition_only_hunk_making_later_hint_ambiguous_rejects_whole_patch(tmp_path):
    victim = tmp_path / "a.txt"
    victim.write_text("delete me\n", encoding="utf-8")
    target = tmp_path / "b.txt"
    target.write_text("alpha\ntarget\nbeta\n", encoding="utf-8")
    patch = (
        "*** Begin Patch\n"
        f"*** Delete File: {victim}\n"
        f"*** Update File: {target}\n"
        "@@ alpha @@\n"
        "+target\n"
        "@@ target @@\n"
        "+inserted\n"
        "*** End Patch\n"
    )
    operations, error = parse_v4a_patch(patch)
    assert error is None

    result = apply_v4a_operations(operations, _ops(tmp_path))

    assert result.success is False
    assert "ambiguous" in (result.error or "")
    assert victim.read_text(encoding="utf-8") == "delete me\n"
    assert target.read_text(encoding="utf-8") == "alpha\ntarget\nbeta\n"


def test_later_hunk_validates_against_newly_inserted_text(tmp_path):
    target = tmp_path / "doc.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@ alpha @@\n"
        "+placeholder\n"
        "@@\n"
        "-placeholder\n"
        "+changed\n"
        "*** End Patch\n"
    )
    operations, error = parse_v4a_patch(patch)
    assert error is None

    result = apply_v4a_operations(operations, _ops(tmp_path))

    assert result.success is True, result.error
    assert target.read_text(encoding="utf-8") == "alpha\nchanged\nbeta\n"
