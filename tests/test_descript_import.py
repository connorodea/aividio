"""The public import producer through HTTP, PostgreSQL and the native download, verification and ASR workflow."""

import io
import json
import logging
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select

from tests.upload_fixtures import needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, StudioUsage, Upload, UploadStatus, session_scope, utcnow
from video_studio.edit_ops import Word
from video_studio.ingest import source_path
from video_studio.jobs import RetryableJobError, execute, reap_stale
from video_studio.studio import import_reservation, jobs
from video_studio.studio.import_source import SEALED_SOURCE, source_url

POST = "/v1/descript/jobs/import/project_media"
NAME = "Episode #2.wav"
LINK = "https://media.example.com/get?sig=fixture_import_only"
REDIRECT = "https://media.example.com/target?sig=fixture_redirect_only"


def _wav(frames=20000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(frames * 2))
    return buffer.getvalue()


def _data(language=None):
    item = {"url": LINK}
    if language:
        item["language"] = language
    return {"add_media": {NAME: item}, "project_name": "First cut", "folder_name": "Studio/Rushes"}


def _post(client, headers, monkeypatch, **kw):
    monkeypatch.setattr(worker, "enqueue", lambda job_id: None)
    return client.post(POST, headers=headers, json=_data(**kw))


def _asr(monkeypatch, callback):
    monkeypatch.setattr(jobs, "cached_import_model", lambda model: "cached-" + model)
    monkeypatch.setattr(jobs, "make_transcriber", lambda settings, deadline, model: callback)


@needs_ffmpeg
def test_public_import_encrypted_source_redirect_transcript_and_replay(client, make_tenant, monkeypatch, caplog):
    tenant, auth = make_tenant()
    _, other = make_tenant()
    headers = {**auth, "Idempotency-Key": "wave-1"}
    result = _post(client, headers, monkeypatch, language="es")
    assert result.status_code == 201, result.text
    created = result.json()
    jid, pid = UUID(created["job_id"]), UUID(created["project_id"])
    assert created["drive_id"] == tenant and created["project_url"].endswith("/projects/" + str(pid))
    assert _post(client, headers, monkeypatch, language="es").json() == created
    assert _post(client, headers, monkeypatch, language="en").status_code == 409
    assert client.get(f"/v1/descript/jobs/{jid}", headers=other).status_code == 404
    with session_scope() as db:
        job = db.get_one(Job, jid)
        assert job.options[SEALED_SOURCE] and "fixture_" not in json.dumps(job.options)
        assert source_url(UUID(tenant), job.options) == LINK
        assert db.get_one(StudioProject, pid).folder == "/Studio/Rushes"
        assert db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == UUID(tenant))) == 1

    seen, languages = [], []

    def fetch(request):
        seen.append((request.url.path, request.url.query))
        return (
            httpx.Response(302, headers={"location": REDIRECT})
            if request.url.path == "/get"
            else httpx.Response(200, content=_wav())
        )

    def listen(wav, language, keep):
        assert wav.is_file() and wav.parent.name.startswith("import-")
        languages.append(language)
        return [Word("hola", 0, 1000)], language

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    _asr(monkeypatch, listen)
    caplog.set_level(logging.DEBUG)
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert seen == [("/get", b"sig=fixture_import_only"), ("/target", b"sig=fixture_redirect_only")]
    assert languages == ["es"]
    assert "fixture_import_only" not in caplog.text and "fixture_redirect_only" not in caplog.text
    for url in (f"/v1/jobs/{jid}", f"/v1/descript/jobs/{jid}"):
        response = client.get(url, headers=auth)
        assert "fixture_" not in response.text and SEALED_SOURCE not in response.text
    assert (
        client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()["result"]["media_status"][NAME]["status"]
        == "success"
    )
    with session_scope() as db:
        assert db.get_one(StudioProject, pid).transcript["words"] == [["hola", 0, 1000]]
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 1
    assert client.get("/openapi.json").json()["paths"][POST]["post"]["operationId"] == "importProjectMedia"


