import uuid

import pytest

from video_studio.db import Job, JobStatus, session_scope

pytestmark = pytest.mark.db


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


def test_batch_creates_one_job_per_topic(client, make_tenant, queued):
    _, h = make_tenant("batcher")
    r = client.post(
        "/v1/batches",
        json={
            "name": "Week 1",
            "template": "calm",
            "topics": ["Why sleep matters", "How tides work", "  Why  bees buzz "],
        },
        headers=h,
    )
    assert r.status_code == 202, r.text
    b = r.json()
    assert len(b["jobs"]) == 3 and len(queued) == 3
    assert {j["template"] for j in b["jobs"]} == {"calm"}
    assert b["counts"]["queued"] == 3 and b["progress"] == 0.0
    assert [j["topic"] for j in b["jobs"]] == ["Why sleep matters", "How tides work", "Why bees buzz"]
    again = client.get(f"/v1/batches/{b['id']}", headers=h).json()
    assert [j["id"] for j in again["jobs"]] == [j["id"] for j in b["jobs"]]


def test_batch_validation(client, make_tenant, queued):
    _, h = make_tenant("batch-val")
    bad = client.post("/v1/batches", json={"name": "x", "topics": ["ok topic", "no"]}, headers=h)
    assert bad.status_code == 422 and "positions [1]" in bad.text
    assert client.post("/v1/batches", json={"name": "x", "topics": ["t" * 5] * 51}, headers=h).status_code == 422
    assert client.post("/v1/batches", json={"name": "x", "topics": []}, headers=h).status_code == 422
    assert (
        client.post("/v1/batches", json={"name": "x", "topics": ["abc"], "template": "nope"}, headers=h).status_code
        == 422
    )
    assert queued == []


def test_batch_isolation(client, make_tenant, queued):
    _, ha = make_tenant("batch-a")
    _, hb = make_tenant("batch-b")
    b = client.post("/v1/batches", json={"name": "A", "topics": ["secret topic"]}, headers=ha).json()
    assert client.get(f"/v1/batches/{b['id']}", headers=hb).status_code == 404


def test_batch_rejected_when_budget_spent(client, make_tenant, queued):
    from video_studio.db import utcnow

    tenant_id, h = make_tenant("batch-budget", plan="free")
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(tenant_id),
                topic="old",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 300_000},
                finished_at=utcnow(),
            )
        )
    assert client.post("/v1/batches", json={"name": "x", "topics": ["abc def"]}, headers=h).status_code == 429


def test_worker_defers_at_concurrency_limit(make_tenant):
    from video_studio.jobs import JobDeferred, claim

    tenant_id, _ = make_tenant("defer", plan="free")
    with session_scope() as db:
        db.add(Job(tenant_id=uuid.UUID(tenant_id), topic="busy", status=JobStatus.RUNNING))
        waiting = Job(tenant_id=uuid.UUID(tenant_id), topic="waiting", status=JobStatus.QUEUED)
        db.add(waiting)
        db.flush()
        waiting_id = waiting.id
    with pytest.raises(JobDeferred):
        claim(waiting_id)
    with session_scope() as db:
        assert db.get(Job, waiting_id).status == JobStatus.QUEUED
        db.query(Job).filter(Job.topic == "busy", Job.tenant_id == uuid.UUID(tenant_id)).update(
            {"status": JobStatus.SUCCEEDED}
        )
    assert claim(waiting_id).status == JobStatus.RUNNING
