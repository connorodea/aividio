"""Named sources and one ordered composition through the normal project import and worker."""

import hashlib
import json
from uuid import UUID

import httpx
import pytest
from sqlalchemy import exists, func, or_, select, update

from tests.test_source_composition import _picture, _sound, _source, needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import (
    Job,
    JobStatus,
    StudioProject,
    StudioProjectSource,
    StudioUsage,
    Upload,
    WebhookDelivery,
    session_scope,
)
from video_studio.ingest import source_path
from video_studio.jobs import RetryableJobError, execute
from video_studio.providers import netguard
from video_studio.studio import comp_import, jobs

POST = "/v1/descript/jobs/import/project_media"
JOBS = "/v1/descript/jobs"
FILES = ("Red.mp4", "Blue.mp4")


def batch():
    return {
        "project_name": "Film",
        "folder_name": "Edits",
        "add_media": {n: {"url": f"https://fixture.example/{n}?sig=fixture-private", "language": "en"} for n in FILES},
        "add_compositions": [
            {
                "name": "Main timeline",
                "width": 160,
                "height": 120,
                "fps": 24,
                "clips": [{"media": n} for n in ("Blue.mp4", "Red.mp4", "Blue.mp4")],
            }
        ],
    }


@pytest.fixture
def owned(make_tenant, monkeypatch):
    tenant, auth = make_tenant()
    monkeypatch.setattr(netguard, "public_addresses", lambda *args: ["93.184.216.34"])
    deliveries = []
    monkeypatch.setattr(worker, "enqueue", deliveries.append)
    return UUID(tenant), {**auth, "Idempotency-Key": "two-source"}, deliveries


@pytest.fixture
def sources(tmp_path):
    return {
        n: _source(tmp_path, n, color, "size=160x120:rate=30", "libx264", freq, seconds).path
        for n, color, freq, seconds in (("Red.mp4", "red", 440, "1.2"), ("Blue.mp4", "blue", 880, "1.4"))
    }


