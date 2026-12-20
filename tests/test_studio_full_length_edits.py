"""A requested edit is exported to its end or visibly refused before rendering."""

from uuid import UUID

import pytest
from sqlalchemy import func, select

from tests.upload_fixtures import make_video, needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, session_scope
from video_studio.jobs import execute


@needs_ffmpeg
@pytest.mark.parametrize("publish", [False, True])
def test_owned_complete_cut_limit_is_checked_at_admission_and_execution(
    client, make_tenant, monkeypatch, tmp_path, publish
):
    tenant, auth = make_tenant(plan="free")
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    source = make_video(tmp_path / "episode.mp4", 65.0, "160x96")
    media = client.post(
        "/v1/studio/media", headers=auth, files={"file": (source.name, source.read_bytes(), "video/mp4")}
    )
    assert media.status_code == 201, media.text
    pid = media.json()["id"]
    route = "/v1/descript/jobs/publish" if publish else f"/v1/studio/projects/{pid}/render"
    request = {"project_id": pid} if publish else {}
    denied = client.post(route, headers=auth, json=request)
    assert denied.status_code == 422 and "60 seconds" in denied.text
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == UUID(tenant))) == 0

    settings = get_settings()
    monkeypatch.setattr(settings, "resolve_enabled", False)
    monkeypatch.setattr(settings, "studio_full_length_edit_tenants", frozenset([UUID(tenant)]))
    with session_scope() as db:
        db.get_one(StudioProject, UUID(pid)).transcript = {"language": "en", "words": [["Ending.", 63500, 64400]]}
    accepted = client.post(route, headers=auth, json=request)
    assert accepted.status_code == (201 if publish else 202), accepted.text
    jid = UUID(accepted.json()["job_id" if publish else "id"])
    assert execute(jid, settings, None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        assert abs(db.get_one(Job, jid).result["duration_ms"] - 65000) < 100
    status = client.get(f"/v1/jobs/{jid}/files", headers=auth)
    assert status.status_code == 200
    captions = client.get(status.json()["files"]["transcript.vtt"], headers=auth)
    assert captions.status_code == 200 and "00:01:03.500" in captions.text and "Ending." in captions.text

    later = client.post(route, headers=auth, json=request)
    assert later.status_code == (201 if publish else 202), later.text
    next_id = UUID(later.json()["job_id" if publish else "id"])
    monkeypatch.setattr(settings, "studio_full_length_edit_tenants", frozenset())
    assert execute(next_id, settings, None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert "60 seconds" in db.get_one(Job, next_id).error
