from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vidmation.config.settings import Settings
from vidmation.db.repos import ChannelRepo, JobRepo, VideoRepo
from vidmation.models.base import Base
from vidmation.models.job import JobStatus, JobType
from vidmation.models.video import VideoStatus
from vidmation.pipeline import orchestrator
from vidmation.queue import worker
from vidmation.services.youtube import auth, uploader


@pytest.fixture
def queue(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    for module in (worker, orchestrator):
        monkeypatch.setattr(module, "get_session", sessions)
    settings = Settings(data_dir=tmp_path)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"approved fixture media")
    profile = tmp_path / "profile.yml"
    profile.write_text("name: Pocket File Lab\n")
    with sessions() as session:
        channel = ChannelRepo(session).create(name="Pocket File Lab", youtube_channel_id="UC_test_channel")
        channel_id = channel.id

    def enqueue():
        with sessions() as session:
            row = VideoRepo(session).create(
                channel_id=channel_id,
                topic_prompt="ZIP demo",
                title="Why Did My ZIP Get Bigger?",
                description="Approved description",
                tags=["ZIP"],
                script_json={"contains_synthetic_media": True},
                file_path=str(video),
                status=VideoStatus.READY,
            )
            job = JobRepo(session).create(video_id=row.id, job_type=JobType.UPLOAD_ONLY)
            return row.id, job.id

    yield SimpleNamespace(
        sessions=sessions,
        runner=worker.JobWorker(settings),
        enqueue=enqueue,
        channel_id=channel_id,
        profile=profile,
        video=video,
    )
    engine.dispose()


@pytest.fixture
def fake_youtube(queue, monkeypatch):
    with queue.sessions() as session:
        channel = ChannelRepo(session).get(queue.channel_id)
        channel.profile_path = str(queue.profile)
        session.commit()
    calls = []
    state = {"channel": "UC_test_channel", "privacy": "private"}

    class FakeUploader:
        def upload(self, **kwargs):
            calls.append(kwargs)
            return "PrivateID01"

        def get_video_details(self, video_id):
            assert video_id == "PrivateID01"
            return {"snippet": {"channelId": state["channel"]}, "status": {"privacyStatus": state["privacy"]}}

    def credentials(channel_id, client_secret_path, *, interactive):
        assert channel_id == queue.channel_id
        assert interactive is False
        return object()

    monkeypatch.setattr(auth, "get_credentials_for_channel", credentials)
    monkeypatch.setattr(auth, "fetch_youtube_channel_info", lambda creds: {"id": state["channel"]})
    monkeypatch.setattr(uploader, "YouTubeUploader", lambda credentials: FakeUploader())
    return SimpleNamespace(calls=calls, state=state)


@pytest.mark.parametrize("profile_visibility", [None, "private", "unlisted", "public"])
def test_owned_render_uploads_privately_once_across_jobs(queue, fake_youtube, profile_visibility):
    if profile_visibility is not None:
        queue.profile.write_text(f"name: Pocket File Lab\nyoutube:\n  visibility: {profile_visibility}\n")
    for _ in range(2):
        video_id, job_id = queue.enqueue()
        job = queue.runner._claim_next_job()
        assert job.id == job_id
        queue.runner._execute_job(job)
        with queue.sessions() as session:
            video = VideoRepo(session).get(video_id)
            assert video.status == VideoStatus.UPLOADED
            assert video.youtube_video_id == "PrivateID01"
            assert video.youtube_url == "https://www.youtube.com/watch?v=PrivateID01"
            assert JobRepo(session).get(job_id).status == JobStatus.COMPLETED
    call, = fake_youtube.calls
    assert call["visibility"] == "private"
    assert call["description"] == "Approved description"
    assert call["video_path"] == Path(queue.video)
    assert call["contains_synthetic_media"] is True
    assert "publish_at" not in call


def test_worker_rejects_a_different_authenticated_channel(queue, fake_youtube):
    fake_youtube.state["channel"] = "UC_wrong_channel"
    video_id, job_id = queue.enqueue()
    queue.runner._execute_job(queue.runner._claim_next_job())
    with queue.sessions() as session:
        job = JobRepo(session).get(job_id)
        assert job.status == JobStatus.FAILED
        assert "does not match" in job.error_detail
        assert VideoRepo(session).get(video_id).status == VideoStatus.READY
    assert fake_youtube.calls == []


def test_visibility_readback_failure_prevents_completion_and_reupload(queue, fake_youtube):
    fake_youtube.state["privacy"] = "public"
    for _ in range(2):
        _, job_id = queue.enqueue()
        queue.runner._execute_job(queue.runner._claim_next_job())
        with queue.sessions() as session:
            job = JobRepo(session).get(job_id)
            assert job.status == JobStatus.FAILED
            assert "different video visibility" in job.error_detail
    assert len(fake_youtube.calls) == 1


def test_new_render_job_has_a_work_directory(queue, monkeypatch):
    def first_stage(context, settings):
        (context.work_dir / "script.json").write_text("{}")
        context.script = {"title": context.topic}

    monkeypatch.setattr(worker, "STAGE_REGISTRY", [("script_generation", first_stage)])
    with queue.sessions() as session:
        video = VideoRepo(session).create(
            channel_id=queue.channel_id,
            topic_prompt="New script",
        )
        job = JobRepo(session).create(video_id=video.id, job_type=JobType.SCRIPT_ONLY)
        job_id, video_id = job.id, video.id

    queue.runner._execute_job(queue.runner._claim_next_job())
    with queue.sessions() as session:
        assert JobRepo(session).get(job_id).status == JobStatus.COMPLETED
    assert (queue.runner.settings.data_dir / "work" / video_id / "script.json").is_file()


def test_worker_rejects_legacy_external_render_path_for_tenant(queue, fake_youtube):
    video_id, job_id = queue.enqueue()
    with queue.sessions() as session:
        VideoRepo(session).get(video_id).user_id = "test-user"
        session.commit()

    queue.runner._execute_job(queue.runner._claim_next_job())
    with queue.sessions() as session:
        job = JobRepo(session).get(job_id)
        assert job.status == JobStatus.FAILED
        assert "generated render" in job.error_detail
    assert fake_youtube.calls == []


def test_insert_sends_explicit_synthetic_media_disclosure(queue, monkeypatch):
    request = SimpleNamespace(next_chunk=lambda: (None, {"id": "PrivateID01"}))
    inserts = []

    def insert(**kwargs):
        inserts.append(kwargs)
        return request

    service = SimpleNamespace(videos=lambda: SimpleNamespace(insert=insert))
    monkeypatch.setattr(uploader, "build", lambda *args, **kwargs: service)
    client = uploader.YouTubeUploader(credentials=object())

    assert client.upload(queue.video, "ZIP", "Description", contains_synthetic_media=True) == "PrivateID01"
    payload, = inserts
    assert payload["body"]["status"] == {
        "privacyStatus": "private",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": True,
    }
