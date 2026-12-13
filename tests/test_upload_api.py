"""Upload -> captioning job -> MP4, through the HTTP API (Celery runs eagerly in tests)."""

import uuid

import pytest

from tests.upload_fixtures import (
    fake_transcriber,
    make_mislabelled_mkv,
    make_short_audio_video,
    make_video,
    needs_ffmpeg,
)

pytestmark = [pytest.mark.db]


@pytest.fixture
def video(tmp_path):
    if not __import__("shutil").which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    return make_video(tmp_path / "My_talk.mp4", 4.0, "640x360").read_bytes()


@pytest.fixture(autouse=True)
def _fake_whisper(monkeypatch):
    monkeypatch.setattr("video_studio.caption_pipeline.whisper_transcriber", lambda settings, **_: fake_transcriber())
    monkeypatch.setattr("video_studio.caption_pipeline.load_speech_model", lambda settings: None)


def upload(client, h, data: bytes, name="My_talk.mp4", chunk=None) -> dict:
    r = client.post("/v1/uploads", json={"filename": name, "size_bytes": len(data)}, headers=h)
    assert r.status_code == 201, r.text
    up = r.json()
    step = chunk or up["chunk_size"]
    for offset in range(0, len(data), step):
        r = client.patch(
            f"/v1/uploads/{up['id']}", content=data[offset : offset + step], headers={**h, "Upload-Offset": str(offset)}
        )
        assert r.status_code == 200, r.text
    return client.post(f"/v1/uploads/{up['id']}/complete", headers=h).json()


@needs_ffmpeg
@pytest.mark.render
def test_upload_then_caption_job_produces_a_short(client, make_tenant, data_dir, video):
    tenant_id, h = make_tenant("creator")
    up = upload(client, h, video, chunk=64 * 1024)
    assert up["status"] == "ready" and up["received_bytes"] == len(video)
    assert (up["width"], up["height"]) == (640, 360) and 3900 <= up["duration_ms"] <= 4100
    assert client.get("/v1/caption-styles", headers=h).json()[0]["id"] == "pop"

    r = client.post(
        "/v1/jobs",
        json={"source_upload_id": up["id"], "captions": {"style": "boxed", "zoom": False, "hook_text": "Watch this"}},
        headers=h,
    )
    assert r.status_code == 202, r.text
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert job["topic"] == "My talk" and job["template"] == "boxed" and job["source_upload_id"] == up["id"]
    assert job["options"]["zoom"] is False and job["options"]["hook_text"] == "Watch this"
    res = job["result"]
    assert (res["width"], res["height"]) == (1080, 1920) and res["duration_ms"] < up["duration_ms"]
    assert res["removed_ms"] > 0 and res["hook"] == "Watch this" and res["zooms"] == 0

    files = client.get(f"/v1/jobs/{job['id']}/files", headers=h).json()["files"]
    assert set(files) == {
        "output.mp4",
        "captions.srt",
        "captions.vtt",
        "transcript.json",
        "timeline.json",
        "metadata.json",
        "cover.jpg",
        "verify.json",
    }
    srt = client.get(files["captions.srt"].replace("http://testserver", "")).text
    assert "Hello" in srt

    # Upload jobs cannot be caption-edited or exported yet (their timeline does not drive a re-render).
    assert client.post(f"/v1/jobs/{job['id']}/exports", json={"preset": "square"}, headers=h).status_code == 409

    # Purging the job after download deletes the uploaded source as well.
    src = data_dir / "tenants" / tenant_id / "uploads" / up["id"] / "source"
    assert src.exists()
    assert client.post(f"/v1/jobs/{job['id']}/purge", json={"confirm_downloaded": True}, headers=h).status_code == 200
    assert not src.exists()
    assert client.get(f"/v1/uploads/{up['id']}", headers=h).json()["status"] == "deleted"


def test_resumable_offsets(client, make_tenant):
    _, h = make_tenant("resume")
    up = client.post("/v1/uploads", json={"filename": "a.mov", "size_bytes": 10}, headers=h).json()
    url = f"/v1/uploads/{up['id']}"
    assert client.patch(url, content=b"12345", headers={**h, "Upload-Offset": "0"}).status_code == 200
    wrong = client.patch(url, content=b"xx", headers={**h, "Upload-Offset": "0"})
    assert wrong.status_code == 409 and wrong.headers["Upload-Offset"] == "5"
    assert client.get(url, headers=h).json()["received_bytes"] == 5
    too_far = client.patch(url, content=b"123456", headers={**h, "Upload-Offset": "5"})
    assert too_far.status_code == 413
    assert client.patch(url, content=b"", headers={**h, "Upload-Offset": "5"}).status_code == 400
    assert client.patch(url, content=b"x", headers=h).status_code == 422  # Upload-Offset is required
    incomplete = client.post(f"{url}/complete", headers=h)
    assert incomplete.status_code == 409 and "5 of 10" in incomplete.text


