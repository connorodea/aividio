"""Tests for Celery queue isolation, bounded JobDeferred retries, and poison-pill DLQ quarantine."""

from __future__ import annotations

import re
import types
import uuid
from datetime import timedelta
from pathlib import Path

import celery.exceptions
import pytest
from sqlalchemy import update

from video_studio import jobs, worker
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, session_scope, utcnow

ROOT = Path(__file__).resolve().parents[1]


class _FakeTask:
    def __init__(self, retries: int = 0, max_retries: int = 3) -> None:
        self.request = types.SimpleNamespace(retries=retries)
        self.max_retries = max_retries
        self.retry_calls: list[dict] = []

    def retry(self, exc=None, countdown=None, max_retries=None, **_kwargs):
        self.retry_calls.append({"exc": exc, "countdown": countdown, "max_retries": max_retries})
        raise celery.exceptions.Retry() from exc


def _raw_generate():
    fn = worker.generate.__wrapped__
    return getattr(fn, "__func__", fn)


def _mem_to_mib(raw: str) -> int:
    value = raw.strip().lower()
    if value.endswith("g"):
        return int(float(value[:-1]) * 1024)
    if value.endswith("m"):
        return int(float(value[:-1]))
    raise ValueError(f"unexpected memory size: {raw!r}")


# --------------------------------------------------------------------- queue routing & compose


def test_celery_task_routes_isolate_render_fast_and_publish_queues():
    routes = worker.celery_app.conf.task_routes
    assert routes == {
        "video_studio.generate": {"queue": "render"},
        "video_studio.agent_*": {"queue": "fast"},
        "video_studio.publish_due": {"queue": "publish"},
    }
    router = worker.celery_app.amqp.router
    assert router.route({}, "video_studio.generate")["queue"].name == "render"
    assert router.route({}, "video_studio.agent_occurrence")["queue"].name == "fast"
    assert router.route({}, "video_studio.agent_outcome")["queue"].name == "fast"
    assert router.route({}, "video_studio.publish_due")["queue"].name == "publish"


def test_compose_worker_commands_and_prod_ram_budget_are_consistent():
    prod = (ROOT / "deploy" / "server" / "compose.prod.yaml").read_text()
    assert '"-Q"' in prod
    assert '"render"' in prod
    assert '"fast,publish"' in prod
    assert "worker-fast:" in prod

    # Verify the sum of default app container mem_limits stays strictly under the 8 GB (8192 MiB) HetznerVS budget.
    limits = []
    for match in re.finditer(r"mem_limit:\s*(?:\$\{[^:}]+:-([^}]+)\}|([^\s#]+))", prod):
        raw = match.group(1) or match.group(2)
        limits.append(_mem_to_mib(raw))
    assert len(limits) == 6  # postgres, redis, api, worker, worker-fast, web
    assert sum(limits) <= 8192
    assert sum(limits) == 7340  # matches original 3500m worker budget split cleanly into 3000m + 500m

    dev = (ROOT / "compose.yaml").read_text()
    assert '"render,fast,publish"' in dev


def test_celery_eager_mode_still_executes_generate_inline(monkeypatch):
    seen: list[uuid.UUID] = []

    def fake_execute(job_id, _settings, _providers, final_attempt):
        seen.append(job_id)
        return JobStatus.SUCCEEDED

    monkeypatch.setattr(worker, "execute", fake_execute)
    monkeypatch.setattr(worker.celery_app.conf, "task_always_eager", True)
    job_id = uuid.uuid4()
    res = worker.generate.delay(str(job_id))
    assert res.get() == JobStatus.SUCCEEDED.value
    assert seen == [job_id]


# --------------------------------------------------------------------- bounded JobDeferred retries


def test_job_deferred_uses_bounded_max_retries_never_none(monkeypatch):
    monkeypatch.setenv("VS_JOB_DEFER_MAX_SECONDS", "120")
    get_settings.cache_clear()

    def deferred(_jid, _settings, _providers, final_attempt):
        raise jobs.JobDeferred(str(_jid), deferred_seconds=20.0)

    monkeypatch.setattr(worker, "execute", deferred)
    task = _FakeTask(retries=1, max_retries=3)
    with pytest.raises(celery.exceptions.Retry):
        _raw_generate()(task, str(uuid.uuid4()))

    (call,) = task.retry_calls
    assert call["countdown"] == worker.JOB_DEFER_COUNTDOWN_S
    assert call["max_retries"] == 6  # 120 / 20
    assert call["max_retries"] is not None


