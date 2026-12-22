"""Merging adjacent user turns must not mutate the input transcript dicts: a rejected
stale-generation sync returns the original history, which must stay untouched."""

from agent.micro_compaction import MicroCompactionMixin


class _Harness(MicroCompactionMixin):
    pass


def test_merge_adjacent_user_turns_does_not_mutate_input_dicts():
    first = {"role": "user", "content": "one", "_db_persisted": 7, "display_metadata": {"a": 1}}
    second = {"role": "user", "content": "two"}
    before = {"role": "user", "content": "one", "_db_persisted": 7, "display_metadata": {"a": 1}}

    mc = object.__new__(_Harness)
    out = mc._merge_adjacent_user_turns([first, second])

    assert out[0]["content"] == "one\n\ntwo"
    assert first == before  # original dict (shared with the live history) is untouched
    assert second == {"role": "user", "content": "two"}
