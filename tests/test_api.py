import json
import subprocess
import uuid

import pytest

pytestmark = pytest.mark.db


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic x"}])
def test_auth_required(client, headers):
    assert client.post("/v1/jobs", json={"topic": "abc def"}, headers=headers).status_code == 401
    assert client.get("/v1/jobs", headers=headers).status_code == 401


def test_validation(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    assert client.post("/v1/jobs", json={"topic": "  "}, headers=h).status_code == 422
    assert client.post("/v1/jobs", json={"topic": "x" * 501}, headers=h).status_code == 422
    assert client.post("/v1/jobs", json={}, headers=h).status_code == 422
    assert no_enqueue == []


def test_tenant_isolation(client, make_tenant, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    job = client.post("/v1/jobs", json={"topic": "tenant a secret"}, headers=ha).json()
    assert client.get(f"/v1/jobs/{job['id']}", headers=hb).status_code == 404
    assert client.post(f"/v1/jobs/{job['id']}/cancel", headers=hb).status_code == 404
    assert client.get(f"/v1/jobs/{job['id']}/files", headers=hb).status_code == 404
    assert all(j["id"] != job["id"] for j in client.get("/v1/jobs", headers=hb).json())
    assert client.get(f"/v1/jobs/{job['id']}", headers=ha).status_code == 200


def test_idempotency(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    h1 = {**h, "Idempotency-Key": "abc-123"}
    a = client.post("/v1/jobs", json={"topic": "same topic"}, headers=h1).json()
    b = client.post("/v1/jobs", json={"topic": "same topic"}, headers=h1).json()
    assert a["id"] == b["id"] and len(no_enqueue) == 1
    assert client.post("/v1/jobs", json={"topic": "other topic"}, headers=h1).status_code == 409
    assert client.post("/v1/jobs", json={"topic": "same topic", "template": "calm"}, headers=h1).status_code == 409
    replay = client.post("/v1/jobs", json={"topic": "same topic", "template": "auto"}, headers=h1)
    assert replay.status_code in (200, 202) and replay.json()["id"] == a["id"]


def test_cancel_queued_job(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    job = client.post("/v1/jobs", json={"topic": "cancel me"}, headers=h).json()
    r = client.post(f"/v1/jobs/{job['id']}/cancel", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert client.post(f"/v1/jobs/{job['id']}/cancel", headers=h).status_code == 409
    assert client.get(f"/v1/jobs/{job['id']}/files", headers=h).status_code == 409


def test_enqueue_failure_marks_job_failed(client, make_tenant, monkeypatch):
    _, h = make_tenant()

    def boom(_):
        raise ConnectionError("redis down")

    monkeypatch.setattr("video_studio.worker.enqueue", boom)
    assert client.post("/v1/jobs", json={"topic": "queue down"}, headers=h).status_code == 503
    jobs = client.get("/v1/jobs", headers=h).json()
    assert jobs[0]["status"] == "failed"


def test_batch_enqueue_failure_fails_stranded_jobs(client, make_tenant, monkeypatch):
    _, h = make_tenant(plan="business")
    calls = []

    def flaky(job_id):
        calls.append(job_id)
        if len(calls) == 2:
            raise ConnectionError("redis down")

    monkeypatch.setattr("video_studio.worker.enqueue", flaky)
    r = client.post("/v1/batches", json={"name": "b", "topics": ["first topic", "second topic", "third topic"]},
                    headers=h)
    assert r.status_code == 503
    statuses = sorted(j["status"] for j in client.get("/v1/jobs", headers=h).json())
    assert statuses == ["failed", "failed", "queued"]


def test_media_rejects_forged_tokens(client):
    assert client.get("/v1/media/not-a-token").status_code == 403
    assert client.get("/v1/media/abc.def").status_code == 403


@pytest.mark.render
def test_end_to_end_render_and_download(client, make_tenant, tmp_path):
    tenant_id, h = make_tenant("render")
    r = client.post("/v1/jobs", json={"topic": "Why sleep improves memory"}, headers=h)
    assert r.status_code == 202, r.text
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["width"] == 1080 and job["result"]["height"] == 1920
    links = client.get(f"/v1/jobs/{job['id']}/files", headers=h).json()["files"]
    video = client.get(links["output.mp4"].removeprefix("http://testserver"))
    assert video.status_code == 200 and video.headers["content-type"] == "video/mp4"
    out = tmp_path / "dl.mp4"
    out.write_bytes(video.content)
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                                       "-show_format", str(out)], capture_output=True, check=True).stdout)
    kinds = sorted(s["codec_type"] for s in probe["streams"])
    assert kinds == ["audio", "video"]
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"], v["codec_name"]) == (1080, 1920, "h264")
    assert float(probe["format"]["duration"]) > 10
    srt = client.get(links["captions.srt"].removeprefix("http://testserver")).text
    assert srt.startswith("1\n00:00:00,000 --> ")
    other_tenant = uuid.uuid4()
    assert other_tenant != uuid.UUID(tenant_id)
