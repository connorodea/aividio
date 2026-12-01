"""One-time partner links through the mounted API, real tenancy, and the native import queue."""

import hashlib
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import pytest
from sqlalchemy import func, select

from tests.upload_fixtures import needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import Job, StudioPartnerHandoff, StudioProject, session_scope, utcnow
from video_studio.render import RenderError
from video_studio.studio import jobs
from video_studio.studio.import_source import source_url

ISSUE = "/v1/descript/edit_in_descript/schema"
PREVIEW = "/v1/studio/partner-handoffs/preview"
REDEEM = "/v1/studio/partner-handoffs/import"
SOURCE = "https://media.example.com/private-path/voice.wav?signature=test-only-secret"


@pytest.fixture
def partner(make_tenant, monkeypatch):
    partner_id, auth = make_tenant("Audio service")
    monkeypatch.setattr(get_settings(), "descript_partner_hosts", {UUID(partner_id): {"media.example.com"}})
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    return partner_id, auth


def body(drive, uri=SOURCE, **kwargs):
    return {
        "partner_drive_id": drive,
        "project_schema": {
            "schema_version": "1.0.0",
            "files": [{"uri": uri, **kwargs}],
        },
    }


def issue(client, partner, **fields):
    drive, auth = partner
    response = client.post(ISSUE, headers=auth, json=body(drive, **fields))
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json().keys() == {"url"}
    url = urlsplit(response.json()["url"])
    assert url.path == "/partner-import" and not url.query
    assert url.fragment.startswith("partner_import=")
    return {"nonce": url.fragment.split("=")[1]}


def digest(token):
    return hashlib.sha256(token["nonce"].encode()).hexdigest()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("codecs", "extension", "accepted"),
    [
        (("aac",), "m4a", True),
        (("alac",), "m4a", False),
        (("pcm_s16le",), "wav", False),
        (("aac", "alac"), "m4a", False),
        (("aac", "aac"), "m4a", False),
        (("alac", "aac"), "m4a", False),
    ],
)
def test_partner_m4a_accepts_verified_aac_and_preserves_original_bytes(
    client, partner, make_tenant, monkeypatch, tmp_path, codecs, extension, accepted
):
    from tests.test_descript_import import _asr
    from video_studio.db import JobStatus, StudioUsage, Upload
    from video_studio.ingest import source_path
    from video_studio.jobs import execute

    media = tmp_path / f"test.{extension}"
    tracks = []
    for index, codec in enumerate(codecs):
        tracks.extend(["-map", "0:a:0", f"-c:a:{index}", codec])
    if len(codecs) == 2:
        tracks.extend(["-disposition:a:0", "0", "-disposition:a:1", "default"])
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:duration=2",
            *tracks,
            str(media),
        ],
        check=True,
    )
    data = media.read_bytes()
    token = issue(client, partner, uri="https://media.example.com/interview.m4a")
    drive, auth = make_tenant("M4A recipient")
    receipt = client.post(REDEEM, headers=auth, json={**token, "drive_id": drive})
    assert receipt.status_code == 201
    pid = UUID(receipt.json()["project_id"])
    with session_scope() as db:
        jid = db.scalars(select(Job.id).where(Job.tenant_id == UUID(drive))).one()
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=data)))
    _asr(monkeypatch, lambda *args: ([], "en"))
    expected = JobStatus.SUCCEEDED if accepted else JobStatus.FAILED
    assert execute(jid, get_settings(), None, False) == expected
    with session_scope() as db:
        row = db.get_one(StudioProject, pid)
        count = db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid))
        if accepted:
            upload = db.get_one(Upload, row.upload_id)
            assert (upload.container, upload.filename, count) == ("mov", "Recording.m4a", 1)
            assert source_path(get_settings().data_dir, row.tenant_id, upload.id).read_bytes() == data
        else:
            assert row.upload_id is None and count == 0
    assert client.get(f"/v1/studio/projects/{pid}", headers=partner[1]).status_code == 404