def test_job_deferred_fails_cleanly_once_retry_cap_or_age_exceeded(monkeypatch):
    monkeypatch.setenv("VS_JOB_DEFER_MAX_SECONDS", "60")
    get_settings.cache_clear()
    failed_calls: list[tuple[uuid.UUID, float | None, int | None]] = []

    def fake_fail_deferred(jid, *, waited_seconds=None, max_seconds=None):
        failed_calls.append((jid, waited_seconds, max_seconds))
        return JobStatus.FAILED

    monkeypatch.setattr(worker, "fail_deferred", fake_fail_deferred)

    # Case 1: Celery retry counter reaches max_defer_retries (60 / 20 = 3)
    job_a = uuid.uuid4()
    monkeypatch.setattr(worker, "execute", lambda *_a, **_kw: (_ for _ in ()).throw(jobs.JobDeferred(str(job_a))))
    task_a = _FakeTask(retries=3, max_retries=3)
    assert _raw_generate()(task_a, str(job_a)) == JobStatus.FAILED.value
    assert task_a.retry_calls == []
    assert failed_calls[-1] == (job_a, 60.0, 60)

    # Case 2: Wall-clock deferred_seconds already exceeds limit even on low retry count
    job_b = uuid.uuid4()
    monkeypatch.setattr(
        worker,
        "execute",
        lambda *_a, **_kw: (_ for _ in ()).throw(jobs.JobDeferred(str(job_b), deferred_seconds=95.0)),
    )
    task_b = _FakeTask(retries=0, max_retries=3)
    assert _raw_generate()(task_b, str(job_b)) == JobStatus.FAILED.value
    assert task_b.retry_calls == []
    assert failed_calls[-1] == (job_b, 95.0, 60)


def test_settings_default_job_defer_max_seconds():
    assert Settings().job_defer_max_seconds == 3600


# --------------------------------------------------------------------- DB integration: deferral + DLQ quarantine + API


def _insert_job(tenant_id: str, **kwargs) -> uuid.UUID:
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic=kwargs.pop("topic", "test topic"), **kwargs)
        db.add(job)
        db.flush()
        return job.id


@pytest.mark.db
def test_claim_fails_deferred_job_cleanly_after_max_defer_window(make_tenant, monkeypatch):
    monkeypatch.setenv("VS_JOB_DEFER_MAX_SECONDS", "60")
    get_settings.cache_clear()

    tid, _ = make_tenant("defer-timeout", plan="free")
    _insert_job(tid, status=JobStatus.RUNNING, started_at=utcnow(), heartbeat_at=utcnow())
    waiting_id = _insert_job(tid, status=JobStatus.QUEUED)

    # First claim defers and records _deferred_since without failing.
    with pytest.raises(jobs.JobDeferred) as exc_info:
        jobs.claim(waiting_id)
    assert exc_info.value.deferred_seconds is not None
    assert exc_info.value.deferred_seconds < 60

    with session_scope() as db:
        row = db.get(Job, waiting_id)
        assert row.status == JobStatus.QUEUED
        assert row.options is not None and jobs.DEFERRED_SINCE_KEY in row.options
        # Simulate that the job has been deferred for 90 seconds (past the 60s cap).
        opts = dict(row.options)
        opts[jobs.DEFERRED_SINCE_KEY] = (utcnow() - timedelta(seconds=90)).isoformat()
        row.options = opts

    # Next claim/execute fails cleanly with structured timeout/starvation reason instead of retrying.
    status = jobs.execute(waiting_id, get_settings(), None, final_attempt=False)
    assert status == JobStatus.FAILED
    with session_scope() as db:
        row = db.get(Job, waiting_id)
        assert row.status == JobStatus.FAILED
        assert row.finished_at is not None
        assert row.detail == jobs.DEFER_TIMEOUT_DETAIL
        assert jobs.DEFER_TIMEOUT_ERROR in (row.error or "")
        meta = (row.options or {}).get(jobs.DEFERRAL_TIMEOUT_KEY)
        assert meta is not None
        assert meta["code"] == "job_defer_timeout"
        assert meta["reason"] == "concurrency_starvation"
        assert meta["max_seconds"] == 60
        assert meta["waited_seconds"] >= 90


@pytest.mark.db
def test_reap_stale_and_redelivered_claim_quarantine_poison_pill_jobs(make_tenant):
    limit = jobs.max_attempts()
    tid, _ = make_tenant("dlq-quarantine", plan="business")
    old = utcnow() - timedelta(minutes=10)

    # Path A: stale running job reaped at attempt limit.
    reaped_id = _insert_job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old, attempts=limit)
    assert reaped_id not in set(jobs.reap_stale())
    with session_scope() as db:
        row = db.get(Job, reaped_id)
        assert row.status == JobStatus.FAILED
        assert row.error == jobs.WORKER_LOST_ERROR
        assert jobs.is_quarantined(row) is True
        info = jobs.quarantine_info(row)
        assert info is not None
        assert info["quarantined"] is True
        assert info["reason"] == "worker_lost"
        assert info["attempts"] == limit
        assert info["requeued_count"] == 0
        assert info["quarantined_at"]

    # Path B: redelivered broker message claimed at attempt limit.
    redelivered_id = _insert_job(tid, status=JobStatus.RUNNING, started_at=old, heartbeat_at=old, attempts=limit)
    assert jobs.claim(redelivered_id) is None
    with session_scope() as db:
        row = db.get(Job, redelivered_id)
        assert row.status == JobStatus.FAILED
        assert jobs.is_quarantined(row) is True
        assert jobs.quarantine_info(row)["reason"] == "worker_lost"