@needs_ffmpeg
def test_public_transcription_retry_reuses_the_verified_file_and_preserves_user_edit(client, make_tenant, monkeypatch):
    _, headers = make_tenant()
    created = _post(client, headers, monkeypatch).json()
    jid, pid = UUID(created["job_id"]), UUID(created["project_id"])
    fetches, languages = [], []

    def fetch(_):
        fetches.append(True)
        return httpx.Response(200, content=_wav())

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))

    def listen(wav, language, keep):
        languages.append(language)
        if len(languages) == 1:
            raise OSError("temporary speech engine failure")
        with session_scope() as db:
            project = db.get_one(StudioProject, pid)
            project.transcript = {"words": [["edited", 0, 400]], "language": "en"}
            project.edl = {"user": "cut"}
        return [Word("machine", 0, 300)], "en"

    _asr(monkeypatch, listen)
    with pytest.raises(RetryableJobError):
        execute(jid, get_settings(), None, False)
    with session_scope() as db:
        base_id = db.get_one(StudioProject, pid).upload_id
        assert base_id and db.get_one(Job, jid).status == JobStatus.QUEUED
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    with session_scope() as db:
        project = db.get_one(StudioProject, pid)
        assert project.upload_id == base_id and project.transcript["words"] == [["edited", 0, 400]]
        assert project.edl == {"user": "cut"}
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 1
    assert len(fetches) == 1 and languages == [None, None]


@needs_ffmpeg
def test_replaced_import_attempt_cannot_change_completed_result(client, make_tenant, monkeypatch):
    from datetime import timedelta

    from video_studio.db import utcnow
    from video_studio.jobs import STALE_AFTER_S

    _, headers = make_tenant()
    response = _post(client, headers, monkeypatch)
    assert response.status_code == 201
    created = response.json()
    jid, pid = UUID(created["job_id"]), UUID(created["project_id"])
    settings = get_settings()
    fetches, listens = [], []

    def fetch(_):
        fetches.append(True)
        return httpx.Response(200, content=_wav())

    def listen(*_):
        listens.append(True)
        if len(listens) == 1:
            with session_scope() as db:
                db.get_one(Job, jid).heartbeat_at = utcnow() - timedelta(seconds=STALE_AFTER_S + 30)
            assert execute(jid, settings, None, True) == JobStatus.SUCCEEDED
            return [Word("obsolete", 0, 400)], "en"
        return [Word("verified", 0, 400)], "en"

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    _asr(monkeypatch, listen)
    assert execute(jid, settings, None, True) == JobStatus.SUCCEEDED
    assert len(fetches) == 1 and len(listens) == 2
    assert client.get(f"/v1/descript/jobs/{jid}", headers=headers).json()["result"]["status"] == "success"
    with session_scope() as db:
        job = db.get_one(Job, jid)
        assert job.status == JobStatus.SUCCEEDED and job.attempts == 2
        assert job.error is None and job.result
        assert db.get_one(StudioProject, pid).transcript["words"] == [["verified", 0, 400]]
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 1


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"workspace_name": "Personal"}, "workspaces"),
        ({"team_access": "view"}, "private"),
        ({"add_compositions": []}, "Composition"),
        ({"callback_url": "https://example.com/#fragment"}, "callback URL"),
        ({"add_media": {}}, "exactly one"),
        ({"add_media": {"one.wav": {"url": LINK}, "two.wav": {"url": LINK}}}, "exactly one"),
        ({"add_media": {"subdir/a.wav": {"url": LINK}}}, "filename"),
        ({"project_name": LINK}, "name"),
        ({"add_media": {NAME: {"tracks": []}}}, "Multitrack"),
        ({"add_media": {NAME: {"url": "http://example.com/file.wav"}}}, "URL"),
        ({"add_media": {NAME: {"url": LINK, "language": "zz"}}}, "language"),
    ],
)
def test_unsupported_import_options_leave_no_project(client, make_tenant, changes, expected):
    tenant, headers = make_tenant()
    r = client.post(POST, headers=headers, json={**_data(), **changes})
    assert r.status_code == 400 and expected in r.json()["message"] and "fixture_" not in r.text
    with session_scope() as db:
        assert (
            db.scalar(select(func.count()).select_from(StudioProject).where(StudioProject.tenant_id == UUID(tenant)))
            == 0
        )


