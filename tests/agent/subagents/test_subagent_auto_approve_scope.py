"""``delegation.subagent_auto_approve`` answers ordinary prompts, never the ones the gate keeps for a person."""

import pytest

from agent.subagents.config import _subagent_auto_approve
from approval.prompt import prompt_dangerous_approval


def test_ordinary_dangerous_prompt_is_auto_approved_once():
    assert prompt_dangerous_approval("rm -rf build", "recursive delete",
                                     approval_callback=_subagent_auto_approve) == "once"


@pytest.mark.parametrize("scope", [{"allow_session": False}, {"smart_denied": True}])
def test_human_only_prompt_is_refused(scope):
    # allow_session=False: a command the scanners could not read to the end, a manual-only class, a
    # protected-file write. smart_denied: overriding the guardian's DENY.
    assert prompt_dangerous_approval("osascript -e 'quit app \"Notes\"'", "manual-only",
                                     approval_callback=_subagent_auto_approve, **scope) == "deny"
