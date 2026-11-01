import uuid
from datetime import timedelta

import pytest

from video_studio.db import Job, JobStatus, session_scope, utcnow
from video_studio.jobs import JobDeferred, claim, reap_stale, requeue_lost

pytestmark = pytest.mark.db


def _job(tenant_id, **kw):
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic="t", **kw)
        db.add(job)
        db.flush()
        return job.id


def test_reaper_requeues_only_stale_running_jobs(make_tenant):
    tid, _ = make_tenant("reaper", plan="business")
    old = utcnow() - timedelta(minutes=10)
    stale = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old)
    legacy = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=None)
    fresh = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=utcnow())
    done = _job(tid, status=JobStatus.SUCCEEDED, started_at=old, heartbeat_at=old)
    reaped = set(reap_stale())
    assert {stale, legacy} <= reaped and fresh not in reaped and done not in reaped
    with session_scope() as db:
        assert db.get(Job, stale).status == JobStatus.QUEUED
        assert db.get(Job, fresh).status == JobStatus.RUNNING
    assert stale not in set(reap_stale())  # a second pass does not touch it again


def test_claim_respects_a_live_worker(make_tenant):
    tid, _ = make_tenant("claim-guard", plan="business")
    live = _job(tid, status=JobStatus.RUNNING, started_at=utcnow(), heartbeat_at=utcnow())
    assert claim(live) is None
    old = utcnow() - timedelta(minutes=10)
    dead = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old)
    claimed = claim(dead)
    assert claimed is not None and claimed.status == JobStatus.RUNNING and claimed.attempts == 1


def test_a_queued_job_with_a_lost_message_is_sent_again_once_per_window(make_tenant):
    tid, _ = make_tenant("lost-queued", plan="business")
    lost = _job(tid, status=JobStatus.QUEUED, created_at=utcnow() - timedelta(hours=2))
    fresh = _job(tid, status=JobStatus.QUEUED)
    finished = _job(tid, status=JobStatus.SUCCEEDED, created_at=utcnow() - timedelta(hours=2))

    sent = set(requeue_lost())

    assert lost in sent and fresh not in sent and finished not in sent
    with session_scope() as db:
        assert db.get(Job, lost).status == JobStatus.QUEUED  # still waiting for a worker, nothing is spent
        assert db.get(Job, lost).attempts == 0
    assert lost not in set(requeue_lost())  # the next pass does not send a second message


def test_a_job_deferred_at_the_concurrency_limit_is_not_treated_as_lost(make_tenant):
    tid, _ = make_tenant("lost-deferred", plan="free")
    _job(tid, status=JobStatus.RUNNING, started_at=utcnow(), heartbeat_at=utcnow())
    deferred = _job(tid, status=JobStatus.QUEUED, created_at=utcnow() - timedelta(hours=2))

    with pytest.raises(JobDeferred):
        claim(deferred)  # the task retries every 20 s, so its message is alive

    assert deferred not in set(requeue_lost())


def test_a_job_reaped_from_running_is_not_sent_twice_in_one_pass(make_tenant):
    tid, _ = make_tenant("lost-reaped", plan="business")
    old = utcnow() - timedelta(hours=1)
    stale = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old, created_at=old)

    assert stale in set(reap_stale())
    assert stale not in set(requeue_lost())


def test_two_messages_for_one_lost_job_run_it_once(make_tenant):
    tid, _ = make_tenant("lost-duplicate", plan="business")
    job_id = _job(tid, status=JobStatus.QUEUED, created_at=utcnow() - timedelta(hours=2))

    assert job_id in set(requeue_lost())
    first = claim(job_id)
    second = claim(job_id)  # the original message turned up after all

    assert first is not None and first.attempts == 1
    assert second is None