@pytest.mark.parametrize("field", ["project_name", "language"])
def test_explicit_null_is_rejected_before_admission(client, make_tenant, field):
    tenant, headers = make_tenant()
    body = _data()
    target = body if field == "project_name" else body["add_media"][NAME]
    target[field] = None
    assert client.post(POST, headers=headers, json=body).status_code == 400
    with session_scope() as db:
        assert db.scalar(select(Job.id).where(Job.tenant_id == UUID(tenant))) is None
        assert db.scalar(select(StudioProject.id).where(StudioProject.tenant_id == UUID(tenant))) is None


def test_lost_dispatch_returns_receipt_and_existing_worker_recovers(client, make_tenant, monkeypatch):
    from video_studio.jobs import LOST_QUEUED_AFTER_S

    tenant, auth = make_tenant()
    headers = {**auth, "Idempotency-Key": "dispatch"}
    attempts = []

    def offline(job_id):
        attempts.append(job_id)
        raise OSError("broker unavailable")

    monkeypatch.setattr(worker, "enqueue", offline)
    created = client.post(POST, headers=headers, json=_data())
    assert created.status_code == 201, created.text
    ident = UUID(created.json()["job_id"])
    assert client.post(POST, headers=headers, json=_data()).json() == created.json()
    assert attempts == [ident]
    with session_scope() as db:
        job = db.get_one(Job, ident)
        assert job.tenant_id == UUID(tenant) and job.status == JobStatus.QUEUED
        job.created_at = utcnow() - timedelta(seconds=LOST_QUEUED_AFTER_S + 1)
    sent = []
    monkeypatch.setattr(worker, "enqueue", sent.append)
    worker.periodic_pass()
    worker.periodic_pass()
    assert sent.count(ident) == 1
    read = client.get("/v1/descript/jobs/" + str(ident), headers=auth)
    assert read.json()["project_id"] == created.json()["project_id"]


def test_legacy_plaintext_is_private_in_jobs_and_webhook_payloads(client, make_tenant):
    from video_studio.webhooks import payload

    tenant, headers = make_tenant()
    with session_scope() as db:
        job = Job(
            tenant_id=UUID(tenant),
            kind="studio_import",
            topic=LINK,
            options={"url": LINK},
            error="failed: " + LINK,
            detail=REDIRECT,
        )
        db.add(job)
        db.flush()
        jid = job.id
        assert "fixture_" not in json.dumps(payload(uuid4(), job, get_settings()))
        assert source_url(job.tenant_id, job.options) == LINK
    for route in (f"/v1/jobs/{jid}", "/v1/jobs"):
        assert "fixture_" not in client.get(route, headers=headers).text


