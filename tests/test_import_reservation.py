"""Durable import identity across concurrent admission, failed jobs and worker restarts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from video_studio import worker
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, StudioProject, Upload, UploadStatus, session_scope
from video_studio.render import RenderError
from video_studio.studio import import_reservation, jobs

PATH = "/v1/studio/media/import"
BODY = {"url": "https://media.example.com/episode.wav?signature=fixture-only"}


def test_concurrent_same_key_allocates_one_project(client, make_tenant, monkeypatch):
    tenant, auth = make_tenant()
    headers = {**auth, "Idempotency-Key": "one-source"}
    barrier = Barrier(2)
    enqueued = []
    monkeypatch.setattr(worker, "enqueue", enqueued.append)

    def submit():
        barrier.wait(timeout=20)
        response = client.post(PATH, headers=headers, json=BODY)
        assert response.status_code == 202, response.text
        return response.json()["id"]

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(lambda _: submit(), range(2)))
    assert ids == [str(enqueued[0])] * 2 and len(enqueued) == 1
    conflicting = client.post(
        PATH,
        headers=headers,
        json={**BODY, "name": "Different"},
    )
    assert conflicting.status_code == 409
    with session_scope() as db:
        projects = db.scalars(select(StudioProject).where(StudioProject.tenant_id == UUID(tenant))).all()
        assert len(projects) == 1 and projects[0].name == "episode"
        assert db.get_one(Job, UUID(ids[0])).options[import_reservation.RESERVATION] == str(projects[0].id)


def test_worker_restart_after_attachment_uses_winning_asset(client, make_tenant, monkeypatch, tmp_path):
    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda job_id: None)
    job_id = UUID(client.post(PATH, headers=headers, json=BODY).json()["id"])
    with session_scope() as db:
        job = db.get_one(Job, job_id)
        job.status, job.attempts = JobStatus.RUNNING, 1
        source = Upload(
            id=uuid4(),
            tenant_id=UUID(tenant),
            filename="episode.wav",
            size_bytes=44102,
            status=UploadStatus.READY,
            duration_ms=1378,
        )
        db.add(source)
        db.flush()
        import_reservation.attach(db, job, source.id)
        expected = str(source.id)
        db.expunge(job)
    with session_scope() as db:
        db.get_one(Job, job_id).attempts = 2
    with pytest.raises(RenderError, match="no longer current"), session_scope() as db:
        import_reservation.attach(db, job, UUID(expected))
    with session_scope() as db:
        restarted = db.get_one(Job, job_id)
        db.expunge(restarted)
    monkeypatch.setattr(jobs, "_get", lambda *args: pytest.fail("downloaded an already attached source"))
    ctx = jobs.Context(restarted, get_settings(), tmp_path, lambda _: None, lambda: False, lambda *_: None, 10000)
    result = jobs.run_import(ctx)
    assert (result["upload_id"], result["media_ms"], result["size_bytes"]) == (expected, 1378, 44102)
    info = client.get(f"/v1/descript/projects/{result['project_id']}", headers=headers).json()
    assert info["media_files"] == {"episode.wav": {"type": "audio", "duration": 1.378}}


@pytest.mark.parametrize(
    "value",
    [
        "file:///tmp",
        "https://name@studio.example",
        "https://studio.example/path",
        "https://studio.example:bad",
        "https://studio.example?q=1",
    ],
)
def test_invalid_studio_web_origin(value):
    with pytest.raises(ValidationError):
        Settings(studio_web_origin=value)


def test_project_links_use_configured_web_origin():
    assert Settings(studio_web_origin="https://studio.example/").web_origin == "https://studio.example"
    assert Settings(public_base_url="http://127.0.0.1:8000").web_origin == "http://localhost:3100"
    assert Settings(public_base_url="https://studio.example").web_origin == "https://studio.example"
