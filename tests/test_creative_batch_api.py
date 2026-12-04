"""Creative batch admission, real artifacts and signed callback delivery."""

import hashlib
import json
import socket
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import httpx
import pytest
from kombu.exceptions import OperationalError
from sqlalchemy import select, update

from tests.test_creative_motion_worker import _upload_tone
from tests.test_creative_render_api import charge_count, owned_job, publish
from video_studio import creative_batch_api, creative_render_job, webhooks
from video_studio.config import get_settings
from video_studio.db import Batch, Job, JobStatus, WebhookDelivery, session_scope, utcnow
from video_studio.graphics.creative_batch import MAX_DATA_BYTES
from video_studio.jobs import execute, reap_stale, requeue_lost
from video_studio.providers import netguard
from video_studio.quotas import PLANS
from video_studio.render import RenderError, probe
from video_studio.storage import job_dir, sign

BATCHES = "/v1/creative/batches"
CALLBACK = "https://hooks.example.com/studio"


def submit(client, headers, body, key="creative-batch-test"):
    return client.post(BATCHES, headers={**headers, "Idempotency-Key": key}, json=body)


def request_body(render, *, data="headline\nFirst\nSecond\n", data_format="csv"):
    return {
        "name": "Comparison cards",
        "render": render,
        "data_format": data_format,
        "data": data,
        "bindings": ["headline=headline"],
    }


