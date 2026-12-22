"""Tool result volume includes multibyte text and fractional KiB."""

import json

from evals.toolperf_abeval.ab_eval import score_run


def test_score_run_counts_utf8_bytes_before_rounding(tmp_path):
    trace = tmp_path / "trace.jsonl"
    end = {"kind": "scope", "category": "tool", "scope_category": "end"}
    payloads = ["雪" * 1024, "🚀", {"label": "é"}]
    trace.write_text("\n".join(json.dumps({**end, "data": data}) for data in payloads), encoding="utf-8")
    scores = score_run(trace)
    assert scores is not None
    expected = 3 * 1024 + 4 + len('{"label": "é"}'.encode("utf-8"))
    assert scores["result_bytes"] == expected
    assert scores["kb"] == expected / 1024
