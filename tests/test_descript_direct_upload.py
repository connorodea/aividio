"""Bearerless, bounded direct-import PUTs through the API, PostgreSQL, ffprobe and the native import worker."""

import hashlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

from tests.test_descript_import import NAME, POST, _asr, _wav
from tests.upload_fixtures import needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, StudioUsage, Upload, UploadStatus, session_scope
from video_studio.edit_ops import Word
from video_studio.ingest import source_path
from video_studio.jobs import execute, requeue_lost

OCTETS = {"Content-Type": "application/octet-stream"}


@pytest.fixture(autouse=True)
def origin(client, monkeypatch):
    # Production uses a configured HTTPS origin. The test transport sends this URL to the in-process API.
    monkeypatch.setattr(get_settings(), "public_base_url", "https://testserver")


def body(size, **kwargs):
    return {
        "add_media": {NAME: {"content_type": "audio/wav", "file_size": size, **kwargs}},
        "project_name": "First cut",
    }


def start(client, headers, content, **kwargs):
    result = client.post(POST, headers=headers, json=body(len(content), **kwargs))
    assert result.status_code == 201, result.text
    data = result.json()
    upload = data["upload_urls"][NAME]
    assert set(upload) == {"asset_id", "artifact_id", "upload_url"}
    return data, UUID(data["job_id"]), UUID(upload["asset_id"]), upload["upload_url"]


@needs_ffmpeg
def test_signed_put_verification_transcription_replay_and_purge(client, make_tenant, monkeypatch, caplog):
    from video_studio.studio import jobs
    from video_studio.telemetry import scrub

    tenant, auth = make_tenant()
    _, foreign = make_tenant()
    headers = {**auth, "Idempotency-Key": "direct-replay"}
    data = _wav()
    sent = []
    monkeypatch.setattr(worker, "enqueue", sent.append)
    monkeypatch.setattr(jobs, "_get", lambda *a, **kw: pytest.fail("direct import tried to fetch a URL"))
    caplog.set_level(logging.INFO, logger="video_studio")
    receipt, jid, asset, url = start(client, headers, data, language="es")
    pid = UUID(receipt["project_id"])
    signature = parse_qs(urlsplit(url).query)["signature"][0]
    assert url.startswith(f"https://testserver/v1/studio/import-uploads/{jid}/")
    assert UUID(receipt["upload_urls"][NAME]["artifact_id"]) != asset
    assert start(client, headers, data, language="es")[0] == receipt
    assert client.post(POST, headers=headers, json=body(len(data), language="en")).status_code == 409
    other = start(client, {**foreign, "Idempotency-Key": "direct-replay"}, data)[0]
    assert (
        client.put(
            other["upload_urls"][NAME]["upload_url"].split("?")[0] + "?signature=" + signature,
            headers=OCTETS,
            content=data,
        ).status_code
        == 403
    )
    assert client.get(f"/v1/descript/jobs/{jid}", headers=foreign).status_code == 404
    assert client.get(f"/v1/uploads/{asset}", headers=foreign).status_code == 404
    assert client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()["job_state"] == "queued"
    assert execute(jid, get_settings(), None, True) == JobStatus.QUEUED
    assert jid not in requeue_lost(-1)
    assert not sent
    with session_scope() as db:
        job = db.get_one(Job, jid)
        assert job.source_upload_id == asset and job.attempts == 0
        assert signature not in json.dumps(job.options)
        assert db.get_one(StudioProject, pid).upload_id is None
        assert db.get_one(Upload, asset).status == UploadStatus.PENDING
    assert client.patch(f"/v1/uploads/{asset}", headers={**auth, "Upload-Offset": "0"}, content=data).status_code == 409
    assert client.post(f"/v1/uploads/{asset}/complete", headers=auth).status_code == 409
    put = client.put(url, headers=OCTETS, content=data)
    assert put.status_code == 204, put.text
    assert sent == [jid]
    assert client.put(url, headers=OCTETS, content=data).status_code == 204
    assert client.put(url, headers=OCTETS, content=data[:-1] + b"x").status_code == 409

    def listen(wav, language, keep):
        assert wav.is_file() and language == "es"
        return [Word("hola", 0, 900)], language

    _asr(monkeypatch, listen)
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert client.put(url, headers=OCTETS, content=data).status_code == 204
    assert sent == [jid]
    status = client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()
    assert status["result"]["media_status"][NAME]["status"] == "success"
    native = client.get(f"/v1/jobs/{jid}", headers=auth)
    assert signature not in native.text
    assert signature not in json.dumps(scrub({"request": {"url": url, "query_string": "signature=" + signature}}))
    assert signature not in "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("video_studio"))
    assert client.post(f"/v1/jobs/{jid}/purge", headers=auth, json={"confirm_downloaded": True}).status_code == 200
    with session_scope() as db:
        upload = db.get_one(Upload, asset)
        project = db.get_one(StudioProject, pid)
        assert db.get_one(Job, jid).options["_direct_artifact"] == receipt["upload_urls"][NAME]["artifact_id"]
        assert project.upload_id == asset and project.transcript["words"] == [["hola", 0, 900]]
        assert upload.status == UploadStatus.READY and upload.sha256 == hashlib.sha256(data).hexdigest()
        assert source_path(get_settings().data_dir, UUID(tenant), asset).read_bytes() == data
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 1