@needs_ffmpeg
@pytest.mark.parametrize("storage", ["local", "s3"])
def test_superseded_candidate_never_publishes_its_source(client, make_tenant, monkeypatch, storage):
    tenant, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    native = client.post("/v1/studio/media/import", headers=headers, json={"url": LINK, "filename": NAME})
    assert native.status_code == 202, native.text
    jid = UUID(native.json()["id"])
    sizes = iter([32000, 20000])
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=_wav(next(sizes))))
    )
    arrived, release = threading.Event(), threading.Event()
    attach = import_reservation.attach
    losing = []
    stored = {}
    settings = get_settings().model_copy(update={"storage_backend": storage})

    class FakeStore:
        def put_file(self, key, path, content_type):
            stored[key] = path.read_bytes()

    monkeypatch.setattr("video_studio.objectstore.from_settings", lambda _: FakeStore())

    def hold(db, job, upload_id):
        if job.attempts == 1:
            losing.append(upload_id)
            arrived.set()
            assert release.wait(30)
        return attach(db, job, upload_id)

    monkeypatch.setattr(import_reservation, "attach", hold)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(execute, jid, settings, None, True)
        try:
            assert arrived.wait(30)
            with session_scope() as db:
                assert db.get(Upload, losing[0]) is None
                db.get_one(Job, jid).heartbeat_at = utcnow() - timedelta(minutes=5)
            assert jid in reap_stale()
            assert execute(jid, settings, None, True) == JobStatus.SUCCEEDED
        finally:
            release.set()
        assert first.result(timeout=30) == JobStatus.SUCCEEDED
    with session_scope() as db:
        winner = db.get_one(Job, jid)
        assert winner.status == JobStatus.SUCCEEDED and winner.attempts == 2 and winner.result
        assets = list(db.scalars(select(Upload).where(Upload.tenant_id == UUID(tenant))))
        assert len(assets) == 1 and assets[0].status == UploadStatus.READY
        usage = db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).one()
        assert usage.kind == "media_minutes" and usage.quantity == pytest.approx(0.0208)
        assert assets[0].duration_ms == 1250 and assets[0].size_bytes == len(_wav(20000))
        assert source_path(get_settings().data_dir, UUID(tenant), assets[0].id).stat().st_size == assets[0].size_bytes
        assert not source_path(get_settings().data_dir, UUID(tenant), losing[0]).parent.exists()
        if storage == "s3":
            from video_studio.objectstore import upload_key

            assert stored == {upload_key(UUID(tenant), assets[0].id): _wav(20000)}


def test_import_model_resolution_is_cache_only(monkeypatch, tmp_path):
    import sys
    from types import ModuleType

    from video_studio.render import RenderError

    seen = []
    module = ModuleType("faster_whisper.utils")

    def resolve(name, *, local_files_only):
        seen.append((name, local_files_only))
        return str(tmp_path)

    module.download_model = resolve
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", module)
    (tmp_path / "model.bin").touch()
    with pytest.raises(RenderError, match="incomplete"):
        jobs.cached_import_model("tiny.en")
    (tmp_path / "tokenizer.json").touch()
    assert jobs.cached_import_model("tiny.en") == str(tmp_path)
    assert seen == [("tiny.en", True), ("tiny.en", True)]


@needs_ffmpeg
def test_cancellation_during_speech_persists_neither_transcript_nor_usage(client, make_tenant, monkeypatch):
    _, headers = make_tenant()
    receipt = _post(client, headers, monkeypatch, language="en").json()
    jid, pid = UUID(receipt["job_id"]), UUID(receipt["project_id"])
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=_wav())))

    def listen(wav, language, keep):
        assert client.delete(f"/v1/descript/jobs/{jid}", headers=headers).status_code == 204
        return [Word("discard", 0, 100)], "en"

    _asr(monkeypatch, listen)
    assert execute(jid, get_settings(), None, True) == JobStatus.CANCELLED
    with session_scope() as db:
        project = db.get_one(StudioProject, pid)
        assert project.upload_id is not None and project.transcript is None
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0


def test_unsuccessful_transport_never_returns_the_signed_url(client, make_tenant, monkeypatch, caplog):
    _, headers = make_tenant()
    receipt = _post(client, headers, monkeypatch).json()
    jid = UUID(receipt["job_id"])

    def fail(_):
        raise httpx.ReadError("request failed at " + LINK)

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fail))
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    native = client.get(f"/v1/jobs/{jid}", headers=headers)
    assert native.json()["error"] == "the media download failed"
    assert "fixture_" not in native.text and "fixture_" not in caplog.text