def test_create_checks_type_size_and_pending_cap(client, make_tenant):
    _, h = make_tenant("caps", plan="free")
    assert client.post("/v1/uploads", json={"filename": "x.exe", "size_bytes": 10}, headers=h).status_code == 415
    big = client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": 251 * 1024 * 1024}, headers=h)
    assert big.status_code == 413 and "250 MB" in big.text
    assert client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": 0}, headers=h).status_code == 422
    for _ in range(5):
        assert client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": 10}, headers=h).status_code == 201
    assert client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": 10}, headers=h).status_code == 429


def test_stale_pending_uploads_expire(client, make_tenant, data_dir):
    from datetime import timedelta

    from video_studio.db import Upload, session_scope, utcnow

    tenant_id, h = make_tenant("stale")
    up = client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": 10}, headers=h).json()
    client.patch(f"/v1/uploads/{up['id']}", content=b"abc", headers={**h, "Upload-Offset": "0"})
    with session_scope() as db:
        db.get(Upload, uuid.UUID(up["id"])).created_at = utcnow() - timedelta(days=2)
    client.post("/v1/uploads", json={"filename": "y.mp4", "size_bytes": 10}, headers=h)
    assert client.get(f"/v1/uploads/{up['id']}", headers=h).json()["status"] == "deleted"
    assert not (data_dir / "tenants" / tenant_id / "uploads" / up["id"]).exists()


@needs_ffmpeg
@pytest.mark.render
def test_upload_whose_audio_ends_early_is_captioned_at_full_length(client, make_tenant, tmp_path):
    _, h = make_tenant("short-audio")
    data = make_short_audio_video(tmp_path / "talk.mp4", video_s=11.4, audio_s=9.5).read_bytes()
    up = upload(client, h, data, name="talk.mp4")
    assert up["status"] == "ready", up
    captions = {"remove_silences": False, "remove_fillers": False, "zoom": False, "hook_title": False}
    r = client.post("/v1/jobs", json={"source_upload_id": up["id"], "captions": captions}, headers=h)
    assert r.status_code == 202, r.text
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert abs(job["result"]["duration_ms"] - 11_400) <= 150


@needs_ffmpeg
def test_file_whose_video_is_shorter_than_its_header_is_rejected_at_complete(client, make_tenant, tmp_path):
    _, h = make_tenant("lying")
    data = make_mislabelled_mkv(tmp_path / "lying.mkv", real_s=4, claimed_s=30).read_bytes()
    r = client.post("/v1/uploads", json={"filename": "lying.mkv", "size_bytes": len(data)}, headers=h).json()
    client.patch(f"/v1/uploads/{r['id']}", content=data, headers={**h, "Upload-Offset": "0"})
    done = client.post(f"/v1/uploads/{r['id']}/complete", headers=h)
    assert done.status_code == 422 and "video track lasts 4.0 s" in done.text
    assert client.get(f"/v1/uploads/{r['id']}", headers=h).json()["status"] == "rejected"
    assert client.post("/v1/jobs", json={"source_upload_id": r["id"]}, headers=h).status_code == 409


def test_non_video_is_rejected_and_deleted(client, make_tenant, data_dir):
    tenant_id, h = make_tenant("junk")
    data = b"#EXTM3U\nhttp://169.254.169.254/latest/meta-data\n"
    r = client.post("/v1/uploads", json={"filename": "evil.mp4", "size_bytes": len(data)}, headers=h).json()
    client.patch(f"/v1/uploads/{r['id']}", content=data, headers={**h, "Upload-Offset": "0"})
    done = client.post(f"/v1/uploads/{r['id']}/complete", headers=h)
    assert done.status_code == 422 and "not an MP4" in done.text
    after = client.get(f"/v1/uploads/{r['id']}", headers=h).json()
    assert after["status"] == "rejected" and after["error"]
    assert not any((data_dir / "tenants" / tenant_id / "uploads" / r["id"]).glob("source*"))
    job = client.post("/v1/jobs", json={"source_upload_id": r["id"]}, headers=h)
    assert job.status_code == 409