@needs_ffmpeg
def test_invalid_transfer_can_be_retried_then_broker_can_recover(client, make_tenant, monkeypatch):
    _, auth = make_tenant()
    data = _wav()
    _, jid, asset, url = start(client, auth, data)
    assert client.put(url.split("?")[0], headers=OCTETS, content=data).status_code == 403
    assert client.put(url, content=data, headers={"Content-Type": "audio/wav"}).status_code == 400
    assert client.put(url, headers=OCTETS, content=data[:-5]).status_code == 400
    for chunks in ([data, b"x"], [data[:10]]):
        assert client.put(url, headers=OCTETS, content=iter(chunks)).status_code == 400
    assert client.put(url, headers=OCTETS, content=b"x" * len(data)).status_code == 400
    with session_scope() as db:
        assert db.get_one(Upload, asset).status == UploadStatus.PENDING
        assert db.get_one(Job, jid).stage == "awaiting_upload"

    def offline(_):
        raise OSError("test broker unavailable")

    monkeypatch.setattr(worker, "enqueue", offline)
    assert client.put(url, headers=OCTETS, content=iter([data[:200], data[200:]])).status_code == 204
    assert jid in requeue_lost(-1)
    with session_scope() as db:
        assert (
            db.get_one(Job, jid).status == JobStatus.QUEUED and db.get_one(Upload, asset).status == UploadStatus.READY
        )


@pytest.mark.parametrize("mode", ["cancel", "expired-put", "expired-sweep"])
def test_cancellation_and_three_hour_expiration_release_native_capacity(client, make_tenant, monkeypatch, mode):
    from video_studio import direct_upload as direct

    _, auth = make_tenant()
    _, jid, asset, url = start(client, auth, b"x")
    with session_scope() as db:
        created = db.get_one(Job, jid).created_at
    if mode == "cancel":
        assert client.delete(f"/v1/descript/jobs/{jid}", headers=auth).status_code == 204
        code, state = 409, JobStatus.CANCELLED
    else:
        monkeypatch.setattr(direct, "utcnow", lambda: created + timedelta(hours=3) - timedelta(microseconds=1))
        assert client.put(url, headers=OCTETS, content=b"").status_code == 400
        monkeypatch.setattr(direct, "utcnow", lambda: created + timedelta(hours=3))
        if mode == "expired-sweep":
            with session_scope() as db:
                # The sweep expires 100 waiting uploads of every tenant per pass, and the shard database is shared:
                # make earlier tests' waiting jobs too young to be picked, so this job stays inside the batch.
                db.execute(
                    update(Job)
                    .where(
                        Job.kind == "studio_import",
                        Job.status == JobStatus.QUEUED,
                        Job.stage.in_(direct.WAIT_STAGES),
                        Job.created_at <= created,
                        Job.options["_direct_artifact"].as_string().is_not(None),
                        Job.id != jid,
                    )
                    .values(created_at=created + timedelta(hours=1))
                )
            assert jid not in requeue_lost(-1)
            with session_scope() as db:  # the sweep itself expired it, before any PUT could
                assert db.get_one(Job, jid).status == JobStatus.FAILED
                assert db.get_one(Upload, asset).status == UploadStatus.DELETED
        code, state = 403, JobStatus.FAILED
    assert client.put(url, headers=OCTETS, content=b"x").status_code == code
    with session_scope() as db:
        assert db.get_one(Job, jid).status == state
        assert db.get_one(Upload, asset).status == UploadStatus.DELETED
        assert not source_path(get_settings().data_dir, db.get_one(Job, jid).tenant_id, asset).parent.exists()