@pytest.mark.db
@pytest.mark.render
def test_partial_batch_renders_retries_and_cleans_up(client, make_tenant, data_dir, chromium, monkeypatch):
    tenant, owner = make_tenant()
    _, other = make_tenant()
    ref = publish(client, owner, portrait=True)
    with session_scope() as db:
        audio_id, digest = _upload_tone(db, data_dir, uuid.UUID(tenant), 440)
        db.execute(update(WebhookDelivery).values(status="failed"))
    settings = get_settings()
    render = ref | {
        "format": "mp4",
        "audio": [{"asset_id": audio_id, "asset_sha256": digest, "start_frame": 2, "end_frame": 10}],
    }
    body = request_body(
        render,
        data_format="json",
        data=r'[{"headline":"FIRST"},{"headline":0.000000000000000000123},{"headline":"FAIL"},{},{"headline":"A\u0000B"}]',
    ) | {"webhook_url": CALLBACK}
    assert submit(client, owner, body).status_code == 422  # callback secret is required
    secret = client.post("/v1/webhooks/secret", headers=owner).json()["secret"]
    with monkeypatch.context() as patch:
        patch.setattr(netguard, "_resolve", lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))])
        assert submit(client, owner, body | {"webhook_url": "https://127.0.0.1/hook"}).status_code == 422

    dispatched = []

    def broker(job_id):
        dispatched.append(job_id)
        if len(dispatched) == 1:
            raise OperationalError("acknowledgement lost")

    monkeypatch.setattr("video_studio.worker.enqueue", broker)
    created = submit(client, owner, body)
    assert created.status_code == 202, created.text
    batch = created.json()
    batch_id = batch["id"]
    url = f"{BATCHES}/{batch_id}"
    assert batch["status"] == "queued" and batch["row_count"] == 5
    assert [row["status"] for row in batch["rows"]] == ["queued", "queued", "queued", "rejected", "rejected"]
    assert all(row["job"] is None for row in batch["rows"][3:])
    jobs = [row["job"]["id"] for row in batch["rows"][:3]]
    assert [str(job_id) for job_id in dispatched] == jobs[:1]
    second = batch["rows"][1]["job"]["options"]["values"]["overrides"][0]["value"]
    assert second == "0.000000000000000000123"
    assert submit(client, owner, body).json()["id"] == batch_id
    assert submit(client, owner, body | {"data": body["data"].replace("FIRST", "OTHER")}).status_code == 409
    assert len(dispatched) == 1
    assert client.get(BATCHES, headers=other).json() == []
    assert client.get(url, headers=other).status_code == 404
    assert client.post(url + "/cancel", headers=other).status_code == 404
    assert client.get(f"/v1/batches/{batch_id}", headers=owner).status_code == 404
    assert webhooks.deliver_due(settings) == 0

    # An abandoned attempt is reaped by the same production worker path.
    ids = {uuid.UUID(job_id) for job_id in jobs}
    with session_scope() as db:
        db.execute(update(Job).where(Job.id.in_(ids)).values(created_at=utcnow() - timedelta(hours=1)))
    assert set(requeue_lost()) >= ids
    assert not (set(requeue_lost()) & ids)

    with session_scope() as db:
        failed_worker = db.get_one(Job, uuid.UUID(jobs[0]))
        failed_worker.heartbeat_at = None
        failed_worker.status = JobStatus.RUNNING
        failed_worker.started_at = utcnow() - timedelta(hours=1)
        failed_worker.attempts = 1
    assert uuid.UUID(jobs[0]) in reap_stale()

    real_render = creative_render_job.render_creative_motion

    def render_except_third(*args, **kwargs):
        if kwargs["variables"]["headline"] == "FAIL":
            raise RenderError("fixture stops third variant")
        return real_render(*args, **kwargs)

    monkeypatch.setattr(creative_render_job, "render_creative_motion", render_except_third)
    for job_id, status in zip(jobs, [JobStatus.SUCCEEDED, JobStatus.SUCCEEDED, JobStatus.FAILED], strict=True):
        assert execute(uuid.UUID(job_id), settings, None, True) == status
        assert execute(uuid.UUID(job_id), settings, None, True) == status
    complete = owned_job(client, url, owner)
    assert complete["status"] == "completed"
    assert complete["counts"] == {"queued": 0, "running": 0, "succeeded": 2, "failed": 1, "cancelled": 0, "rejected": 2}
    assert [charge_count(job_id) for job_id in jobs] == [1, 1, 0]

    digests, links, frames = [], [], []
    for job_id in jobs[:2]:
        job_url = f"/v1/jobs/{job_id}"
        link = owned_job(client, job_url + "/files", owner)["files"]["output.mp4"]
        response = client.get(link)
        assert response.status_code == 200
        digests.append(hashlib.sha256(response.content).hexdigest())
        links.append(link)
        assert digests[-1] == owned_job(client, job_url, owner)["result"]["sha256"]
        assert client.get(job_url + "/files", headers=other).status_code == 404
        path = job_dir(data_dir, uuid.UUID(tenant), uuid.UUID(job_id)) / "output.mp4"
        video, audio = probe(path)["streams"]
        assert (video["codec_name"], video["width"], video["height"], video["nb_frames"]) == ("h264", 1080, 1920, "12")
        assert audio["codec_name"] == "aac"
        frame = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-pix_fmt",
                "gray",
                "-f",
                "rawvideo",
                "pipe:1",
            ]
        )
        assert len(frame) == 1080 * 1920 and sum(pixel >= 180 for pixel in frame) >= 20
        frames.append(frame)
    assert len(set(digests)) == 2 and frames[0] != frames[1], "the two values must change the rendered text"
    expired = sign(settings.signing_secret, uuid.UUID(tenant), uuid.UUID(jobs[0]), "output.mp4", 1, now=0)
    assert client.get(f"/v1/media/{expired}").status_code == 403
    signed_payload, mac = links[0].rsplit(".", 1)
    forged = "a" if mac[0] != "a" else "b"
    assert client.get(f"{signed_payload}.{forged}{mac[1:]}").status_code == 403

    calls = []

    def receiver(request):
        calls.append(request)
        return httpx.Response(503 if len(calls) == 1 else 200)

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(receiver))
    assert webhooks.deliver_due(settings) == 3
    assert webhooks.deliver_due(settings) == 0
    with session_scope() as db:
        db.execute(
            update(WebhookDelivery)
            .where(
                WebhookDelivery.job_id.in_([uuid.UUID(job_id) for job_id in jobs]), WebhookDelivery.status == "pending"
            )
            .values(next_attempt_at=utcnow())
        )
    assert webhooks.deliver_due(settings) == 1
    assert webhooks.deliver_due(settings) == 0
    assert calls[0].headers["x-vs-delivery"] == calls[-1].headers["x-vs-delivery"]
    assert {json.loads(call.content)["event"] for call in calls} == {"job.succeeded", "job.failed"}
    for call in calls:
        event = json.loads(call.content)
        stamp = int(call.headers["x-vs-signature"].split(",")[0][2:])
        assert call.headers["x-vs-signature"] == webhooks.sign(secret, stamp, call.content)
        assert event["job"]["batch_id"] == batch_id
        assert event["job"]["files_url"].endswith(f"/v1/jobs/{event['job']['id']}/files")
        assert "fixture stops" not in call.content.decode()
    receipt = client.post(f"/v1/jobs/{jobs[0]}/purge", headers=owner, json={"confirm_downloaded": True})
    assert receipt.status_code == 200 and receipt.json()["purged_at"]
    assert client.get(links[0]).status_code == 404
    assert client.get(f"/v1/jobs/{jobs[0]}/files", headers=owner).status_code == 410
    assert client.get(links[1]).status_code == 200
    assert charge_count(jobs[0]) == 1


