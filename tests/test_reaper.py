import uuid
from datetime import timedelta

import pytest

from video_studio.db import Job, JobStatus, session_scope, utcnow
from video_studio.jobs import claim, reap_stale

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