@pytest.mark.parametrize("mixed", [False, True])
@needs_ffmpeg
def test_real_cut_receipt_files_usage_callback_and_replay(mixed, client, make_tenant, owned, sources, monkeypatch):
    from video_studio.edit_ops import Word

    tenant, auth, deliveries = owned
    _, other = make_tenant()
    body = {**batch(), "callback_url": "https://callbacks.example/job?token=fixture-callback-secret"}
    if mixed:
        monkeypatch.setattr(get_settings(), "public_base_url", "https://testserver")
        payload = sources["Red.mp4"].read_bytes()
        body["add_media"]["Red.mp4"] = {"content_type": "video/mp4", "file_size": len(payload), "language": "en"}
    calls = []

    def fetch(request):
        calls.append(request.url.path)
        return httpx.Response(200, content=sources[request.url.path[1:]].read_bytes())

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    monkeypatch.setattr(jobs, "cached_import_model", lambda model: "cached")
    listened = []

    def recognize(wav, language, keep):
        listened.append((wav.is_file(), language))
        return [Word("blue", 0, 200), Word("red", 1400, 1600), Word("blue", 2600, 2800)], language

    monkeypatch.setattr(jobs, "make_transcriber", lambda *args: recognize)
    submitted = client.post(POST, headers=auth, json=body)
    assert submitted.status_code == 201, submitted.text
    receipt = submitted.json()
    jid, pid = UUID(receipt["job_id"]), UUID(receipt["project_id"])
    assert client.post(POST, headers=auth, json=body).json() == receipt
    if mixed:
        assert not deliveries and set(receipt["upload_urls"]) == {"Red.mp4"}
        url = receipt["upload_urls"]["Red.mp4"]["upload_url"]
        assert (
            client.put(url, headers={"Content-Type": "application/octet-stream"}, content=b"invalid").status_code == 400
        )
        assert not deliveries
        assert client.put(url, headers={"Content-Type": "application/octet-stream"}, content=payload).is_success
        assert client.put(url, headers={"Content-Type": "application/octet-stream"}, content=payload).is_success
        altered = bytes([payload[0] ^ 1]) + payload[1:]
        assert client.put(url, headers={"Content-Type": "application/octet-stream"}, content=altered).status_code == 409
        assert client.post(POST, headers=auth, json=body).json() == receipt
        with session_scope() as db:
            assert db.get_one(Job, jid).options["_direct_sha256"] == hashlib.sha256(payload).hexdigest()
    assert deliveries == [jid]
    for changed in (
        {**body, "callback_url": "https://callbacks.example/changed"},
        {**body, "add_compositions": [{**body["add_compositions"][0], "clips": [{"media": n} for n in FILES]}]},
    ):
        assert client.post(POST, headers=auth, json=changed).status_code == 409
    assert client.get(f"{JOBS}/{jid}", headers=other).status_code == 404
    with session_scope() as db:
        assert "fixture-private" not in json.dumps(db.get_one(Job, jid).options)
        cb = db.scalar(select(WebhookDelivery).where(WebhookDelivery.job_id == jid))
        assert "fixture-callback-secret" not in cb.url and cb.descript_target
    if mixed:
        from video_studio.providers.base import ProviderError

        def interrupt_render(*args, **kwargs):
            raise ProviderError("temporary fixture failure", retryable=True)

        with monkeypatch.context() as broken:
            broken.setattr(comp_import, "render_composition", interrupt_render)
            with pytest.raises(RetryableJobError):
                execute(jid, get_settings(), None, False)
        with session_scope() as db:
            job = db.get_one(Job, jid)
            assert job.status == JobStatus.QUEUED
            assert job.options["_composition_pins"] == {
                name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sources.items()
            }
            assert db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == tenant)) == 1
            assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0
        from datetime import timedelta

        from video_studio.db import UploadStatus, utcnow
        from video_studio.ingest import expire_uploads
        from video_studio.quotas import PENDING_UPLOAD_TTL

        with session_scope() as db:
            reserved = db.scalars(select(Upload).where(Upload.tenant_id == tenant)).all()
            assert len(reserved) == 2 and all(row.status == UploadStatus.PENDING for row in reserved)
            reserved_ids = [row.id for row in reserved]
            for row in reserved:
                row.created_at = utcnow() - PENDING_UPLOAD_TTL - timedelta(seconds=1)
            db.flush()
            assert expire_uploads(db, get_settings(), tenant) == 0
        for upload_id in reserved_ids:
            assert client.delete(f"/v1/uploads/{upload_id}", headers=auth).status_code == 409
        assert calls == ["/Blue.mp4"]

        # The HTTPS source was single-use; retry must use its verified local bytes.
        def consumed(_request):
            pytest.fail("retried a consumed HTTPS media URL")

        monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(consumed))
    progress = []
    update = comp_import._progress

    def check_public_progress(attempt, fraction, stage):
        update(attempt, fraction, stage)
        progress.append(client.get(f"{JOBS}/{jid}", headers=auth).json()["progress"])

    monkeypatch.setattr(comp_import, "_progress", check_public_progress)
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    percentages = [event["percent"] for event in progress]
    assert percentages == sorted(percentages)
    assert [event["label"] for event in progress if event["percent"] >= 95] == ["Grouping speakers"] * 2
    assert sorted(calls) == (["/Blue.mp4"] if mixed else ["/Blue.mp4", "/Red.mp4"])
    assert listened == [(True, "en")]
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED and len(calls) == (1 if mixed else 2)
    answer = client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]
    assert answer == {
        "status": "success",
        "media_status": {
            "Red.mp4": {"status": "success", "duration_seconds": 1.2},
            "Blue.mp4": {"status": "success", "duration_seconds": 1.4},
        },
        "media_seconds_used": 3,
        "created_compositions": [{"name": "Main timeline", "id": str(pid)}],
    }
    detail = client.get(f"/v1/descript/projects/{pid}", headers=auth).json()
    assert detail["name"] == "Film" and set(detail["media_files"]) == set(FILES)
    assert detail["compositions"] == [{"id": str(pid), "name": "Main timeline", "duration": 4.0, "media_type": "video"}]
    with session_scope() as db:
        project = db.get_one(StudioProject, pid)
        assert [w[0] for w in project.transcript["words"]] == ["blue", "red", "blue"]
        master = source_path(get_settings().data_dir, tenant, project.upload_id)
        originals = db.scalars(select(StudioProjectSource).where(StudioProjectSource.project_id == pid)).all()
        assert len(originals) == 2
        for member in originals:
            assert (
                source_path(get_settings().data_dir, tenant, member.upload_id).read_bytes()
                == sources[member.name].read_bytes()
            )
        usage = db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()
        assert {row.kind: row.quantity for row in usage} == {"renders": 1.0, "media_minutes": pytest.approx(2.6 / 60)}
    for ts, color, freq in ((0.4, 2, 880), (1.8, 0, 440), (3.1, 2, 880)):
        rgb = _picture(master, ts)
        assert rgb[color] > 180 and rgb[2 - color] < 60
        assert abs(_sound(master, ts)[0] - freq) <= 4