@needs_ffmpeg
def test_uploads_are_tenant_isolated(client, make_tenant, video):
    _, ha = make_tenant("iso-a")
    _, hb = make_tenant("iso-b")
    up = upload(client, ha, video)
    url = f"/v1/uploads/{up['id']}"
    assert client.get(url, headers=hb).status_code == 404
    assert client.patch(url, content=b"x", headers={**hb, "Upload-Offset": "0"}).status_code == 404
    assert client.post(f"{url}/complete", headers=hb).status_code == 404
    assert client.delete(url, headers=hb).status_code == 404
    assert client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=hb).status_code == 404
    assert client.get(url, headers=ha).json()["status"] == "ready"


@needs_ffmpeg
def test_delete_upload_refused_while_a_job_uses_it(client, make_tenant, monkeypatch, video):
    _, h = make_tenant("busy")
    up = upload(client, h, video)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    job = client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=h)
    assert job.status_code == 202 and job.json()["status"] == "queued"
    assert client.delete(f"/v1/uploads/{up['id']}", headers=h).status_code == 409
    client.post(f"/v1/jobs/{job.json()['id']}/cancel", headers=h)
    gone = client.delete(f"/v1/uploads/{up['id']}", headers=h)
    assert gone.status_code == 200 and gone.json()["status"] == "deleted"
    assert client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=h).status_code == 409


def test_job_body_validation(client, make_tenant):
    _, h = make_tenant("body")
    assert client.post("/v1/jobs", json={}, headers=h).status_code == 422
    assert client.post("/v1/jobs", json={"topic": "abc", "captions": {}}, headers=h).status_code == 422
    unknown = client.post("/v1/jobs", json={"source_upload_id": str(uuid.uuid4())}, headers=h)
    assert unknown.status_code == 404
    bad_style = {"source_upload_id": str(uuid.uuid4()), "captions": {"style": "nope"}}
    assert client.post("/v1/jobs", json=bad_style, headers=h).status_code == 422


@needs_ffmpeg
def test_idempotent_upload_job(client, make_tenant, monkeypatch, video):
    _, h = make_tenant("idem")
    up = upload(client, h, video)
    other = upload(client, h, video)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    key = {**h, "Idempotency-Key": "k1"}
    first = client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=key).json()
    again = client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=key).json()
    assert first["id"] == again["id"]
    clash = client.post("/v1/jobs", json={"source_upload_id": other["id"]}, headers=key)
    assert clash.status_code == 409


def test_upload_chunks_use_their_own_rate_limit_bucket(client, make_tenant, monkeypatch):
    from video_studio import api
    from video_studio.ratelimit import LIMITS, Limit

    monkeypatch.setitem(LIMITS, "write", Limit(1, 0.001))
    monkeypatch.setattr(api, "_LIMITER", None)
    _, h = make_tenant("rl")
    up = client.post("/v1/uploads", json={"filename": "a.mp4", "size_bytes": 4}, headers=h).json()
    for i in range(4):
        r = client.patch(f"/v1/uploads/{up['id']}", content=b"x", headers={**h, "Upload-Offset": str(i)})
        assert r.status_code == 200, r.text
    assert client.post("/v1/uploads", json={"filename": "b.mp4", "size_bytes": 4}, headers=h).status_code == 429
    monkeypatch.setattr(api, "_LIMITER", None)


@needs_ffmpeg
def test_job_fails_cleanly_when_the_source_file_is_gone(client, make_tenant, monkeypatch, data_dir, video):
    from video_studio.config import get_settings
    from video_studio.jobs import execute

    tenant_id, h = make_tenant("gone")
    up = upload(client, h, video)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    job = client.post("/v1/jobs", json={"source_upload_id": up["id"]}, headers=h).json()
    (data_dir / "tenants" / tenant_id / "uploads" / up["id"] / "source").unlink()
    assert execute(uuid.UUID(job["id"]), get_settings(), None, final_attempt=True).value == "failed"
    after = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert "missing" in after["error"]