def test_issue_preview_confirm_ownership_and_spent_link(client, partner, make_tenant):
    before = utcnow()
    token = issue(client, partner, name="Jane's studio recording", start_offset={"seconds": 0})
    second = issue(client, partner)
    assert token != second
    assert client.get("/openapi.json").json()["paths"][ISSUE]["post"]["operationId"] == "postEditInDescriptSchema"
    with session_scope() as db:
        row = db.get_one(StudioPartnerHandoff, digest(token))
        assert before + timedelta(hours=3) <= row.expires_at <= utcnow() + timedelta(hours=3)
        assert row.sealed_source.startswith("v1:") and SOURCE not in row.sealed_source
        assert db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == UUID(partner[0]))) == 0
    drive, auth = make_tenant("Editing room")
    assert client.post(PREVIEW, json=token).status_code == 401
    confirmation = {**token, "drive_id": drive, "folder": "/Audio"}
    assert client.post(REDEEM, json=confirmation).status_code == 401
    for _ in range(2):
        preview = client.post(PREVIEW, headers=auth, json=token)
        assert preview.json() == {"name": "Jane's studio recording", "drive_id": drive, "drive_name": "Editing room"}
    assert client.post(REDEEM, headers=partner[1], json=confirmation).status_code == 409
    assert client.post(REDEEM, headers=auth, json={**confirmation, "folder": "../foreign"}).status_code == 400
    created = client.post(REDEEM, headers=auth, json=confirmation)
    assert created.status_code == 201, created.text
    project_id = created.json()["project_id"]
    assert client.get(f"/v1/studio/projects/{project_id}", headers=partner[1]).status_code == 404
    assert client.get(f"/v1/studio/projects/{project_id}", headers=auth).json()["folder"] == "/Audio"
    for identity, headers in ((drive, auth), partner):
        response = client.post(REDEEM, headers=headers, json={**token, "drive_id": identity})
        assert response.status_code == 404 and project_id not in response.text
        assert client.post(PREVIEW, headers=headers, json=token).status_code == 404
    assert client.post(PREVIEW, headers=auth, json=second).json()["name"] == "Recording"
    with session_scope() as db:
        assert not db.get(StudioPartnerHandoff, digest(token))
        job = db.scalars(select(Job).where(Job.tenant_id == UUID(drive))).one()
        assert job.options["_partner_drive"] == partner[0]
        assert job.options["filename"] == "Jane's studio recording.wav"
        assert source_url(UUID(drive), job.options) == SOURCE
        assert "test-only-secret" not in json.dumps(job.options)
        jid = job.id
    native = client.get(f"/v1/jobs/{jid}", headers=auth)
    assert SOURCE not in native.text and "_partner_drive" not in native.text


def test_grants_scope_revocation_expiry_and_source_validation(client, partner, make_tenant):
    other_id, other = make_tenant()
    request = body(partner[0])
    for drive, auth in ((partner[0], other), (other_id, other), (other_id, partner[1])):
        assert client.post(ISSUE, headers=auth, json={**request, "partner_drive_id": drive}).status_code == 403
    assert client.post(ISSUE, json=request).status_code == 401
    invalid_sources = [
        "https://untrusted.example.com/a.wav",
        "https://media.example.com.other.example/a.wav",
        "https://name@media.example.com/a.wav",
        "https://media.example.com:444/a.wav",
        "https://media.example.com/a.wav#fragment",
        "https://media.example.com/raw.aac",
    ]
    schemas = [
        *[body(partner[0], uri)["project_schema"] for uri in invalid_sources],
        {**request["project_schema"], "files": request["project_schema"]["files"] * 2},
        {**request["project_schema"], "source_id": "external-export"},
        {**request["project_schema"], "schema_version": "2.0"},
        *[
            body(partner[0], **fields)["project_schema"]
            for fields in (
                {"start_offset": {"seconds": 0.1}},
                {"name": "bad/name.wav"},
                {"name": None},
            )
        ],
    ]
    for schema in schemas:
        res = client.post(ISSUE, headers=partner[1], json={**request, "project_schema": schema})
        assert res.status_code == 400 and "test-only-secret" not in res.text
    token = issue(client, partner)
    with session_scope() as db:
        db.get_one(StudioPartnerHandoff, digest(token)).expires_at = utcnow() - timedelta(seconds=1)
    assert client.post(REDEEM, headers=other, json={**token, "drive_id": other_id}).status_code == 404
    new_token = issue(client, partner)
    with session_scope() as db:
        assert db.get(StudioPartnerHandoff, digest(token)) is None
    get_settings().descript_partner_hosts.clear()
    assert client.post(PREVIEW, headers=other, json=new_token).status_code == 404
    assert client.post(REDEEM, headers=other, json={**new_token, "drive_id": other_id}).status_code == 404


def test_two_workspaces_concurrently_redeem_one_project(client, partner, make_tenant):
    token = issue(client, partner)
    recipients = [make_tenant(), make_tenant()]
    gate = threading.Barrier(2)

    def redeem(recipient):
        drive, auth = recipient
        gate.wait(timeout=8)
        return client.post(REDEEM, headers=auth, json={**token, "drive_id": drive})

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(redeem, recipients))
    assert sorted(r.status_code for r in responses) == [201, 404]
    with session_scope() as db:
        owners = [UUID(drive) for drive, _ in recipients]
        count = db.scalar(select(func.count()).select_from(StudioProject).where(StudioProject.tenant_id.in_(owners)))
        assert count == 1


