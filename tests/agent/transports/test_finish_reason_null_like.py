"""Wire-string null-like finish reasons ("null", "none") mean "no finish reason yet", not a
terminal completion: service them as absent so a clean-EOF truncated stream is not repaired and
executed as if the provider had finished."""

import pytest

from agent.message_sanitization import normalize_finish_reason


@pytest.mark.parametrize("raw", ["null", "NULL", " None ", "\tnull\n", "none"])
def test_null_like_finish_reason_strings_mean_absent(raw):
    assert normalize_finish_reason(raw) is None
