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


def _crash_until_capped(job_id, limit: int) -> None:
    """Simulate a worker that is killed mid-job (OOM): claim, heartbeat goes stale, reaper re-queues, repeat."""
    from sqlalchemy import update

    for _ in range(limit + 2):
        if claim(job_id) is None:
            return
        with session_scope() as db:
            db.execute(update(Job).where(Job.id == job_id).values(heartbeat_at=utcnow() - timedelta(minutes=10)))
        reap_stale()


def test_a_job_that_keeps_killing_its_worker_fails_at_the_attempt_limit(make_tenant):
    from video_studio.config import get_settings
    from video_studio.jobs import WORKER_LOST_ERROR

    limit = get_settings().max_retries + 1
    tid, _ = make_tenant("crash-loop", plan="business")
    job_id = _job(tid, status=JobStatus.QUEUED)

    _crash_until_capped(job_id, limit)

    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.status == JobStatus.FAILED
        assert job.error == WORKER_LOST_ERROR
        assert job.finished_at is not None
        assert job.attempts == limit
    assert claim(job_id) is None
    assert job_id not in set(reap_stale())
    assert job_id not in set(requeue_lost())


def test_a_stale_job_under_the_attempt_limit_is_still_requeued(make_tenant):
    from video_studio.config import get_settings

    limit = get_settings().max_retries + 1
    tid, _ = make_tenant("crash-under", plan="business")
    old = utcnow() - timedelta(minutes=10)
    under = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old, attempts=limit - 1)

    assert under in set(reap_stale())
    with session_scope() as db:
        assert db.get(Job, under).status == JobStatus.QUEUED
    claimed = claim(under)  # the last allowed attempt still runs
    assert claimed is not None and claimed.attempts == limit


def test_a_redelivered_message_for_a_capped_stale_job_fails_it(make_tenant):
    """task_reject_on_worker_lost redelivers the message after a crash; claim() must not run it a fifth time."""
    from video_studio.config import get_settings
    from video_studio.jobs import WORKER_LOST_ERROR

    limit = get_settings().max_retries + 1
    tid, _ = make_tenant("crash-redeliver", plan="business")
    old = utcnow() - timedelta(minutes=10)
    capped = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old, attempts=limit)

    assert claim(capped) is None
    with session_scope() as db:
        job = db.get(Job, capped)
        assert (job.status, job.error, job.attempts) == (JobStatus.FAILED, WORKER_LOST_ERROR, limit)
        assert job.finished_at is not None


def test_the_reaper_fails_a_capped_stale_job_instead_of_requeueing_it(make_tenant):
    from video_studio.config import get_settings
    from video_studio.jobs import WORKER_LOST_ERROR

    limit = get_settings().max_retries + 1
    tid, _ = make_tenant("crash-reap", plan="business")
    old = utcnow() - timedelta(minutes=10)
    capped = _job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old, attempts=limit)

    assert capped not in set(reap_stale())  # not returned, so periodic_pass sends no new message
    with session_scope() as db:
        job = db.get(Job, capped)
        assert (job.status, job.error) == (JobStatus.FAILED, WORKER_LOST_ERROR)
        assert job.finished_at is not None