def test_quota_failure_preserves_link(client, partner, make_tenant, monkeypatch):
    from video_studio import usage

    token = issue(client, partner)
    drive, auth = make_tenant()
    confirmation = {**token, "drive_id": drive}
    from types import SimpleNamespace

    with monkeypatch.context() as patch:
        patch.setattr(
            usage, "admit", lambda *_: SimpleNamespace(allowed=False, reason="Import limit", retry_after_s=60)
        )
        assert client.post(REDEEM, headers=auth, json=confirmation).status_code == 429
    assert client.post(REDEEM, headers=auth, json=confirmation).status_code == 201


def test_worker_checks_each_partner_redirect_before_requesting_it(partner, tmp_path, monkeypatch):
    seen = []

    def transport(request):
        seen.append((request.headers["Host"], request.headers["User-Agent"]))
        return httpx.Response(302, headers={"location": "https://other.example.com/dest?signature=test-only-secret"})

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(transport))
    with pytest.raises(RenderError, match="partner source host is unavailable"):
        jobs._get(SOURCE, tmp_path / "download", 999, partner_id=UUID(partner[0]))
    assert seen == [("media.example.com", "Descriptbot/1.0 (Video Studio)")]
    get_settings().descript_partner_hosts.clear()
    with pytest.raises(RenderError, match="partner source host is unavailable"):
        jobs._get(SOURCE, tmp_path / "download", 999, partner_id=UUID(partner[0]))
    assert len(seen) == 1


@pytest.mark.parametrize("outcome", ["arrived", "expired", "cancelled", "revoked", "exhausted"])
def test_partner_storage_propagation_uses_the_same_durable_job(client, partner, make_tenant, monkeypatch, outcome):
    from tests.test_descript_import import _asr, _wav
    from video_studio.db import JobStatus, StudioUsage, Upload
    from video_studio.jobs import RetryableJobError, execute, requeue_lost

    token = issue(client, partner)
    drive, auth = make_tenant("Delayed partner file")
    receipt = client.post(REDEEM, headers=auth, json={**token, "drive_id": drive})
    assert receipt.status_code == 201, receipt.text
    project_id = UUID(receipt.json()["project_id"])
    with session_scope() as db:
        jid = db.scalars(select(Job.id).where(Job.tenant_id == UUID(drive))).one()

    calls = []

    def fetch(request):
        calls.append(request.headers["host"])
        return httpx.Response(200, content=_wav()) if outcome == "arrived" and len(calls) > 1 else httpx.Response(404)

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    _asr(monkeypatch, lambda *args: ([], "en"))
    with pytest.raises(RetryableJobError, match="partner media file"):
        execute(jid, get_settings(), None, False)
    with session_scope() as db:
        job = db.get_one(Job, jid)
        assert job.status == JobStatus.QUEUED and job.stage == "awaiting_partner_source" and job.attempts == 1
        assert "test-only-secret" not in job.error
        assert db.get_one(StudioProject, project_id).upload_id is None
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0
        if outcome == "expired":
            job.started_at = utcnow() - timedelta(minutes=31)
        # Recover a lost broker notification through the real queued-job sweep.
        job.heartbeat_at = utcnow() - timedelta(minutes=12)
        job.created_at = job.heartbeat_at
    assert jid in requeue_lost()
    assert client.post(REDEEM, headers=auth, json={**token, "drive_id": drive}).status_code == 404
    if outcome == "revoked":
        get_settings().descript_partner_hosts.clear()
    if outcome == "cancelled":
        assert client.delete(f"/v1/descript/jobs/{jid}", headers=auth).status_code == 204
    expected_calls = 2 if outcome == "arrived" else 1
    if outcome == "exhausted":
        for _ in range(get_settings().max_retries - 1):
            with pytest.raises(RetryableJobError):
                execute(jid, get_settings(), None, False)
        expected_calls = get_settings().max_retries + 1
    expected = {"arrived": JobStatus.SUCCEEDED, "cancelled": JobStatus.CANCELLED}.get(outcome, JobStatus.FAILED)
    assert execute(jid, get_settings(), None, True) == expected
    assert execute(jid, get_settings(), None, True) == expected  # late broker redelivery
    assert len(calls) == expected_calls
    with session_scope() as db:
        assert (
            db.scalar(select(func.count()).select_from(StudioProject).where(StudioProject.tenant_id == UUID(drive)))
            == 1
        )
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == UUID(drive))) == int(
            outcome == "arrived"
        )
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == int(
            outcome == "arrived"
        )