@needs_ffmpeg
def test_failed_or_cancelled_composition_publishes_no_files(client, owned, sources, monkeypatch):
    tenant, auth, _ = owned
    body = batch()
    jid = UUID(client.post(POST, headers=auth, json=body).json()["job_id"])
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(200, content=b"no video"))
    )
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]["status"] == "error"
    jid = UUID(client.post(POST, headers={**auth, "Idempotency-Key": "cancel"}, json=body).json()["job_id"])

    def cancel(request):
        assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
        return httpx.Response(200, content=sources[request.url.path[1:]].read_bytes())

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(cancel))
    assert execute(jid, get_settings(), None, True) == JobStatus.CANCELLED
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 0
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.tenant_id == tenant)) == 0


@needs_ffmpeg
def test_changed_source_on_retry_refused_without_charges(client, owned, sources, monkeypatch):
    tenant, auth, _ = owned
    body = batch()
    body["add_compositions"][0]["clips"][0]["mute"] = True
    jid = UUID(client.post(POST, headers=auth, json=body).json()["job_id"])
    monkeypatch.setattr(
        jobs,
        "fetch_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, content=sources[req.url.path[1:]].read_bytes())),
    )

    def transient(*args, **kwargs):
        raise OSError("temporary storage failure")

    monkeypatch.setattr(comp_import, "render_composition", transient)
    with pytest.raises(RetryableJobError):
        execute(jid, get_settings(), None, False)
    monkeypatch.setattr(
        jobs,
        "fetch_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, content=sources["Blue.mp4"].read_bytes())),
    )
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"add_compositions": []},
        {"add_compositions": [{"clips": [{"media": "missing.mp4"}]}]},
        {"add_compositions": [{"height": 119, "clips": [{"media": n} for n in FILES]}]},
        {
            "add_media": {
                "Red.mp4": {"content_type": "video/mp4", "file_size": 300},
                "Blue.mp4": {"content_type": "video/mp4", "file_size": 300},
            }
        },
        {"callback_url": "http://127.0.0.1/bad"},
    ],
)
def test_invalid_requests_have_no_durable_side_effects(client, owned, change):
    tenant, auth, sent = owned
    assert client.post(POST, headers=auth, json={**batch(), **change}).status_code == 400
    assert sent == []
    with session_scope() as db:
        for model in (Job, StudioProject, Upload, WebhookDelivery):
            assert db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant)) == 0