@needs_ffmpeg
@pytest.mark.parametrize("cancel", [False, True])
def test_overlapping_put_and_cancellation_during_verification(client, make_tenant, monkeypatch, cancel):
    from video_studio import direct_upload as direct

    _, auth = make_tenant()
    data = _wav()
    _, jid, asset, url = start(client, auth, data)
    ready, release = threading.Event(), threading.Event()
    publish = direct._publish
    sent = []
    monkeypatch.setattr(worker, "enqueue", sent.append)

    def paused(t, path):
        ready.set()
        assert release.wait(20)
        return publish(t, path)

    monkeypatch.setattr(direct, "_publish", paused)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.put, url, headers=OCTETS, content=data)
        try:
            assert ready.wait(10)
            assert client.put(url, headers=OCTETS, content=data).status_code == 409
            if cancel:
                assert client.delete(f"/v1/descript/jobs/{jid}", headers=auth).status_code == 204
        finally:
            release.set()
        response = first.result(25)
    assert response.status_code == (409 if cancel else 204), response.text
    assert sent == ([] if cancel else [jid])
    with session_scope() as db:
        assert db.get_one(Upload, asset).status == (UploadStatus.DELETED if cancel else UploadStatus.READY)


@needs_ffmpeg
def test_object_store_retry_and_real_asset_mapping(client, make_tenant, monkeypatch):
    from video_studio.objectstore import upload_key

    tenant, auth = make_tenant()
    data = _wav()
    receipt, jid, asset, url = start(client, auth, data)
    monkeypatch.setattr(get_settings(), "storage_backend", "s3")
    objects = {}
    tries = []

    class Store:
        def put_file(self, key, path, content_type):
            assert key == upload_key(UUID(tenant), asset)
            tries.append(key)
            if len(tries) == 1:
                raise OSError("unavailable")
            objects[key] = path.read_bytes()

    monkeypatch.setattr("video_studio.objectstore.from_settings", lambda _: Store())
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    assert client.put(url, headers=OCTETS, content=data).status_code == 503
    with session_scope() as db:
        assert db.get_one(Upload, asset).status == UploadStatus.PENDING
        assert not source_path(get_settings().data_dir, UUID(tenant), asset).exists()
    assert client.put(url, headers=OCTETS, content=data).status_code == 204
    with session_scope() as db:
        j = db.get_one(Job, jid)
        assert str(j.source_upload_id) == receipt["upload_urls"][NAME]["asset_id"]
        assert j.options["_direct_artifact"] == receipt["upload_urls"][NAME]["artifact_id"]
        assert db.get_one(Upload, j.source_upload_id).status == UploadStatus.READY
        assert objects[upload_key(j.tenant_id, j.source_upload_id)] == data