def _held_upload(tenant_id: str, size: int, status="ready", age=None):
    """An upload row already holding `size` bytes (as if uploaded and checked) and its files on disk."""
    from datetime import timedelta

    from video_studio.config import get_settings
    from video_studio.db import Upload, UploadStatus, session_scope, utcnow
    from video_studio.ingest import source_path

    with session_scope() as db:
        up = Upload(tenant_id=uuid.UUID(tenant_id), filename="held.mp4", size_bytes=size, received_bytes=size)
        up.status = UploadStatus(status)
        if status == "ready":
            up.completed_at, up.container, up.sha256, up.duration_ms = (
                utcnow() - (age or timedelta(0)),
                "mov",
                "a" * 64,
                4000,
            )
        db.add(up)
        db.flush()
        upload_id = up.id
    path = source_path(get_settings().data_dir, uuid.UUID(tenant_id), upload_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return upload_id


def test_ready_uploads_count_toward_the_plan_storage_cap(client, make_tenant):
    from video_studio.quotas import MB, PLANS

    tenant_id, h = make_tenant("storage", plan="free")
    cap = PLANS["free"].max_upload_storage_bytes
    _held_upload(tenant_id, cap - 150 * MB)
    ok = client.post("/v1/uploads", json={"filename": "a.mp4", "size_bytes": 100 * MB}, headers=h)
    assert ok.status_code == 201, ok.text
    full = client.post("/v1/uploads", json={"filename": "b.mp4", "size_bytes": 100 * MB}, headers=h)
    assert full.status_code == 413 and "storage" in full.json()["detail"] and "delete" in full.json()["detail"]


def test_unused_ready_uploads_expire_after_the_ttl(client, make_tenant, data_dir, monkeypatch):
    from video_studio.config import get_settings
    from video_studio.db import Job, session_scope
    from video_studio.ingest import expire_uploads
    from video_studio.quotas import READY_UPLOAD_TTL

    tenant_id, h = make_tenant("ttl")
    old = _held_upload(tenant_id, 10, age=READY_UPLOAD_TTL * 2)
    fresh = _held_upload(tenant_id, 10)
    busy = _held_upload(tenant_id, 10, age=READY_UPLOAD_TTL * 2)
    with session_scope() as db:
        db.add(Job(tenant_id=uuid.UUID(tenant_id), topic="busy job", template="pop", source_upload_id=busy))
    with session_scope() as db:
        assert expire_uploads(db, get_settings()) >= 1
    status = {u: client.get(f"/v1/uploads/{u}", headers=h).json()["status"] for u in (old, fresh, busy)}
    assert status == {old: "deleted", fresh: "ready", busy: "ready"}
    assert not (data_dir / "tenants" / tenant_id / "uploads" / str(old)).exists()
    assert (data_dir / "tenants" / tenant_id / "uploads" / str(fresh) / "source").exists()


def test_worker_sweep_expires_abandoned_uploads_of_every_tenant(client, make_tenant, data_dir, monkeypatch):
    """No new create is needed: the worker's periodic pass sweeps all tenants."""
    from datetime import timedelta

    from video_studio import worker
    from video_studio.db import Upload, session_scope, utcnow

    monkeypatch.setattr(worker, "enqueue", lambda job_id: None)
    ids = []
    for name in ("sweep-a", "sweep-b"):
        tenant_id, h = make_tenant(name)
        up = client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": 10}, headers=h).json()
        client.patch(f"/v1/uploads/{up['id']}", content=b"abc", headers={**h, "Upload-Offset": "0"})
        with session_scope() as db:
            db.get(Upload, uuid.UUID(up["id"])).created_at = utcnow() - timedelta(days=2)
        ids.append((tenant_id, up["id"], h))
    worker.periodic_pass()
    for tenant_id, upload_id, h in ids:
        assert client.get(f"/v1/uploads/{upload_id}", headers=h).json()["status"] == "deleted"
        assert not (data_dir / "tenants" / tenant_id / "uploads" / upload_id).exists()


def _fake_finalize(calls: list, during=lambda upload_id: None, delay: float = 0.0):
    """Stand-in for ingest.finalize: records the call, runs `during` while 'checking', then moves the file."""
    import time

    from video_studio.ingest import MediaInfo

    def finalize(part, dest, _max_s):
        calls.append(part)
        during(part.parent.name)
        time.sleep(delay)
        part.replace(dest)
        return MediaInfo("mov", 4000, 640, 360, 30.0, "h264", "aac"), "c" * 64

    return finalize


def _received(client, h, size=10) -> str:
    up = client.post("/v1/uploads", json={"filename": "x.mp4", "size_bytes": size}, headers=h).json()
    client.patch(f"/v1/uploads/{up['id']}", content=b"x" * size, headers={**h, "Upload-Offset": "0"})
    return up["id"]


def test_complete_does_not_hold_the_row_lock_during_the_check(client, make_tenant, monkeypatch):
    """ffprobe, hashing and the S3 copy run outside the transaction; the row is marked completing meanwhile."""
    from sqlalchemy import select
    from sqlalchemy.exc import OperationalError

    from video_studio.db import Upload, session_scope

    seen: dict = {}

    def during(upload_id):
        with session_scope() as db:
            try:
                row = db.execute(
                    select(Upload).where(Upload.id == uuid.UUID(upload_id)).with_for_update(nowait=True)
                ).scalar_one()
                seen["status"] = row.status.value
            except OperationalError:
                seen["status"] = "locked"

    calls: list = []
    monkeypatch.setattr("video_studio.upload_api.finalize", _fake_finalize(calls, during))
    _, h = make_tenant("nolock")
    upload_id = _received(client, h)
    done = client.post(f"/v1/uploads/{upload_id}/complete", headers=h)
    assert done.status_code == 200 and done.json()["status"] == "ready", done.text
    assert seen == {"status": "completing"}


def test_concurrent_completes_run_the_check_once(client, make_tenant, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    calls: list = []
    monkeypatch.setattr("video_studio.upload_api.finalize", _fake_finalize(calls, delay=0.5))
    _, h = make_tenant("twice")
    upload_id = _received(client, h)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: client.post(f"/v1/uploads/{upload_id}/complete", headers=h), range(2)))
    codes = sorted(r.status_code for r in answers)
    assert codes == [200, 409], [r.text for r in answers]
    assert "being checked" in next(r.json()["detail"] for r in answers if r.status_code == 409)
    assert len(calls) == 1
    assert client.get(f"/v1/uploads/{upload_id}", headers=h).json()["status"] == "ready"
    assert client.post(f"/v1/uploads/{upload_id}/complete", headers=h).json()["status"] == "ready"


