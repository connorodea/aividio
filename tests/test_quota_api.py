import uuid
from datetime import timedelta

import pytest

from video_studio.db import Job, JobStatus, create_tenant, session_scope, utcnow

pytestmark = pytest.mark.db


@pytest.fixture
def no_enqueue(monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


def test_free_plan_concurrency_limit(client, make_tenant, no_enqueue):
    _, h = make_tenant("free-conc", plan="free")
    assert client.post("/v1/jobs", json={"topic": "first job"}, headers=h).status_code == 202
    r = client.post("/v1/jobs", json={"topic": "second job"}, headers=h)
    assert r.status_code == 429
    assert r.json()["detail"] == "concurrency limit reached"
    assert r.headers["Retry-After"] == "30"


def test_concurrency_429_body_and_batches_queue_instead(client, make_tenant, no_enqueue):
    """docs/API.md "Concurrency limit": a single job is refused at the limit, a batch queues past it."""
    _, h = make_tenant("free-conc-doc", plan="free")
    assert client.post("/v1/jobs", json={"topic": "first job"}, headers=h).status_code == 202
    r = client.post("/v1/jobs", json={"topic": "second job"}, headers=h)
    assert r.status_code == 429
    assert r.json()["detail"] == "concurrency limit reached"
    assert r.json()["error"]["code"] == "concurrency_limit_reached"
    assert r.headers["Retry-After"] == "30"
    b = client.post("/v1/batches", json={"name": "past limit", "topics": ["second job", "third job"]}, headers=h)
    assert b.status_code == 202, b.text
    assert b.json()["counts"]["queued"] == 2
    over = client.post("/v1/batches", json={"name": "over cap", "topics": [f"topic {i}" for i in range(8)]}, headers=h)
    assert over.status_code == 429
    assert over.json()["detail"] == "too many queued jobs: 11 would exceed this plan's limit of 10"
    assert over.json()["error"]["code"] == "quota_exceeded"
    assert "Retry-After" not in over.headers


def test_cancelled_job_frees_the_slot(client, make_tenant, no_enqueue):
    _, h = make_tenant("free-cancel", plan="free")
    job = client.post("/v1/jobs", json={"topic": "first job"}, headers=h).json()
    client.post(f"/v1/jobs/{job['id']}/cancel", headers=h)
    assert client.post("/v1/jobs", json={"topic": "second job"}, headers=h).status_code == 202


def test_monthly_budget_exhausted(client, make_tenant, no_enqueue):
    tenant_id, h = make_tenant("free-budget", plan="free")
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(tenant_id),
                topic="old",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 299_001},
                finished_at=utcnow() - timedelta(minutes=1),
            )
        )
    r = client.post("/v1/jobs", json={"topic": "over budget"}, headers=h)
    assert r.status_code == 429
    assert r.json()["detail"] == "monthly render quota exceeded"
    assert int(r.headers["Retry-After"]) > 0


def test_usage_from_other_tenant_not_counted(client, make_tenant, no_enqueue):
    other_id, _ = make_tenant("heavy", plan="free")
    _, h = make_tenant("light", plan="free")
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(other_id),
                topic="big",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 900_000},
                finished_at=utcnow(),
            )
        )
    assert client.post("/v1/jobs", json={"topic": "mine"}, headers=h).status_code == 202


def test_business_plan_allows_parallel_jobs(client, make_tenant, no_enqueue):
    _, h = make_tenant("biz", plan="business")
    codes = [client.post("/v1/jobs", json={"topic": f"job {i}"}, headers=h).status_code for i in range(5)]
    assert codes == [202] * 5


def test_unknown_plan_rejected(database):
    with session_scope() as db, pytest.raises(ValueError, match="unknown plan"):
        create_tenant(db, "x", "platinum")


def test_template_validation_and_catalog(client, make_tenant, no_enqueue):
    _, h = make_tenant("tpl")
    assert client.post("/v1/jobs", json={"topic": "x y z", "template": "nope"}, headers=h).status_code == 422
    job = client.post("/v1/jobs", json={"topic": "karaoke topic", "template": "karaoke"}, headers=h).json()
    assert job["template"] == "karaoke"
    rows = client.get("/v1/templates", headers=h).json()
    ids = [t["id"] for t in rows]
    assert ids[0] == "bold"
    assert set(ids) == {"bold", "minimal", "karaoke", "calm", "vintage-film", "vhs", "cinematic"}
    # Effect templates use the same schema as the others; effect settings stay server-side.
    expected_keys = {
        "id",
        "name",
        "description",
        "caption_style",
        "voice",
        "origin",
        "preview_url",
        "preview_sha256",
        "preview_dimensions",
    }
    assert all(set(t) == expected_keys and "effects" not in t for t in rows)
    vhs = client.post("/v1/jobs", json={"topic": "vhs topic", "template": "vhs"}, headers=h).json()
    assert vhs["template"] == "vhs"
    assert client.get("/v1/templates").status_code == 401


def test_account_reports_plan_limits_and_usage(client, make_tenant, no_enqueue):
    tenant_id, h = make_tenant("acct", plan="pro")
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(tenant_id),
                topic="done",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 41_500},
                finished_at=utcnow(),
            )
        )
    client.post("/v1/jobs", json={"topic": "running job"}, headers=h)
    body = client.get("/v1/account", headers=h).json()
    assert body["tenant_id"] == tenant_id and body["name"] == "acct" and body["plan"] == "pro"
    assert body["limits"] == {
        "monthly_render_seconds": 12000,
        "max_concurrent_jobs": 3,
        "max_video_seconds": 600,
        "max_upload_bytes": 1024 * 1024 * 1024,
        "max_upload_seconds": 900,
        "max_upload_storage_bytes": 10240 * 1024 * 1024,
        "max_export_resolution": "1440p",
        "allowed_export_resolutions": ["1080p", "1440p"],
    }
    assert body["usage"]["render_seconds_used"] == 42 and body["usage"]["jobs_running"] == 1
    assert body["usage"]["period_start"] < body["usage"]["period_end"]


def test_account_requires_key(client):
    assert client.get("/v1/account").status_code == 401
