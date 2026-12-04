"""Exercise clip requests from HTTP through the real queue and signed-in artifact access."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import typer
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vidmation.api.v1.jobs import router as job_router
from vidmation.api.v1.videos import router as video_router
from vidmation.auth.dependencies import require_active_user
from vidmation.cli.job import job_cancel
from vidmation.config.settings import get_settings
from vidmation.db.engine import get_engine, get_session
from vidmation.db.repos import JobRepo, VideoRepo
from vidmation.models.base import Base
from vidmation.models.channel import Channel
from vidmation.models.job import Job, JobStatus, JobType
from vidmation.models.user import User
from vidmation.models.video import Video, VideoStatus
from vidmation.pipeline.stages import STAGE_REGISTRY
from vidmation.queue.tasks import enqueue_retry, enqueue_video
from vidmation.queue.worker import JobWorker
from vidmation.scheduling.advanced import AdvancedScheduler
from vidmation.services.clipsmachine import jobs as clip_jobs
from vidmation.services.clipsmachine.engine import ClipResult
from vidmation.web.routes.api import router as legacy_job_router
from vidmation.web.routes.jobs import router as legacy_jobs_page
from vidmation.web.routes.videos import router as legacy_videos_page

OPTIONS = {"num_clips": 1, "min_duration": 1, "max_duration": 2}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDMATION_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("VIDMATION_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VIDMATION_OUTPUT_DIR", str(tmp_path / "output"))
    get_engine.cache_clear()
    get_settings.cache_clear()
    engine = get_engine()
    Base.metadata.create_all(engine)
    settings = get_settings()
    settings.output_dir.mkdir()
    with get_session() as db:
        owner = User(email="owner@example.test", password_hash="test")
        other = User(email="other@example.test", password_hash="test")
        db.add_all([owner, other])
        db.flush()
        channel = Channel(user_id=owner.id, name="Fixture", profile_path=str(tmp_path / "absent.yml"))
        db.add(channel)
        db.flush()
        source = Video(user_id=owner.id, channel_id=channel.id, topic_prompt="Source", status=VideoStatus.READY)
        db.add(source)
        db.flush()
        path = settings.output_dir / f"{source.id}_final.mp4"
        path.write_bytes(b"source fixture bytes")
        source.file_path = str(path)
        source_id, owner_id, other_id = source.id, owner.id, other.id
        db.commit()

    app = FastAPI()
    app.include_router(video_router)
    app.include_router(job_router)
    app.include_router(legacy_job_router, prefix="/legacy")
    app.include_router(legacy_jobs_page, prefix="/legacy/jobs")
    app.include_router(legacy_videos_page, prefix="/legacy/videos")
    identity = [owner_id]

    def auth():
        with get_session() as db:
            return db.get_one(User, identity[0])

    app.dependency_overrides[require_active_user] = auth
    with TestClient(app) as client:
        yield client, settings, source_id, path, identity, other_id
    engine.dispose()
    get_engine.cache_clear()
    get_settings.cache_clear()


def run_one(settings):
    worker = JobWorker(settings)
    job = worker._claim_next_job()
    assert job is not None
    worker._execute_job(job)
    return job.id


@pytest.fixture
def portrait(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Media tools are unavailable")
    path = tmp_path / "portrait.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=360x640:r=12:d=1.2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.2",
            "-vf",
            "drawbox=x=70:y=430:w=220:h=18:color=white:t=fill",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return path


def queue_clip(client, source_id):
    response = client.post(f"/videos/{source_id}/clips", json=OPTIONS)
    assert response.status_code == 202, response.text
    return response.json()


def test_owned_clip_job_publishes_only_verified_files(workspace, portrait, monkeypatch):
    client, settings, source_id, source, identity, other_id = workspace
    owner_id = identity[0]
    identity[0] = other_id
    assert client.post(f"/videos/{source_id}/clips", json=OPTIONS).status_code == 404
    identity[0] = owner_id
    assert client.post(f"/videos/{source_id}/clips", json=OPTIONS | {"source": str(source)}).status_code == 422

    requests = []

    def engine(req):
        requests.append(req)
        snapshot = Path(req.source)
        assert snapshot != source and snapshot.read_bytes() == source.read_bytes()
        assert (req.num_clips, req.min_duration, req.max_duration) == (1, 1, 2)
        result = Path(req.out_dir) / "from-engine.mp4"
        shutil.copyfile(portrait, result)
        return ClipResult("fixture", [str(result)], req.out_dir)

    monkeypatch.setattr(clip_jobs, "generate_clips", engine)
    queued = queue_clip(client, source_id)
    collection = f"/videos/{queued['video_id']}/clips"
    assert client.get(collection).status_code == 404
    assert run_one(settings) == queued["id"] and len(requests) == 1
    assert client.get(f"/jobs/{queued['id']}").json()["status"] == "completed"
    receipt = client.get(collection).json()
    clip = receipt["clips"][0]
    assert receipt["job_id"] == queued["id"] and clip["has_audio"]
    assert (clip["width"], clip["height"]) == (360, 640)
    downloaded = client.get(collection + "/1")
    assert hashlib.sha256(downloaded.content).hexdigest() == clip["sha256"]
    assert downloaded.content == portrait.read_bytes()
    assert client.post(f"/videos/{queued['video_id']}/export", json={"platform": "youtube"}).status_code == 409
    identity[0] = other_id
    assert client.get(collection).status_code == 404
    assert client.get(collection + "/1").status_code == 404


def test_missing_saved_request_fails_instead_of_marking_ready(workspace, monkeypatch):
    client, settings, source_id, _, _, _ = workspace
    with get_session() as db:
        job = Job(video_id=source_id, job_type=JobType.CLIP_FROM_SOURCE, status=JobStatus.QUEUED)
        db.add(job)
        db.commit()
        job_id = job.id
    monkeypatch.setattr(clip_jobs, "generate_clips", lambda *_: pytest.fail("Engine cannot run without a source plan"))
    assert run_one(settings) == job_id
    assert client.get(f"/jobs/{job_id}").json()["status"] == "failed"
    assert client.get(f"/videos/{source_id}").json()["status"] == "ready"


def test_source_fingerprint_is_rechecked_and_retry_reuses_it(workspace, portrait, monkeypatch):
    client, settings, source_id, source, _, _ = workspace
    baseline = source.read_bytes()
    first = queue_clip(client, source_id)
    source.write_bytes(b"changed source")
    with monkeypatch.context() as patch:
        patch.setattr(clip_jobs, "generate_clips", lambda *_: pytest.fail("Changed source must not reach engine"))
        assert run_one(settings) == first["id"]
    job = client.get(f"/jobs/{first['id']}").json()
    assert job["status"] == "failed" and "changed" in job["error_detail"]
    source.write_bytes(baseline)
    retried = client.post(f"/jobs/{first['id']}/retry")
    assert retried.status_code == 201
    retry = retried.json()
    assert retry["video_id"] == first["video_id"]
    assert client.post(f"/jobs/{first['id']}/retry").status_code == 409

    def escaped(req):
        return ClipResult("fixture", [str(portrait)], req.out_dir)

    monkeypatch.setattr(clip_jobs, "generate_clips", escaped)
    assert run_one(settings) == retry["id"]
    assert client.get(f"/jobs/{retry['id']}").json()["status"] == "failed"
    assert client.get(f"/videos/{first['video_id']}/clips").status_code == 404
    assert portrait.is_file()


def test_cancellation_during_render_cannot_publish(workspace, portrait, monkeypatch):
    client, settings, source_id, _, _, _ = workspace
    queued = queue_clip(client, source_id)

    def engine(req):
        result = Path(req.out_dir) / "late.mp4"
        shutil.copyfile(portrait, result)
        return ClipResult("fixture", [str(result)], req.out_dir)

    original = JobRepo.transition

    def cancel_at_completion(repo, job_id, expected, status, **changes):
        if status == JobStatus.COMPLETED:
            cancelled = client.post(f"/jobs/{queued['id']}/cancel")
            assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        return original(repo, job_id, expected, status, **changes)

    monkeypatch.setattr(JobRepo, "transition", cancel_at_completion)
    monkeypatch.setattr(clip_jobs, "generate_clips", engine)
    assert run_one(settings) == queued["id"]
    assert client.get(f"/jobs/{queued['id']}").json()["status"] == "cancelled"
    assert client.get(f"/videos/{queued['video_id']}/clips").status_code == 404
    attempt = clip_jobs.attempt_directory(settings, queued["video_id"], queued["id"])
    assert not (attempt / "clips").exists()


def test_standard_pipeline_never_runs_source_clipping():
    assert "clip_source" not in {name for name, _ in STAGE_REGISTRY}


def test_clip_jobs_stay_on_the_owned_api(workspace):
    client, _, source_id, _, _, _ = workspace
    receipt = queue_clip(client, source_id)
    job_path = f"/legacy/jobs/{receipt['id']}"
    assert client.get(job_path + "/progress").json() == {"error": "Job not found"}
    assert client.post(job_path + "/cancel").json() == {"error": "Job not found"}
    assert client.post(job_path + "/retry").json() == {"error": "Job not found"}
    assert client.get(job_path).status_code == 404
    assert client.get(f"/legacy/videos/{receipt['video_id']}").status_code == 404
    with pytest.raises(typer.Exit):
        job_cancel(receipt["id"])
    with pytest.raises(ValueError, match="signed-in API"):
        enqueue_retry(receipt["id"])
    with pytest.raises(ValueError, match="signed-in API"):
        enqueue_video("Bypass", job_type=JobType.CLIP_FROM_SOURCE)
    with pytest.raises(ValueError, match="individual rendered video"):
        AdvancedScheduler().schedule_video(receipt["video_id"], datetime.now(timezone.utc), channel_id="fixture")
    with get_session() as db:
        assert not JobRepo(db).list_all(include_clips=False)
        assert [video.id for video in VideoRepo(db).list_all(include_clips=False)] == [source_id]
        assert db.get_one(Job, receipt["id"]).status == JobStatus.QUEUED