def test_failed_check_returns_the_upload_to_pending(client, make_tenant, monkeypatch, data_dir):
    """An unexpected error (ffprobe missing, S3 down) does not strand the upload in completing."""
    from video_studio.ingest import part_path

    def broken(part, dest, _max_s):
        part.replace(dest)
        raise RuntimeError("object store unavailable")

    monkeypatch.setattr("video_studio.upload_api.finalize", broken)
    tenant_id, h = make_tenant("retry")
    upload_id = _received(client, h)
    with pytest.raises(RuntimeError):
        client.post(f"/v1/uploads/{upload_id}/complete", headers=h)
    assert client.get(f"/v1/uploads/{upload_id}", headers=h).json()["status"] == "pending"
    assert part_path(data_dir, uuid.UUID(tenant_id), uuid.UUID(upload_id)).exists()


def test_completing_upload_cannot_be_deleted_and_stale_ones_recover(client, make_tenant, data_dir):
    from datetime import timedelta

    from video_studio.config import get_settings
    from video_studio.db import Upload, UploadStatus, session_scope, utcnow
    from video_studio.ingest import expire_uploads

    _, h = make_tenant("stuck")
    upload_id = _received(client, h)
    with session_scope() as db:
        row = db.get(Upload, uuid.UUID(upload_id))
        row.status, row.check_started_at = UploadStatus.COMPLETING, utcnow()
    assert client.delete(f"/v1/uploads/{upload_id}", headers=h).status_code == 409
    assert client.post(f"/v1/uploads/{upload_id}/complete", headers=h).status_code == 409
    with session_scope() as db:
        db.get(Upload, uuid.UUID(upload_id)).check_started_at = utcnow() - timedelta(hours=2)
    with session_scope() as db:
        expire_uploads(db, get_settings())
    assert client.get(f"/v1/uploads/{upload_id}", headers=h).json()["status"] == "pending"


@needs_ffmpeg
def test_idempotency_key_reused_with_different_caption_options_is_a_conflict(client, make_tenant, monkeypatch, video):
    _, h = make_tenant("idem-opts")
    up = upload(client, h, video)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    key = {**h, "Idempotency-Key": "opts"}
    body = {"source_upload_id": up["id"], "captions": {"style": "boxed"}}
    first = client.post("/v1/jobs", json=body, headers=key)
    assert first.status_code == 202
    assert client.post("/v1/jobs", json=body, headers=key).json()["id"] == first.json()["id"]
    clash = client.post("/v1/jobs", json={**body, "captions": {"style": "pop"}}, headers=key)
    assert clash.status_code == 409 and "caption options" in clash.json()["detail"]


@needs_ffmpeg
@pytest.mark.render
def test_upload_job_output_is_capped_at_the_plan_video_length(client, make_tenant, monkeypatch, video):
    from dataclasses import replace

    from video_studio import quotas

    monkeypatch.setitem(quotas.PLANS, "business", replace(quotas.PLANS["business"], max_video_seconds=2))
    _, h = make_tenant("cap-out")
    up = upload(client, h, video)
    opts = {"remove_silences": False, "remove_fillers": False, "zoom": False, "hook_title": False}
    job = client.post("/v1/jobs", json={"source_upload_id": up["id"], "captions": opts}, headers=h).json()
    job = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert 1800 <= job["result"]["duration_ms"] <= 2150