@needs_ffmpeg
def test_late_attempt_and_deleted_originals_never_expose_master(client, owned, sources, monkeypatch):
    from datetime import timedelta

    from video_studio.db import utcnow

    tenant, auth, _ = owned
    body = batch()
    body["add_compositions"][0]["clips"][0]["mute"] = True
    receipt = client.post(POST, headers=auth, json=body).json()
    jid, pid = UUID(receipt["job_id"]), UUID(receipt["project_id"])
    monkeypatch.setattr(
        jobs,
        "fetch_transport",
        httpx.MockTransport(lambda request: httpx.Response(200, content=sources[request.url.path[1:]].read_bytes())),
    )
    render, calls = comp_import.render_composition, []

    def handoff(*args, **kwargs):
        calls.append(True)
        result = render(*args, **kwargs)
        if len(calls) == 1:
            with session_scope() as db:
                db.get_one(Job, jid).heartbeat_at = utcnow() - timedelta(hours=1)
            assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
        return result

    monkeypatch.setattr(comp_import, "render_composition", handoff)
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert calls == [True, True]
    with session_scope() as db:
        project = db.get_one(StudioProject, pid)
        assert project.transcript["words"] == []
        master = source_path(get_settings().data_dir, tenant, project.upload_id)
        assert _sound(master, 0.4)[1] == 0 and _sound(master, 1.8)[1] == 0
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 3
        assert len(db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()) == 2
        for member in db.scalars(select(StudioProjectSource).where(StudioProjectSource.project_id == pid)):
            assert (
                client.get(f"/v1/studio/projects/{pid}/sources/{member.upload_id}", headers=auth).json()["name"]
                == member.name
            )
            db.delete(member)
    assert client.get(f"/v1/descript/projects/{pid}", headers=auth).json()["media_files"] == {}


@needs_ffmpeg
def test_failed_file_install_recovers_without_visible_orphan_or_double_charge(client, owned, sources, monkeypatch):
    tenant, auth, _ = owned
    body = batch()
    body["add_compositions"][0]["clips"][0]["mute"] = True
    receipt = client.post(POST, headers=auth, json=body).json()
    jid = UUID(receipt["job_id"])
    monkeypatch.setattr(
        jobs,
        "fetch_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, content=sources[req.url.path[1:]].read_bytes())),
    )
    real = comp_import.os.link
    installs = []

    def fail_second(src, dst, *args, **kwargs):
        if dst.name == "source" and "uploads" in dst.parts:
            installs.append(dst)
            if len(installs) == 2:
                raise OSError("interrupted install")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(comp_import.os, "link", fail_second)
    with pytest.raises(RetryableJobError):
        execute(jid, get_settings(), None, False)
    assert len(installs) == 2 and not any(path.exists() for path in installs)
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 0
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 3
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 2


def test_store_change_between_admission_and_worker_never_installs_local_media(client, owned, monkeypatch):
    tenant, auth, _ = owned
    receipt = client.post(POST, headers=auth, json=batch()).json()
    jid = UUID(receipt["job_id"])
    monkeypatch.setattr(jobs, "_get", lambda *args: pytest.fail("unexpected source fetch"))
    settings = get_settings().model_copy(update={"storage_backend": "s3"})
    assert execute(jid, settings, None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert db.get_one(Job, jid).error == "Composition imports require the local media store."
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 0


@needs_ffmpeg
@pytest.mark.parametrize("single", [True, False], ids=["one-source", "four-sources"])
def test_composition_keeps_all_inputs_and_plays_only_the_ordered_clips(client, owned, tmp_path, monkeypatch, single):
    tenant, auth, _ = owned
    colors = ("red",) if single else ("red", "lime", "blue", "white")
    order = ("red",) if single else ("blue", "red", "lime", "blue")
    files = {
        c: _source(tmp_path, f"{c}.mp4", c, "size=160x120:rate=30", "libx264", 440, "1.0").path.read_bytes()
        for c in colors
    }
    body = batch()
    body["add_media"] = {f"{c}.mp4": {"url": f"https://fixture.example/{c}"} for c in colors}
    clips = [{"media": f"{c}.mp4", "mute": True} for c in order]
    body["add_compositions"][0]["clips"] = clips
    requested = []

    def fetch(request):
        color = request.url.path[1:]
        requested.append(color)
        return httpx.Response(200, content=files[color])

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    submitted = client.post(POST, headers=auth, json=body)
    assert submitted.status_code == 201, submitted.text
    receipt = submitted.json()
    jid, pid = UUID(receipt["job_id"]), UUID(receipt["project_id"])
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert client.post(POST, headers=auth, json=body).json() == receipt
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert sorted(requested) == sorted(colors)
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]
    assert result["media_seconds_used"] == len(colors)
    assert set(result["media_status"]) == set(body["add_media"])
    project = client.get(f"/v1/descript/projects/{pid}", headers=auth).json()
    assert set(project["media_files"]) == set(body["add_media"])
    assert project["compositions"][0]["duration"] == len(order)
    with session_scope() as db:
        upload = db.get_one(StudioProject, pid).upload_id
        master = source_path(get_settings().data_dir, tenant, upload)
        members = db.scalars(select(StudioProjectSource).where(StudioProjectSource.project_id == pid)).all()
        for member in members:
            assert (
                source_path(get_settings().data_dir, tenant, member.upload_id).read_bytes() == files[member.name[:-4]]
            )
        charges = db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()
        assert len(charges) == 2
        assert {c.kind: c.quantity for c in charges} == {"renders": 1, "media_minutes": pytest.approx(len(colors) / 60)}
    for i, color in enumerate(order):
        pixels = _picture(master, i + 0.4)
        selected = ("red", "lime", "blue").index(color)
        assert pixels[selected] > 180 and all(value < 60 for c, value in enumerate(pixels) if c != selected)
    assert _sound(master, 0.4)[1] == 0


