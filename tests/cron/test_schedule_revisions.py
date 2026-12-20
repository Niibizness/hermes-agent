"""Scheduler contracts across edits, imports and due scans."""

from datetime import timedelta

import pytest

from cron import jobs, occurrences
from cron.job_definition import import_job_definitions


@pytest.mark.parametrize("imported", [False, True])
def test_recurring_history_does_not_spend_new_oneshot(imported):
    job = jobs.create_job("poll", "every 15m")
    jobs.mark_job_run(job["id"], success=True)
    if imported:
        import_job_definitions({job["id"]: {
            "prompt": "poll", "schedule": "in 0m", "repeat": {"times": 1},
        }}, paused_reason="import")
    else:
        jobs.update_job(job["id"], {"schedule": "in 0m"})
    assert [j["id"] for j in jobs.get_due_jobs()] == [job["id"]]


@pytest.mark.parametrize("edit", [{"schedule": "every 1d"}, {"timezone": "Europe/Helsinki"}])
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
