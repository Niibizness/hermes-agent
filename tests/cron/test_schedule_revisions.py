"""Scheduler contracts across edits, imports and due scans."""

import json
from datetime import timedelta

import pytest

from cron import jobs, occurrences
from cron.job_definition import import_job_definitions
from tools.cronjob_tools import cronjob


@pytest.mark.parametrize("via", ["store", "import", "tool"])
def test_recurring_history_does_not_spend_new_oneshot(via):
    job = jobs.create_job("poll", "every 15m")
    jobs.mark_job_run(job["id"], success=True)
    if via == "tool":
        result = json.loads(cronjob("update", job_id=job["id"], schedule="in 0m", repeat=1))
        assert result["success"], result
    elif via == "import":
        import_job_definitions({job["id"]: {
            "prompt": "poll", "schedule": "in 0m", "repeat": {"times": 1},
        }}, paused_reason="import")
    else:
        jobs.update_job(job["id"], {"schedule": "in 0m"})
    assert [j["id"] for j in jobs.get_due_jobs()] == [job["id"]]
    assert jobs.get_due_jobs() == []


@pytest.mark.parametrize(("original", "resent"), [
    ("every 1h", "every 60m"),
    ("every monday 9am", "0 9 * * 1"),
])
def test_paused_prompt_edit_preserves_overdue_slot(original, resent):
    job = jobs.create_job("poll", original)
    jobs.pause_job(job["id"])
    overdue = (jobs._hermes_now() - timedelta(minutes=2)).isoformat()
    jobs.update_job(job["id"], {"next_run_at": overdue})
    jobs.update_job(job["id"], {"prompt": "new prompt", "schedule": resent})
    assert jobs.resume_job(job["id"])["next_run_at"] == overdue


@pytest.mark.parametrize("edit", [{"schedule": "every 1d"}, {"timezone": "Europe/Helsinki"},
                                  {"schedule": "every 1h", "timezone": "Europe/Helsinki"}])
def test_paused_edit_invalidates_old_overdue_slot(edit):
    job = jobs.create_job("poll", "every 1h")
    jobs.pause_job(job["id"])
    overdue = (jobs._hermes_now() - timedelta(minutes=2)).isoformat()
    jobs.update_job(job["id"], {"next_run_at": overdue})
    jobs.update_job(job["id"], dict(edit))
    assert jobs.resume_job(job["id"])["next_run_at"] != overdue
    assert jobs.get_due_jobs() == []


def test_zero_interval_rejected_and_legacy_job_quarantined():
    with pytest.raises(ValueError):
        jobs.create_job("poll", "every 0m")
    job = jobs.create_job("poll", "every 1m")
    job["schedule"]["minutes"] = 0
    job["next_run_at"] = jobs._hermes_now().isoformat()
    jobs.save_jobs([job])
    assert jobs.get_due_jobs() == []
    assert not jobs.get_job(job["id"])["enabled"]


def test_only_due_slots_consult_ledger_and_each_claim_is_saved(monkeypatch):
    seen = []
    monkeypatch.setattr(occurrences, "completed_occurrence",
                        lambda job, slot: seen.append(job["id"]) or False)
    jobs.create_job("later", "every 2d")
    ids = [jobs.create_job("now", "in 0m")["id"] for _ in range(3)]
    assert [j["id"] for j in jobs.get_due_jobs()] == ids
    assert seen == ids
    assert all(jobs.get_job(jid)["run_claim"] for jid in ids)


@pytest.mark.parametrize("retired_id", [123, "123"])
def test_retirement_only_removes_the_exhausted_record(retired_id):
    healthy = jobs.create_job("healthy", "in 0m")
    healthy["id"] = "123"
    exhausted = {**healthy, "id": retired_id, "prompt": "spent",
                 "repeat": {"times": 1, "completed": 1}}
    jobs.save_jobs([healthy, exhausted], replace=True)
    assert [job["prompt"] for job in jobs.get_due_jobs()] == ["healthy"]
    remaining = jobs.load_jobs()
    assert [job["prompt"] for job in remaining] == ["healthy"]
    assert remaining[0]["run_claim"]