@pytest.mark.parametrize(("count", "status"), [(100, 201), (101, 400)])
def test_composition_file_count_limit(client, owned, count, status):
    _, auth, sent = owned
    body = batch()
    body["add_media"] = {f"{i}.mp4": {"url": f"https://fixture.example/{i}"} for i in range(count)}
    body["add_compositions"][0]["clips"] = [{"media": "0.mp4"}]
    assert client.post(POST, headers=auth, json=body).status_code == status
    assert len(sent) == (1 if status == 201 else 0)


@needs_ffmpeg
def test_spare_sources_share_the_same_staging_budget(client, owned, sources, monkeypatch):
    tenant, auth, _ = owned
    body = batch()
    body["add_compositions"][0]["clips"] = [{"media": "Blue.mp4"}]
    receipt = client.post(POST, headers=auth, json=body).json()
    jid = UUID(receipt["job_id"])
    payload = sources["Red.mp4"].read_bytes()
    requested = []

    def fetch(request):
        requested.append(request.url.path)
        return httpx.Response(200, content=payload)

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    monkeypatch.setattr(comp_import, "MAX_STAGED_VIDEO_BYTES", len(payload))
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    assert len(requested) == 1
    with session_scope() as db:
        assert len(db.get_one(Job, jid).options["_composition_pins"]) == 1
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant)) == 0
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0


@needs_ffmpeg
def test_mixed_cancel_retries_file_cleanup_before_releasing_storage(client, owned, sources, monkeypatch):
    from video_studio import direct_upload
    from video_studio.db import UploadStatus
    from video_studio.ingest import upload_dir

    tenant, auth, deliveries = owned
    monkeypatch.setattr(get_settings(), "public_base_url", "https://testserver")
    body = batch()
    payload = sources["Red.mp4"].read_bytes()
    body["add_media"]["Red.mp4"] = {"content_type": "video/mp4", "file_size": len(payload), "language": "en"}
    response = client.post(POST, headers=auth, json=body)
    assert response.status_code == 201
    receipt = response.json()
    job_id = UUID(receipt["job_id"])
    target = receipt["upload_urls"]["Red.mp4"]
    upload_id = UUID(target["asset_id"])
    original = source_path(get_settings().data_dir, tenant, upload_id)
    assert (
        client.put(
            target["upload_url"], headers={"Content-Type": "application/octet-stream"}, content=payload
        ).status_code
        == 204
    )
    assert deliveries == [job_id]
    native_remove = direct_upload.shutil.rmtree

    def blocked(path, *args, **kwargs):
        if path == upload_dir(get_settings().data_dir, tenant, upload_id):
            raise PermissionError("temporary disk error")
        return native_remove(path, *args, **kwargs)

    with monkeypatch.context() as busy:
        busy.setattr(direct_upload.shutil, "rmtree", blocked)
        result = client.delete(f"{JOBS}/{job_id}", headers=auth)
        assert result.is_success, result.text

    with session_scope() as db:
        assert db.get_one(Job, job_id).status == JobStatus.CANCELLED
        assert db.get_one(Job, job_id).options["_direct_cleanup_pending"]
        assert db.get_one(Upload, upload_id).status == UploadStatus.PENDING
        assert original.is_file()
    assert client.delete(f"/v1/uploads/{upload_id}", headers=auth).status_code == 409
    _only_this_import_reclaimable(job_id)
    with session_scope() as db:
        direct_upload.expire_waiting_uploads(db)
    with session_scope() as db:
        assert db.get_one(Upload, upload_id).status == UploadStatus.DELETED
        assert "_direct_cleanup_pending" not in db.get_one(Job, job_id).options
    assert not original.exists()