def test_parallel_submissions_get_the_same_receipt(client, make_tenant, monkeypatch):
    tenant, headers = make_tenant()
    headers = {**headers, "Idempotency-Key": "simultaneous"}
    enqueued = []
    monkeypatch.setattr(worker, "enqueue", enqueued.append)

    def send(_):
        response = client.post(POST, headers=headers, json=_data())
        assert response.status_code == 201, response.text
        return response.json()

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(send, range(2))
    assert a == b and enqueued == [UUID(a["job_id"])]
    with session_scope() as db:
        assert (
            db.scalar(select(func.count()).select_from(StudioProject).where(StudioProject.tenant_id == UUID(tenant)))
            == 1
        )


def test_import_uses_studio_rate_bucket_and_requires_a_key(client):
    from video_studio.ratelimit import tier_for

    assert tier_for("POST", POST) == tier_for("POST", "/v1/studio/media/import") == "studio"
    r = client.post(POST, json=_data())
    assert r.status_code == 401 and "fixture_" not in r.text


def test_long_names_and_replay_after_source_disappears(client, make_tenant, monkeypatch):
    from video_studio.providers import netguard
    from video_studio.providers.base import ProviderError

    _, headers = make_tenant()
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    name = "a" * 200
    body = {**_data(), "project_name": name}
    responses = []
    for key in ("one", "two"):
        response = client.post(POST, headers={**headers, "Idempotency-Key": key}, json=body)
        assert response.status_code == 201, response.text
        responses.append(response.json())
    with session_scope() as db:
        assert db.get_one(StudioProject, UUID(responses[1]["project_id"])).name == name[:196] + " (2)"

    def unavailable(url):
        raise ProviderError("cannot resolve host", retryable=True)

    monkeypatch.setattr(netguard, "require_public_https", unavailable)
    assert client.post(POST, headers={**headers, "Idempotency-Key": "two"}, json=body).json() == responses[1]
    assert client.post(POST, headers={**headers, "Idempotency-Key": "three"}, json=body).status_code == 400


@needs_ffmpeg
def test_failed_storage_write_leaves_no_uploaded_files_or_charge(client, make_tenant, monkeypatch):
    tenant, headers = make_tenant()
    created = _post(client, headers, monkeypatch).json()
    jid = UUID(created["job_id"])
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=_wav())))
    cloud = {}

    class FailAfterWrite:
        def put_file(self, key, path, content_type):
            cloud[key] = path.read_bytes()
            raise OSError("interrupted object storage write")

        def delete_prefix(self, prefix):
            for key in list(cloud):
                if key.startswith(prefix):
                    del cloud[key]

    monkeypatch.setattr("video_studio.objectstore.from_settings", lambda _: FailAfterWrite())
    settings = get_settings().model_copy(update={"storage_backend": "s3"})
    assert execute(jid, settings, None, True) == JobStatus.FAILED
    assert not cloud
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == UUID(tenant))) == 0
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 0
        assert db.get_one(StudioProject, UUID(created["project_id"])).upload_id is None
    assert not list((settings.data_dir / "tenants" / tenant / "uploads").glob("*/source"))


def test_transport_traces_keep_operation_names_and_remove_signed_locations(caplog):
    import httpcore
    from httpcore._trace import Trace

    logger = logging.getLogger("httpcore.http11")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    request = httpcore.Request("GET", LINK, extensions={"trace": jobs._import_trace})
    headers = [(b"location", REDIRECT.encode())]
    with Trace("receive_response_headers", logger, request) as trace:
        trace.return_value = (b"HTTP/1.1", 302, b"Found", headers)
    with pytest.raises(httpx.ReadError), Trace("receive_response_body", logger, request):
        raise httpx.ReadError("download failed at " + LINK)
    assert "receive_response_headers.complete" in caplog.text and "receive_response_body.failed" in caplog.text
    assert "fixture_" not in caplog.text and headers[0][1] == REDIRECT.encode()
