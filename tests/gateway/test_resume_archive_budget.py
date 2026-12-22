"""Resume keeps live rows even when older archived rows no longer fit."""

from gateway import session_local_recovery as recovery


def test_truncation_skips_older_archive_cost_but_keeps_interleaved_live_rows(monkeypatch):
    class OlderContent:
        def __str__(self):
            raise AssertionError("priced an archive row after truncation")

    monkeypatch.setattr(recovery, "RESUME_HISTORY_BYTES", 100)
    live = [{"_row_id": 1}, {"_row_id": 4}]
    newest = {"_row_id": 5}
    display = [live[0], {"_row_id": 2, "content": OlderContent()},
               {"_row_id": 3, "content": "x" * 100}, live[1], newest]
    assert recovery._fit_archive(live, display) == ([*live, newest], True)
