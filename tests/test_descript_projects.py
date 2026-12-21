import uuid
from datetime import datetime, timedelta

import pytest

from video_studio.db import ApiKey, Job, JobStatus, StudioProject, Upload, UploadStatus, session_scope, utcnow

pytestmark = pytest.mark.db
BASE = "/v1/descript"


def seed_project(tenant_id, **fields):
    with session_scope() as db:
        project = StudioProject(tenant_id=uuid.UUID(tenant_id), name="Board cut", **fields)
        db.add(project)
        db.flush()
        return str(project.id)


def seed_upload(tenant_id, status=UploadStatus.READY):
    with session_scope() as db:
        upload = Upload(
            tenant_id=uuid.UUID(tenant_id),
            filename="interview.m4a",
            size_bytes=200,
            duration_ms=3250,
            status=status,
        )
        db.add(upload)
        db.flush()
        return upload.id


def test_status_identifies_only_the_authenticated_workspace(client, make_tenant):
    for name in ["Audio lab", "Clip desk"]:
        tenant_id, key = make_tenant(name)
        response = client.get(f"{BASE}/status", headers=key)
        assert response.status_code == 200
        assert response.json() == {"drive_id": tenant_id, "drive_name": name, "api_version": "1.2"}


def test_status_and_project_require_active_key(client, make_tenant):
    tenant_id, revoked = make_tenant()
    project_id = seed_project(tenant_id)
    with session_scope() as db:
        db.query(ApiKey).filter_by(tenant_id=uuid.UUID(tenant_id)).update({"revoked_at": utcnow()})
    for path in ("/status", f"/projects/{project_id}"):
        for headers in ({}, {"Authorization": "Bearer invalid"}, revoked):
            response = client.get(f"{BASE}{path}", headers=headers)
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"
            assert response.json()["error"] == "unauthorized"


def test_detail_separates_source_and_edited_duration(client, make_tenant):
    tenant_id, key = make_tenant()
    upload_id = seed_upload(tenant_id)
    created = client.post(
        "/v1/studio/projects",
        headers=key,
        json={"upload_id": str(upload_id), "name": "Interview", "folder": "/Clients/Lab"},
    )
    assert created.status_code == 201
    project_id = created.json()["id"]
    with session_scope() as db:
        project = db.get_one(StudioProject, uuid.UUID(project_id))
        project.edl = {"source_duration_ms": 3250, "duration_ms": 1250}
        project.transcript = {"words": [{"text": "private phrase"}]}

    response = client.get(f"{BASE}/projects/{project_id}", headers=key)
    assert response.status_code == 200
    body = response.json()
    for field in ("created_at", "updated_at"):
        assert datetime.fromisoformat(body.pop(field)).utcoffset() == timedelta(0)
    assert body == {
        "id": project_id,
        "name": "Interview",
        "drive_id": tenant_id,
        "folder_path": "Clients/Lab",
        "media_files": {"interview.m4a": {"type": "audio", "duration": 3.25}},
        "compositions": [{"id": project_id, "name": "Interview", "duration": 1.25, "media_type": "audio"}],
        "publishes": [],
    }


def test_root_project_without_source_omits_optional_fields(client, make_tenant):
    tenant_id, key = make_tenant()
    project_id = seed_project(tenant_id)
    response = client.get(f"{BASE}/projects/{project_id}", headers=key)
    assert response.status_code == 200
    body = response.json()
    assert "folder_path" not in body
    assert body["media_files"] == {}
    assert body["compositions"] == [{"id": project_id, "name": "Board cut"}]
    assert body["publishes"] == []


def test_foreign_deleted_and_missing_project_have_same_response(client, make_tenant):
    mine, key = make_tenant("mine")
    theirs, _ = make_tenant("theirs")
    ids = [seed_project(theirs), seed_project(mine, deleted_at=utcnow()), str(uuid.uuid4())]
    responses = [client.get(f"{BASE}/projects/{project_id}", headers=key) for project_id in ids]
    assert all(r.status_code == 404 for r in responses)
    assert responses[0].json() == responses[1].json() == responses[2].json()
    invalid = client.get(f"{BASE}/projects/invalid", headers=key)
    assert invalid.status_code == 400
    assert set(invalid.json()) == {"error", "message"}


def test_project_lacks_media_for_foreign_or_unready_uploads(client, make_tenant):
    mine, key = make_tenant()
    theirs, _ = make_tenant()
    for upload_id in [seed_upload(theirs), seed_upload(mine, UploadStatus.PENDING)]:
        project_id = seed_project(mine, upload_id=upload_id)
        result = client.get(f"{BASE}/projects/{project_id}", headers=key)
        assert result.status_code == 200
        assert result.json()["media_files"] == {}
        assert "media_type" not in result.json()["compositions"][0]


def test_project_reads_only_the_owners_retained_job_output(client, make_tenant):
    mine, key = make_tenant()
    theirs, _ = make_tenant()
    with session_scope() as db:
        job = Job(
            tenant_id=uuid.UUID(mine),
            topic="a private topic",
            kind="studio_render",
            status=JobStatus.SUCCEEDED,
            result={"file": "output.mp4", "duration_ms": 2450, "internal": "do not publish"},
        )
        db.add(job)
        db.flush()
        job_id = job.id
    project_id = seed_project(mine, source_job_id=job_id, duration_ms=2450)
    url = f"{BASE}/projects/{project_id}"
    result = client.get(url, headers=key)
    assert result.status_code == 200
    assert result.json()["media_files"] == {"output.mp4": {"type": "video", "duration": 2.45}}
    assert result.json()["compositions"][0]["media_type"] == "video"

    with session_scope() as db:
        db.get_one(Job, job_id).tenant_id = uuid.UUID(theirs)
    assert client.get(url, headers=key).json()["media_files"] == {}
    with session_scope() as db:
        row = db.get_one(Job, job_id)
        row.tenant_id = uuid.UUID(mine)
        row.purged_at = utcnow()
    assert client.get(url, headers=key).json()["media_files"] == {}
