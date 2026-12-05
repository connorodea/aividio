"""Append owned sources to an existing edited project through the public import route."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select

from tests.test_descript_import import _asr, _wav
from tests.test_source_composition import _source, needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import (
    Job,
    JobStatus,
    StudioProject,
    StudioProjectSource,
    StudioUsage,
    Upload,
    UploadStatus,
    session_scope,
)
from video_studio.edit_ops import Word
from video_studio.ingest import source_path
from video_studio.jobs import RetryableJobError, execute
from video_studio.providers import netguard
from video_studio.studio import comp_import, jobs

POST = "/v1/descript/jobs/import/project_media"


@pytest.fixture
def project(make_tenant, monkeypatch):
    tenant, auth = make_tenant()
    tenant = UUID(tenant)
    data = _wav()
    with session_scope() as db:
        original = Upload(
            tenant_id=tenant,
            filename="Z original.wav",
            status=UploadStatus.READY,
            duration_ms=1000,
            size_bytes=len(data),
            received_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            has_audio=True,
            container="wav",
        )
        db.add(original)
        db.flush()
        path = source_path(get_settings().data_dir, tenant, original.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        p = StudioProject(
            tenant_id=tenant,
            name="Edited",
            folder="/Owned",
            upload_id=original.id,
            duration_ms=1000,
            transcript={"words": [["keep", 0, 500]]},
            edl={"duration_ms": 500},
        )
        db.add(p)
        db.flush()
        result = tenant, auth, p.id, original.id
    monkeypatch.setattr(worker, "enqueue", lambda *_: None)
    monkeypatch.setattr(netguard, "public_addresses", lambda *_: ["93.184.216.34"])
    return result


def body(pid, *names):
    return {
        "project_id": str(pid),
        "add_media": {n: {"url": f"https://fixture.test/{i}?sig=test-private"} for i, n in enumerate(names)},
    }


@needs_ffmpeg
def test_public_batch_adds_sources_without_changing_the_cut(client, make_tenant, project, tmp_path, monkeypatch):
    tenant, auth, pid, original = project
    _, foreign = make_tenant()
    headers = {**auth, "Idempotency-Key": "preserve-edits"}
    req = body(pid, "A.mp4", "B #2.wav")
    req.update(
        project_name="Ignored",
        folder_name="Unrelated",
        workspace_name="Personal",
        team_access="view",
        callback_url="https://callback.test/done?token=callback-private",
    )
    req["add_media"]["A.mp4"]["language"] = "fr"
    req["add_media"]["B #2.wav"]["language"] = "en"
    queued = client.post(POST, headers=headers, json=req)
    assert queued.status_code == 201, queued.text
    receipt = queued.json()
    jid = UUID(receipt["job_id"])
    assert receipt["project_id"] == str(pid) and receipt["drive_id"] == str(tenant)
    assert client.get(f"/v1/descript/jobs/{jid}", headers=foreign).status_code == 404
    assert client.post(POST, headers=foreign, json=req).status_code == 404
    assert client.get(f"/v1/descript/projects/{pid}", headers=auth).json()["media_files"].keys() == {"Z original.wav"}
    assert client.post(POST, headers=headers, json=req).json() == receipt
    assert (
        client.post(POST, headers=headers, json={**req, "callback_url": "https://callback.test/other"}).status_code
        == 409
    )
    assert client.post(POST, headers=auth, json=body(pid, "A.mp4")).status_code == 400
    captured = []
    _asr(monkeypatch, lambda wav, language, keep: (captured.append(language) or [Word(language, 0, 300)], language))
    files = [
        _source(tmp_path, "new.mp4", "blue", "size=90x160:rate=30", "libx264", 550, "1.2").path.read_bytes(),
        _wav(),
    ]
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(200, content=files[int(r.url.path[1:])]))
    )
    # A user may edit the project after the worker was queued.
    with session_scope() as db:
        p = db.get_one(StudioProject, pid)
        p.edl = {"duration_ms": 370}
        p.transcript = {"words": [["new edit", 0, 370]]}
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert sorted(captured) == ["en", "fr"]
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert client.post(POST, headers=headers, json=req).json() == receipt
    detail = client.get(f"/v1/descript/projects/{pid}", headers=auth).json()
    assert detail["name"] == "Edited" and detail["folder_path"] == "Owned"
    assert set(detail["media_files"]) == {"Z original.wav", "A.mp4", "B #2.wav"}
    assert detail["compositions"] == [{"name": "Edited", "id": str(pid), "duration": 0.37, "media_type": "audio"}]
    job = client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()
    assert "created_compositions" not in job["result"] and job["result"]["status"] == "success"
    assert set(job["result"]["media_status"]) == set(req["add_media"])
    assert client.get("/v1/descript/jobs", headers=auth, params={"project_id": str(pid)}).json()["data"][0] == job
    native = client.get(f"/v1/jobs/{jid}", headers=auth).json()
    assert "test-private" not in json.dumps(native) and "callback-private" not in json.dumps(native)
    for index, (name, uid) in enumerate(native["result"]["source_asset_ids"].items()):
        assert client.get(f"/v1/studio/projects/{pid}/sources/{uid}", headers=auth).json()["name"] == name
        assert client.get(f"/v1/studio/projects/{pid}/sources/{uid}", headers=foreign).status_code == 404
        assert source_path(get_settings().data_dir, tenant, UUID(uid)).read_bytes() == files[index]
        assert native["result"]["source_transcripts"][name]["words"] == [[req["add_media"][name]["language"], 0, 300]]
    with session_scope() as db:
        p = db.get_one(StudioProject, pid)
        assert (
            p.upload_id == original
            and p.duration_ms == 1000
            and p.edl == {"duration_ms": 370}
            and p.transcript == {"words": [["new edit", 0, 370]]}
        )
        entries = db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()
        assert len(entries) == 1 and entries[0].kind == "media_minutes"
        assert entries[0].quantity == pytest.approx(native["result"]["media_ms"] / 60000)
    assert client.post(POST, headers=auth, json=body(pid, "A.mp4")).status_code == 400

    # Use timings written by the actual media import worker in a second scripted cut.
    named = {"project_id": str(pid), "add_compositions": [{"name": "Bilingual intro", "clips": [{"media": "A.mp4"}]}]}
    made = client.post(POST, headers=auth, json=named)
    assert made.status_code == 201, made.text
    created_cut = client.get("/v1/descript/jobs/" + made.json()["job_id"], headers=auth).json()["result"][
        "created_compositions"
    ][0]["id"]
    exported = client.post(
        "/v1/descript/export/transcript",
        headers=auth,
        json={"project_id": str(pid), "composition_id": created_cut, "format": "srt"},
    )
    assert exported.status_code == 200 and "fr" in exported.text and "00:00:00,000 --> 00:00:00,300" in exported.text


def test_missing_collision_and_unready_projects_leave_no_jobs(client, project, monkeypatch):
    tenant, auth, pid, _ = project
    with session_scope() as db:
        p = StudioProject(tenant_id=tenant, name="Waiting")
        db.add(p)
        db.flush()
        unready = p.id
    for req, status in [
        (body(uuid4(), "x.wav"), 404),
        (body(unready, "x.wav"), 409),
        (body(pid, "Z original.wav"), 400),
        ({**body(pid, "x.wav"), "add_compositions": [{"clips": [{"media": "x.wav"}]}]}, 400),
        ({"project_id": str(pid), "add_media": {"x.wav": {"file_size": 22, "content_type": "audio/wav"}}}, 400),
    ]:
        assert client.post(POST, headers=auth, json=req).status_code == status
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == tenant)) == 0


def test_concurrent_name_reservations_release_on_cancel(client, project):
    _, auth, pid, _ = project
    req = body(pid, "same.wav")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client.post(POST, headers=auth, json=req), range(2)))
    assert sorted(r.status_code for r in results) == [201, 400]
    win = next(r.json() for r in results if r.status_code == 201)
    assert client.delete("/v1/descript/jobs/" + win["job_id"], headers=auth).status_code == 204
    assert client.post(POST, headers=auth, json=req).status_code == 201


@needs_ffmpeg
def test_publish_failure_rolls_back_files_and_retries_once(client, project, monkeypatch):
    tenant, auth, pid, original = project
    req = body(pid, "a.wav", "b.wav")
    jid = UUID(client.post(POST, headers=auth, json=req).json()["job_id"])
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=_wav())))
    _asr(monkeypatch, lambda *a: ([Word("hello", 0, 100)], "en"))
    against = comp_import.os.link
    n = 0

    def interrupted(src, dest):
        nonlocal n
        n += 1
        if n == 2:
            raise OSError("Simulated disk interruption")
        return against(src, dest)

    with monkeypatch.context() as patch:
        patch.setattr(comp_import.os, "link", interrupted)
        with pytest.raises(RetryableJobError):
            execute(jid, get_settings(), None, False)
    with session_scope() as db:
        spec = db.get_one(Job, jid).options["_composition"]
        for item in spec["inputs"].values():
            assert not source_path(get_settings().data_dir, tenant, UUID(item["id"])).exists()
        assert (
            db.scalar(
                select(func.count()).select_from(StudioProjectSource).where(StudioProjectSource.project_id == pid)
            )
            == 0
        )
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0
        assert db.get_one(StudioProject, pid).upload_id == original
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        assert (
            db.scalar(
                select(func.count()).select_from(StudioProjectSource).where(StudioProjectSource.project_id == pid)
            )
            == 3
        )
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 1


@needs_ffmpeg
@pytest.mark.parametrize("case", ["invalid", "storage-limit", "project-deleted"])
def test_unpublished_batch_has_no_new_files_or_charges(client, project, monkeypatch, case):
    from dataclasses import replace

    tenant, auth, pid, original = project
    req = body(pid, "x.wav", "y.wav")
    jid = UUID(client.post(POST, headers=auth, json=req).json()["job_id"])
    _asr(monkeypatch, lambda *args: ([Word("one", 0, 100)], "en"))
    monkeypatch.setattr(
        jobs,
        "fetch_transport",
        httpx.MockTransport(
            lambda r: httpx.Response(
                200, content=(b"invalid fixture" if case == "invalid" and r.url.path == "/1" else _wav())
            )
        ),
    )
    if case == "storage-limit":
        from video_studio.usage import plan_for

        monkeypatch.setattr(
            comp_import, "plan_for", lambda tenant: replace(plan_for(tenant), max_upload_storage_bytes=1)
        )
    if case == "project-deleted":
        assert client.delete(f"/v1/studio/projects/{pid}", headers=auth).is_success
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    with session_scope() as db:
        job = db.get_one(Job, jid)
        for item in job.options["_composition"]["inputs"].values():
            assert not source_path(get_settings().data_dir, tenant, UUID(item["id"])).exists()
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 1
        assert (
            db.scalar(
                select(func.count()).select_from(StudioProjectSource).where(StudioProjectSource.project_id == pid)
            )
            == 0
        )
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0
        assert db.get_one(StudioProject, pid).upload_id == original


@needs_ffmpeg
def test_assembled_master_remains_private_and_silent_original_adds_no_words(client, make_tenant, monkeypatch, tmp_path):
    tenant, auth = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda *_: None)
    monkeypatch.setattr(netguard, "public_addresses", lambda *_: ["93.184.216.34"])
    clips = {
        name: _source(tmp_path, name, color, "size=90x160:rate=30", "libx264", tone, "1.0").path.read_bytes()
        for name, color, tone in [("first.mp4", "red", 440), ("extra.mp4", "blue", None)]
    }
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(200, content=clips[r.url.path[1:]]))
    )
    monkeypatch.setattr(
        jobs, "make_transcriber", lambda *_: pytest.fail("unexpected speech recognition for silent media")
    )
    seed = {
        "add_media": {"first.mp4": {"url": "https://fixture.test/first.mp4"}},
        "add_compositions": [
            {"name": "Portrait", "width": 90, "height": 160, "clips": [{"media": "first.mp4", "mute": True}]}
        ],
    }
    received = client.post(POST, headers=auth, json=seed).json()
    pid = UUID(received["project_id"])
    assert execute(UUID(received["job_id"]), get_settings(), None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        master = db.get_one(StudioProject, pid).upload_id
    req = {"project_id": str(pid), "add_media": {"extra.mp4": {"url": "https://fixture.test/extra.mp4"}}}
    accepted = client.post(POST, headers=auth, json=req)
    assert accepted.status_code == 201
    added = UUID(accepted.json()["job_id"])
    assert execute(added, get_settings(), None, True) == JobStatus.SUCCEEDED
    doc = client.get(f"/v1/descript/projects/{pid}", headers=auth).json()
    assert set(doc["media_files"]) == {"first.mp4", "extra.mp4"}
    assert doc["compositions"] == [{"id": str(pid), "name": "Portrait", "media_type": "video", "duration": 1}]
    assert client.get(f"/v1/studio/projects/{pid}/sources/{master}", headers=auth).status_code == 404
    with session_scope() as db:
        assert db.get_one(StudioProject, pid).upload_id == master
        native = db.get_one(Job, added).result
        assert native["source_transcripts"]["extra.mp4"]["words"] == []
        assert db.get_one(Upload, UUID(native["source_asset_ids"]["extra.mp4"])).has_audio is False


@needs_ffmpeg
def test_replace_deleted_original_keeps_receipts_and_master_type(client, project, tmp_path, monkeypatch):
    from tests.test_descript_search import results

    tenant, auth, pid, master_id = project
    name = "Side take.mp4"
    first_bytes = _source(tmp_path, "first.mp4", "red", "size=90x160:rate=30", "libx264", None, "1.0").path.read_bytes()
    next_bytes = _source(
        tmp_path, "second.mp4", "blue", "size=90x160:rate=30", "libx264", None, "1.4"
    ).path.read_bytes()

    def fetch(request):
        return httpx.Response(200, content=first_bytes if request.url.path == "/first" else next_bytes)

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    headers = {**auth, "Idempotency-Key": "first-upload"}
    first = {"project_id": str(pid), "add_media": {name: {"url": "https://fixture.test/first"}}}
    second = {"project_id": str(pid), "add_media": {name: {"url": "https://fixture.test/second"}}}
    created = client.post(POST, headers=headers, json=first)
    assert created.status_code == 201
    first_job = UUID(created.json()["job_id"])
    assert execute(first_job, get_settings(), None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        old = UUID(db.get_one(Job, first_job).result["source_asset_ids"][name])
        other = StudioProject(tenant_id=tenant, name="Other linked project", upload_id=master_id)
        db.add(other)
        db.flush()
        other_pid = other.id
        db.add(StudioProjectSource(project_id=other.id, upload_id=old, name=name))
    doc = f"/v1/descript/projects/{pid}"
    endpoint = f"/v1/studio/projects/{pid}/sources/"
    composition = client.get(doc, headers=auth).json()["compositions"]
    assert composition[0]["media_type"] == "audio"
    assert client.delete(f"/v1/uploads/{old}", headers=auth).status_code == 200
    assert client.get(endpoint + str(old), headers=auth).status_code == 404
    assert name not in client.get(doc, headers=auth).json()["media_files"]
    assert results(client, auth, "Side take", type="video") == []
    assert client.post(POST, headers=headers, json=first).json() == created.json()

    def submit(key):
        return client.post(POST, headers={**auth, "Idempotency-Key": key}, json=second)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, ["second-1", "second-2"]))
    assert sorted(r.status_code for r in responses) == [201, 400]
    win = next(i for i, r in enumerate(responses) if r.status_code == 201)
    accepted = responses[win].json()
    assert submit(f"second-{win + 1}").json() == accepted
    new_job = UUID(accepted["job_id"])
    # A failed replacement or cancelled reservation cannot discard the previous historical membership.
    with monkeypatch.context() as patch:

        def disk_failure(*args):
            raise OSError("simulated storage interruption")

        patch.setattr(comp_import, "_install_files", disk_failure)
        with pytest.raises(RetryableJobError):
            execute(new_job, get_settings(), None, False)
    with session_scope() as db:
        assert db.get(StudioProjectSource, (pid, old)).name == name
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == new_job)) == 0
    assert execute(new_job, get_settings(), None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        new = UUID(db.get_one(Job, new_job).result["source_asset_ids"][name])
        assert new != old
        assert db.get_one(Upload, old).status == UploadStatus.DELETED
        assert db.get_one(Job, first_job).result["source_asset_ids"][name] == str(old)
        assert db.get_one(StudioProjectSource, (other_pid, old)).name == name
        members = db.scalars(
            select(StudioProjectSource.upload_id).where(
                StudioProjectSource.project_id == pid, StudioProjectSource.name == name
            )
        ).all()
        assert members == [new]
        assert source_path(get_settings().data_dir, tenant, new).read_bytes() == next_bytes
    assert client.delete(f"/v1/uploads/{old}", headers=auth).status_code == 200
    assert client.get(endpoint + str(old), headers=auth).status_code == 404
    assert client.get(endpoint + str(new), headers=auth).status_code == 200
    assert [r["asset_id"] for r in results(client, auth, "Side take", type="video")] == [str(new)]
    assert submit("third").status_code == 400
    assert client.get(doc, headers=auth).json()["compositions"] == composition
    assert client.delete(f"/v1/uploads/{master_id}", headers=auth).status_code == 200
    after = client.get(doc, headers=auth).json()
    assert after["compositions"] == composition and set(after["media_files"]) == {name}
    assert client.get(endpoint + str(master_id), headers=auth).status_code == 404
    assert results(client, auth, "Z original", type="audio") == []
    assert [r["asset_id"] for r in results(client, auth, "Side take", type="video")] == [str(new)]


def test_deleted_asset_in_pending_membership_still_reserves_its_name(client, project):
    from video_studio.db import utcnow

    tenant, auth, pid, _ = project
    with session_scope() as db:
        pending = Job(tenant_id=tenant, kind="owned_composition", topic="Pending original")
        deleted = Upload(
            tenant_id=tenant, filename="held.wav", status=UploadStatus.DELETED, deleted_at=utcnow(), size_bytes=100
        )
        db.add_all([pending, deleted])
        db.flush()
        db.add(StudioProjectSource(project_id=pid, upload_id=deleted.id, name="held.wav", pending_job_id=pending.id))
    assert client.post(POST, headers=auth, json=body(pid, "held.wav")).status_code == 400


def test_no_master_evidence_cannot_inherit_media_type_from_a_surviving_attachment(client, project, make_tenant):
    tenant, auth, pid, master = project
    outsider, _ = make_tenant()
    with session_scope() as db:
        attached = Upload(tenant_id=tenant, filename="side.mp4", status=UploadStatus.READY, size_bytes=100)
        db.add(attached)
        db.flush()
        db.add(StudioProjectSource(project_id=pid, upload_id=attached.id, name="side.mp4"))
        db.get_one(Upload, master).tenant_id = UUID(outsider)
    result = client.get(f"/v1/descript/projects/{pid}", headers=auth).json()
    assert set(result["media_files"]) == {"side.mp4"} and "media_type" not in result["compositions"][0]


def test_inflight_native_delete_and_cancelled_replacement_are_serializable(client, project, monkeypatch):
    from threading import Event

    from video_studio import upload_api

    tenant, auth, pid, _ = project
    name = "overlap.wav"
    with session_scope() as db:
        old = Upload(tenant_id=tenant, filename=name, status=UploadStatus.READY, size_bytes=100)
        db.add(old)
        db.flush()
        uid = old.id
        db.add(StudioProjectSource(project_id=pid, upload_id=uid, name=name))
    req = body(pid, name)
    started, release = Event(), Event()
    delete_bytes = upload_api.delete_upload_files

    def paused_delete(*args):
        started.set()
        assert release.wait(10)
        delete_bytes(*args)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(upload_api, "delete_upload_files", paused_delete)
        removal = pool.submit(client.delete, f"/v1/uploads/{uid}", headers=auth)
        try:
            assert started.wait(5)
            early = pool.submit(client.post, POST, headers=auth, json=req).result(timeout=5)
            assert early.status_code == 400
        finally:
            release.set()
        assert removal.result(timeout=5).status_code == 200
    key = {**auth, "Idempotency-Key": "cancelled-replacement"}
    queued = client.post(POST, headers=key, json=req)
    assert queued.status_code == 201
    assert client.delete("/v1/descript/jobs/" + queued.json()["job_id"], headers=auth).status_code == 204
    assert client.post(POST, headers=key, json=req).json() == queued.json()
    assert client.post(POST, headers=auth, json=req).status_code == 201
    with session_scope() as db:
        assert db.get_one(StudioProjectSource, (pid, uid)).name == name
        assert db.get_one(Upload, uid).status == UploadStatus.DELETED