@pytest.mark.db
def test_dlq_api_inspect_requeue_metrics_and_tenant_isolation(client, make_tenant, monkeypatch):
    limit = jobs.max_attempts()
    tid_a, headers_a = make_tenant("dlq-a", plan="business")
    tid_b, headers_b = make_tenant("dlq-b", plan="business")
    old = utcnow() - timedelta(minutes=10)

    poison_id = _insert_job(
        tid_a,
        topic="poison pill video",
        status=JobStatus.RUNNING,
        started_at=old,
        heartbeat_at=old,
        attempts=limit,
    )
    normal_failed_id = _insert_job(
        tid_a,
        topic="normal failed video",
        status=JobStatus.FAILED,
        error="provider error",
        finished_at=utcnow(),
    )
    other_poison_id = _insert_job(
        tid_b,
        topic="tenant b poison",
        status=JobStatus.RUNNING,
        started_at=old,
        heartbeat_at=old,
        attempts=limit,
    )
    jobs.reap_stale()

    # Tenant A sees only its own quarantined job in GET /v1/jobs/dead-letter.
    res = client.get("/v1/jobs/dead-letter", headers=headers_a)
    assert res.status_code == 200
    body = res.json()
    assert [j["id"] for j in body] == [str(poison_id)]
    assert body[0]["quarantined"] is True
    assert body[0]["quarantine"]["reason"] == "worker_lost"

    # GET /v1/jobs?quarantined=true|false filters properly.
    q_true = client.get("/v1/jobs?quarantined=true", headers=headers_a)
    assert q_true.status_code == 200
    assert [j["id"] for j in q_true.json()] == [str(poison_id)]
    q_false = client.get("/v1/jobs?quarantined=false", headers=headers_a)
    assert q_false.status_code == 200
    assert [j["id"] for j in q_false.json()] == [str(normal_failed_id)]

    # Inspect owned quarantined job -> 200; non-quarantined -> 404; cross-tenant -> 404.
    assert client.get(f"/v1/jobs/dead-letter/{poison_id}", headers=headers_a).status_code == 200
    assert client.get(f"/v1/jobs/dead-letter/{normal_failed_id}", headers=headers_a).status_code == 404
    assert client.get(f"/v1/jobs/dead-letter/{other_poison_id}", headers=headers_a).status_code == 404

    # Metrics exposes video_studio_jobs_quarantined >= 2.
    monkeypatch.setenv("VS_METRICS_TOKEN", "dlq-metrics-token")
    get_settings.cache_clear()
    metrics = client.get("/metrics", headers={"Authorization": "Bearer dlq-metrics-token"})
    assert metrics.status_code == 200
    match = re.search(r"^video_studio_jobs_quarantined (\d+)$", metrics.text, re.M)
    assert match is not None and int(match.group(1)) >= 2

    # Cross-tenant requeue -> 404; non-quarantined requeue -> 409.
    assert client.post(f"/v1/jobs/{other_poison_id}/requeue", headers=headers_a).status_code == 404
    assert client.post(f"/v1/jobs/{normal_failed_id}/requeue", headers=headers_a).status_code == 409

    # If broker enqueue fails, job stays quarantined and API answers 503.
    monkeypatch.setattr(worker, "enqueue", lambda _jid: (_ for _ in ()).throw(RuntimeError("redis down")))
    failed_requeue = client.post(f"/v1/jobs/{poison_id}/requeue", headers=headers_a)
    assert failed_requeue.status_code == 503
    assert client.get(f"/v1/jobs/dead-letter/{poison_id}", headers=headers_a).status_code == 200

    # Successful requeue resets attempts, clears quarantine, enqueues job, and records reason + count.
    enqueued: list[uuid.UUID] = []
    monkeypatch.setattr(worker, "enqueue", enqueued.append)
    ok = client.post(
        f"/v1/jobs/{poison_id}/requeue",
        json={"reason": "raised worker mem_limit"},
        headers=headers_a,
    )
    assert ok.status_code == 202
    requeued = ok.json()
    assert requeued["id"] == str(poison_id)
    assert requeued["status"] == "queued"
    assert requeued["attempts"] == 0
    assert requeued["error"] is None
    assert requeued["quarantined"] is False
    assert requeued["quarantine"]["requeued_count"] == 1
    assert requeued["quarantine"]["requeue_reason"] == "raised worker mem_limit"
    assert enqueued == [poison_id]

    # No longer in dead-letter list; second requeue returns 409.
    assert client.get("/v1/jobs/dead-letter", headers=headers_a).json() == []
    assert client.post(f"/v1/jobs/{poison_id}/requeue", headers=headers_a).status_code == 409

    # Purged quarantined job cannot be requeued (409).
    with session_scope() as db:
        db.execute(update(Job).where(Job.id == other_poison_id).values(purged_at=utcnow()))
    assert client.post(f"/v1/jobs/{other_poison_id}/requeue", headers=headers_b).status_code == 409