@pytest.mark.parametrize(
    "value",
    [
        {"content_type": "video/mp4", "file_size": 100},
        {"content_type": "audio/wav", "file_size": 0},
        {"content_type": "audio/wav", "file_size": "100"},
        {"content_type": "audio/wav", "file_size": 512 * 1024 * 1024 + 1},
        {"content_type": "audio/wav", "file_size": 10, "language": None},
        {"content_type": "audio/wav", "file_size": 10, "url": "https://example.org/file.wav"},
    ],
)
def test_direct_admission_rejects_invalid_sources_without_rows(client, make_tenant, value):
    tenant, auth = make_tenant()
    assert client.post(POST, headers=auth, json={"add_media": {NAME: value}}).status_code == 400
    with session_scope() as db:
        for model in [Job, StudioProject, Upload]:
            assert db.scalar(select(model.id).where(model.tenant_id == UUID(tenant))) is None


@needs_ffmpeg
def test_process_death_discards_only_the_stale_partial_file(client, make_tenant, monkeypatch):
    from video_studio import direct_upload as direct

    tenant, auth = make_tenant()
    data = _wav()
    receipt, jid, asset, url = start(client, auth, data)
    artifact = UUID(receipt["upload_urls"][NAME]["artifact_id"])
    signature = parse_qs(urlsplit(url).query)["signature"][0]
    first = direct._begin(jid, artifact, signature, str(len(data)))
    (first.stage_dir() / "part").write_bytes(data[:100])
    with session_scope() as db:
        db.get_one(Job, jid).heartbeat_at -= direct.LEASE + timedelta(seconds=1)
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    response = client.put(url, headers=OCTETS, content=data)
    assert response.status_code == 204, response.text
    assert not first.stage_dir().exists()
    dest = source_path(get_settings().data_dir, UUID(tenant), asset)
    assert list(dest.parent.iterdir()) == [dest] and dest.read_bytes() == data
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == UUID(tenant))) == 1


@needs_ffmpeg
def test_changed_project_source_is_never_transcribed_or_charged(client, make_tenant, monkeypatch):
    from video_studio.studio import jobs

    tenant, auth = make_tenant()
    data = _wav()
    receipt, jid, asset, url = start(client, auth, data)
    pid = UUID(receipt["project_id"])
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    assert client.put(url, headers=OCTETS, content=data).status_code == 204
    with session_scope() as db:
        replacement = Upload(
            tenant_id=UUID(tenant),
            filename="replacement.wav",
            status=UploadStatus.READY,
            size_bytes=25,
            received_bytes=25,
            duration_ms=1000,
        )
        db.add(replacement)
        db.flush()
        project = db.get_one(StudioProject, pid)
        project.upload_id = replacement.id
        project.transcript = {"words": [["edited", 0, 800]], "language": "en"}
    monkeypatch.setattr(jobs, "_get", lambda *a, **kw: pytest.fail("transferred source was fetched"))
    monkeypatch.setattr(jobs, "transcribe_source", lambda *a, **kw: pytest.fail("changed source was transcribed"))
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert db.get_one(StudioProject, pid).transcript["words"] == [["edited", 0, 800]]
        assert db.get_one(Upload, asset).sha256 == hashlib.sha256(data).hexdigest()
        assert db.scalar(select(StudioUsage.id).where(StudioUsage.job_id == jid)) is None


def test_native_pending_upload_limit_applies_before_direct_receipt(client, make_tenant):
    from video_studio.upload_api import MAX_PENDING

    tenant, auth = make_tenant()
    native = []
    for _ in range(MAX_PENDING):
        response = client.post("/v1/uploads", headers=auth, json={"filename": NAME, "size_bytes": 10})
        assert response.status_code == 201
        native.append(response.json()["id"])
    assert client.post(POST, headers=auth, json=body(10)).status_code == 429
    with session_scope() as db:
        assert db.scalar(select(StudioProject.id).where(StudioProject.tenant_id == UUID(tenant))) is None
        assert db.scalar(select(Job.id).where(Job.tenant_id == UUID(tenant))) is None
    assert client.delete(f"/v1/uploads/{native[0]}", headers=auth).status_code == 200
    assert client.post(POST, headers=auth, json=body(10)).status_code == 201
