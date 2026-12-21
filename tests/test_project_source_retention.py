from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from tests import test_owned_composition
from tests.upload_fixtures import needs_ffmpeg
from video_studio.config import get_settings
from video_studio.db import (
    Job,
    JobStatus,
    StudioProject,
    StudioProjectSource,
    Upload,
    UploadStatus,
    create_api_key,
    utcnow,
)
from video_studio.ingest import expire_uploads, source_path
from video_studio.quotas import READY_UPLOAD_TTL
from video_studio.studio import owned_composition as owned

pytestmark = [pytest.mark.db, needs_ffmpeg]
inputs = test_owned_composition.inputs
OLD = READY_UPLOAD_TTL + timedelta(days=1)


def _auth(service, tenant):
    with service.sessions.begin() as db:
        _, key = create_api_key(db, tenant)
    return {"Authorization": f"Bearer {key}"}


def _age(service, tenant):
    with service.sessions.begin() as db:
        for row in db.scalars(select(Upload).where(Upload.tenant_id == tenant)):
            row.completed_at = utcnow() - OLD


def _sweep(service, tenant):
    with service.sessions.begin() as db:
        return expire_uploads(db, get_settings(), tenant)


def test_named_originals_and_master_retained_until_project_delete(inputs, client):
    service, tenant, graph = inputs
    headers = _auth(service, tenant)
    receipt = service.admit(tenant, "Named originals", graph)
    url = f"/v1/descript/projects/{receipt.project_id}"
    _age(service, tenant)
    assert _sweep(service, tenant) == 0
    assert client.get(url, headers=headers).json()["media_files"] == {}
    with service.sessions() as db:
        reserved = db.scalars(
            select(StudioProjectSource).where(StudioProjectSource.project_id == receipt.project_id)
        ).all()
        assert len(reserved) == 2 and {row.pending_job_id for row in reserved} == {receipt.job_id}
    result = service.run(tenant, receipt.job_id, timeout_s=20)
    _age(service, tenant)
    assert _sweep(service, tenant) == 0
    inventory = client.get(url, headers=headers).json()["media_files"]
    assert inventory == {name: {"type": "video", "duration": 1.2} for name in ("red.mp4", "blue.mp4")}
    assert result["master_upload_id"] not in inventory
    assert client.delete(f"/v1/uploads/{graph.clips[0].asset_id}", headers=headers).status_code == 200
    assert list(client.get(url, headers=headers).json()["media_files"]) == ["red.mp4"]
    assert client.delete(f"/v1/studio/projects/{receipt.project_id}", headers=headers).status_code == 200
    assert _sweep(service, tenant) == 2  # Remaining original and master. Explicitly deleted original is already gone.
    assert not source_path(service.data_dir, tenant, UUID(result["master_upload_id"])).exists()


@pytest.mark.parametrize("abandoned", ["cancelled", "failed", "stale", "deleted-project"])
def test_unpublished_reservations_release_abandoned_uploads(inputs, abandoned):
    service, tenant, graph = inputs
    receipt = service.admit(tenant, "Unfinished", graph)
    _age(service, tenant)
    with service.sessions.begin() as db:
        job = db.get(Job, receipt.job_id)
        if abandoned == "deleted-project":
            db.get(StudioProject, receipt.project_id).deleted_at = utcnow()
        elif abandoned == "stale":
            job.created_at = utcnow() - OLD
            job.heartbeat_at = utcnow()  # A lost-message requeue can stamp this without an active worker.
        elif abandoned == "cancelled":
            job.cancel_requested = True
        else:
            job.status = JobStatus.FAILED
    assert _sweep(service, tenant) == 2


def test_legacy_primary_retained_and_foreign_references_ignored(inputs, client, make_tenant):
    service, tenant, graph = inputs
    a, b = (clip.asset_id for clip in graph.clips[:2])
    headers = _auth(service, tenant)
    response = client.post("/v1/studio/projects", headers=headers, json={"name": "Original", "upload_id": str(a)})
    assert response.status_code == 201
    native_id = response.json()["id"]
    other, other_headers = make_tenant("another project owner")
    bad_id = uuid4()
    with service.sessions.begin() as db:
        db.add(StudioProject(id=bad_id, name="Invalid link", tenant_id=UUID(other), upload_id=b))
        db.flush()
        db.add(StudioProjectSource(project_id=bad_id, upload_id=b, name="private.mp4"))
    assert client.get(f"/v1/descript/projects/{bad_id}", headers=other_headers).json()["media_files"] == {}
    assert list(client.get(f"/v1/descript/projects/{native_id}", headers=headers).json()["media_files"]) == ["blue.mp4"]
    _age(service, tenant)
    assert _sweep(service, tenant) == 1
    with service.sessions() as db:
        assert db.get(Upload, a).status == UploadStatus.READY
        assert db.get(Upload, b).status == UploadStatus.DELETED
    assert client.delete(f"/v1/uploads/{a}", headers=headers).status_code == 200
    assert client.get(f"/v1/descript/projects/{native_id}", headers=headers).json()["media_files"] == {}


def test_duplicate_source_names_roll_back_admission(inputs):
    service, tenant, graph = inputs
    with service.sessions.begin() as db:
        for row in db.scalars(select(Upload).where(Upload.tenant_id == tenant)):
            row.filename = "same.mp4"
    with pytest.raises(owned.CompositionError, match="filenames conflict"):
        service.admit(tenant, "Name conflict", graph)
    with service.sessions() as db:
        assert not db.scalars(select(StudioProject).where(StudioProject.tenant_id == tenant)).all()
        assert not db.scalars(select(Job).where(Job.tenant_id == tenant)).all()


def test_admission_and_sweeper_serialize_on_source_locks(inputs, monkeypatch):
    service, tenant, graph = inputs
    _age(service, tenant)
    locked, proceed = Event(), Event()
    pins = owned._pins

    def pause(db, tenant_id, plan):
        result = pins(db, tenant_id, plan)
        locked.set()
        assert proceed.wait(timeout=10)
        return result

    monkeypatch.setattr(owned, "_pins", pause)
    with ThreadPoolExecutor(1) as pool:
        creation = pool.submit(service.admit, tenant, "Concurrent", graph)
        try:
            assert locked.wait(timeout=10)
            assert _sweep(service, tenant) == 0
        finally:
            proceed.set()
        receipt = creation.result(timeout=10)
    assert _sweep(service, tenant) == 0
    service.cancel(tenant, receipt.job_id)
    assert _sweep(service, tenant) == 2
    with pytest.raises(owned.CompositionError, match="source unavailable"):
        service.admit(tenant, "Expired sources", graph)