def _only_this_import_reclaimable(job_id) -> None:
    """expire_waiting_uploads reclaims 25 terminal imports of every tenant per pass, and the shard database is shared:
    retire earlier tests' reclaimable imports (only those the sweep could pick) so this job stays inside the batch."""
    from video_studio.db import UploadStatus

    with session_scope() as db:
        db.execute(
            update(Job)
            .where(
                Job.kind == "studio_import",
                Job.status.in_((JobStatus.CANCELLED, JobStatus.FAILED)),
                Job.options["_composition_digest"].as_string().is_not(None),
                Job.options["_direct_artifact"].as_string().is_not(None),
                # The same condition as direct_upload.expire_waiting_uploads: a retry marker or a pending upload.
                or_(
                    Job.options["_direct_cleanup_pending"].as_string().is_not(None),
                    exists().where(
                        Upload.id == Job.source_upload_id,
                        Upload.tenant_id == Job.tenant_id,
                        Upload.status == UploadStatus.PENDING,
                    ),
                ),
                Job.id != job_id,
            )
            .values(status=JobStatus.SUCCEEDED)
        )


@needs_ffmpeg
def test_terminal_mixed_job_without_cleanup_marker_reclaims_every_reserved_path(client, owned, sources, monkeypatch):
    from video_studio import direct_upload
    from video_studio.db import UploadStatus
    from video_studio.storage import job_dir

    tenant, auth, _ = owned
    settings = get_settings()
    monkeypatch.setattr(settings, "public_base_url", "https://testserver")
    body = batch()
    content = sources["Red.mp4"].read_bytes()
    body["add_media"]["Red.mp4"] = {"content_type": "video/mp4", "file_size": len(content), "language": "en"}
    receipt = client.post(POST, headers=auth, json=body).json()
    target = receipt["upload_urls"]["Red.mp4"]
    assert client.put(
        target["upload_url"], headers={"Content-Type": "application/octet-stream"}, content=content
    ).is_success
    job_id, direct_id = UUID(receipt["job_id"]), UUID(target["asset_id"])
    with session_scope() as db:
        job = db.get_one(Job, job_id)
        # The terminal update committed; the process died before its independent cleanup transaction.
        job.status = JobStatus.FAILED
        spec = job.options["_composition"]
        assert "_direct_cleanup_pending" not in job.options
    assert client.delete(f"/v1/uploads/{direct_id}", headers=auth).status_code == 409
    staged = [
        source_path(settings.data_dir, tenant, UUID(value))
        for value in (spec["inputs"]["Blue.mp4"]["id"], spec["master_id"])
    ]
    for orphan in staged:
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"uncommitted worker output")
    work = job_dir(settings.data_dir, tenant, job_id) / "work" / "composition-crashed"
    work.mkdir(parents=True)
    (work / "scratch").write_bytes(b"uncommitted worker scratch")
    _only_this_import_reclaimable(job_id)
    with session_scope() as db:
        direct_upload.expire_waiting_uploads(db)
    assert not any(path.exists() for path in [*staged, work, source_path(settings.data_dir, tenant, direct_id)])
    with session_scope() as db:
        assert db.get_one(Upload, direct_id).status == UploadStatus.DELETED