@pytest.mark.db
def test_batch_quota_replay_race_and_cancel(client, make_tenant, monkeypatch):
    tenant, owner = make_tenant()
    _, other = make_tenant()
    ref = publish(client, owner, portrait=True)
    body = request_body(ref | {"format": "mp4"})
    monkeypatch.setitem(PLANS, "business", replace(PLANS["business"], monthly_render_seconds=1))
    dispatched = []
    monkeypatch.setattr("video_studio.worker.enqueue", dispatched.append)
    assert submit(client, owner, body).status_code == 429
    assert submit(client, other, body).status_code == 404
    assert submit(client, owner, body | {"data": "other\nN/A\n"}).status_code == 422
    assert submit(client, owner, body | {"data": "x" * (MAX_DATA_BYTES + 1)}).status_code == 413
    assert client.get(BATCHES, headers=owner).json() == []
    assert not dispatched

    monkeypatch.setitem(PLANS, "business", replace(PLANS["business"], monthly_render_seconds=2))
    lock = creative_batch_api.lock_tenant
    barrier = Barrier(2)

    def race(db, tenant_id):
        barrier.wait(timeout=5)
        return lock(db, tenant_id)

    with monkeypatch.context() as patch:
        patch.setattr(creative_batch_api, "lock_tenant", race)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: submit(client, owner, body), range(2)))
    assert [response.status_code for response in responses] == [202, 202]
    batch_id = responses[0].json()["id"]
    assert responses[1].json()["id"] == batch_id
    assert len(dispatched) == 2
    assert [row["job"]["options"]["values"]["overrides"][0]["value"] for row in responses[0].json()["rows"]] == [
        "First",
        "Second",
    ]
    assert submit(client, owner, body, key="second-batch").status_code == 429
    url = f"{BATCHES}/{batch_id}"
    with session_scope() as db:
        running = db.get_one(Job, dispatched[0])
        running.status = JobStatus.RUNNING
        running.started_at = utcnow()
    cancelled = client.post(url + "/cancel", headers=owner).json()
    assert cancelled["counts"]["running"] == cancelled["counts"]["cancelled"] == 1
    assert client.post(url + "/cancel", headers=owner).json() == cancelled
    with session_scope() as db:
        assert db.get_one(Job, dispatched[0]).cancel_requested
        assert db.get_one(Job, dispatched[1]).status == JobStatus.CANCELLED
        batches = db.scalars(select(Batch).where(Batch.tenant_id == uuid.UUID(tenant))).all()
        assert len(batches) == 1
    assert publish(client, other, portrait=True) == ref
    another = submit(client, other, body)
    assert another.status_code == 202 and another.json()["id"] != batch_id
