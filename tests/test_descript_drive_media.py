"""Real PostgreSQL, the native runner and the rights-checked SQLite/FFmpeg media library."""

import hashlib
import io
import wave
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image
from sqlalchemy import func, select, update

from tests.upload_fixtures import needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, StudioUsage, session_scope, utcnow
from video_studio.direct_upload import TTL
from video_studio.jobs import RetryableJobError, claim, execute, requeue_lost
from video_studio.providers import netguard
from video_studio.studio import drive_import, jobs

POST = "/v1/descript/jobs/import/drive_media"
JOBS = "/v1/descript/jobs"
NATIVE = "/v1/studio/drive-media"
RIGHTS = {"X-Studio-Media-Rights": "customer-owned"}
SOURCE = "https://source.example/file?signature=secret-drive-test"
PUT_HEADERS = {"Content-Type": "application/octet-stream"}


def sound(ms=1250):
    result = io.BytesIO()
    with wave.open(result, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(32 * ms))
    return result.getvalue()


def image_bytes():
    result = io.BytesIO()
    Image.new("RGB", (64, 64), (25, 80, 196)).save(result, "PNG")
    return result.getvalue()


@pytest.fixture
def setup(make_tenant, monkeypatch):
    tenant, auth = make_tenant()
    deliveries = []
    monkeypatch.setattr(worker, "enqueue", deliveries.append)
    monkeypatch.setattr(netguard, "public_addresses", lambda *args: ["93.184.216.34"])
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "https://workspace.example")
    get_settings.cache_clear()
    yield UUID(tenant), {**auth, **RIGHTS}, deliveries
    get_settings.cache_clear()


def run(jid, final=True):
    return execute(UUID(str(jid)), get_settings(), None, final)


@needs_ffmpeg
def test_search_folder_open_and_import_by_stable_id(client, setup, make_tenant, monkeypatch):
    from tests.test_descript_search import results
    from video_studio.media_library import delete_media_item

    tenant, auth, _ = setup
    _, foreign = make_tenant()
    source = {"url": SOURCE}
    media = {"Été%_/Day/blue.png": source, "Été%_/Evening/night.png": source, "Été%_Else/out.png": source}
    created = client.post(POST, headers=auth, json={"add_media": media})
    assert created.status_code == 201
    hit, sibling = results(client, auth, "été%_", type="media_library_folder")
    assert hit["name"] == "Été%_" and sibling["name"] == "Été%_Else"
    assert hit["url"].endswith("/library/folders/" + hit["folder_id"])
    parent = f"{NATIVE}/folders/{hit['folder_id']}"
    contents = client.get(parent, headers=auth).json()
    assert [f["name"] for f in contents["folders"]] == ["Day", "Evening"]
    assert contents["files"] == [] and contents["path"] == hit["name"]
    day = contents["folders"][0]["id"]
    child = f"{NATIVE}/folders/{day}"
    assert client.get(child, headers=auth).json()["files"] == []
    assert client.get(child, headers=foreign).status_code == 404
    assert client.get(child).status_code == 401
    assert results(client, foreign, "%_", type="media_library_folder") == []
    assert results(client, auth, "Day", type="media_library_folder")[0]["folder_id"] == day
    newer = client.post(POST, headers=auth, json={"folder_id": day, "add_media": {"followup.png": source}})
    assert newer.status_code == 201 and newer.json()["folder_id"] == day
    assert (
        client.post(
            POST, headers={**foreign, **RIGHTS}, json={"folder_id": day, "add_media": {"x.png": source}}
        ).status_code
        == 404
    )
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=image_bytes()))
    )
    assert run(created.json()["job_id"]) == JobStatus.SUCCEEDED
    assert run(newer.json()["job_id"]) == JobStatus.SUCCEEDED
    items = client.get(child, headers=auth).json()["files"]
    assert [f["name"] for f in items] == ["blue.png", "followup.png"]
    assert client.get(f"{NATIVE}/assets/{items[0]['id']}/content", headers=auth).content == image_bytes()
    latest = results(client, auth, "Day", type="media_library_folder")[0]["updated_at"]
    assert results(client, auth, "Day", type="media_library_folder", updated_after=latest, updated_before=latest)
    assert not results(client, auth, "Day", type="media_library_folder", updated_before="2000-01-01")
    delete_media_item(get_settings().data_dir, tenant, items[0]["id"])
    assert client.get(child, headers=auth).json()["files"] == items[1:]
    assert not results(client, auth, "Day", type="media_library_folder", updated_before=latest)
    assert results(client, auth, "Day", type="media_library_folder")[0]["folder_id"] == day


@needs_ffmpeg
def test_workspace_multiple_real_items_and_replay(client, setup, make_tenant, monkeypatch, caplog):
    tenant, auth, sent = setup
    _, other = make_tenant()
    auth = {**auth, "Idempotency-Key": "workspace-import"}
    files = {"Rushes/Day 1/Voice #2.wav": sound(1250), "Rushes/Art/Blue.png": image_bytes(), "Outro.wav": sound(2100)}
    refs = {name: {"url": SOURCE.replace("/file", f"/{n}")} for n, name in enumerate(files)}
    calls = []

    def fetch(request):
        index = int(request.url.path[1:])
        calls.append(index)
        return httpx.Response(200, content=list(files.values())[index])

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    post = client.post(POST, headers=auth, json={"add_media": refs})
    assert post.status_code == 201, post.text
    receipt = post.json()
    jid = UUID(receipt["job_id"])
    assert receipt["drive_id"] == str(tenant) and receipt["folder_id"] == "root" and "upload_urls" not in receipt
    assert client.post(POST, headers=auth, json={"add_media": refs}).json() == receipt and sent == [jid]
    changed = {**refs, "Outro.wav": {"url": SOURCE}}
    assert client.post(POST, headers=auth, json={"add_media": changed}).status_code == 409
    assert client.get(f"{JOBS}/{jid}", headers=other).status_code == 404
    with session_scope() as db:
        for item in drive_import.manifest(db, jid):
            assert "secret-drive-test" not in item.sealed_url
        assert db.scalar(select(func.count()).select_from(StudioProject).where(StudioProject.tenant_id == tenant)) == 0
    assert run(jid) == JobStatus.SUCCEEDED and sorted(calls) == [0, 1, 2]
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()
    assert result["job_state"] == "stopped" and result["result"]["status"] == "success"
    assert result["result"]["media_status"] == {
        name: (
            {"status": "success"}
            if name.endswith(".png")
            else {"status": "success", "duration_seconds": 1.25 if "#" in name else 2.1}
        )
        for name in files
    }
    assert result["result"]["media_seconds_used"] == 3.35 and "project_id" not in result
    assert client.get(JOBS, headers=auth, params={"type": "import/drive_media"}).json()["data"] == [result]
    assert client.get(JOBS, headers=auth, params={"project_id": str(uuid4())}).json()["data"] == []
    rows = client.get(f"{NATIVE}/imports/{jid}/assets", headers=auth).json()
    assert client.get(f"{NATIVE}/imports/{jid}/assets", headers=other).status_code == 404
    for row in rows:
        content = files[row["reference"]]
        path = f"{NATIVE}/assets/{row['asset_id']}"
        assert (
            client.get(path, headers=other).status_code
            == client.get(path + "/content", headers=other).status_code
            == 404
        )
        assert client.get(path, headers=auth).json()["sha256"] == hashlib.sha256(content).hexdigest()
        assert client.get(path + "/content", headers=auth).content == content
        catalog = drive_import.library().get(tenant, row["asset_id"])
        assert catalog.attestation.license_basis == "customer-owned" and catalog.attestation.attested_by.startswith(
            "api-key:"
        )
    nested = next(row["folder_id"] for row in rows if "#" in row["reference"])
    child = {"folder_id": nested, "add_media": {"piece.wav": {"url": SOURCE}}}
    resp = client.post(POST, headers={**auth, "Idempotency-Key": "child"}, json=child)
    assert resp.status_code == 201 and resp.json()["folder_id"] == nested
    assert client.post(POST, headers={**other, **RIGHTS}, json=child).status_code == 404
    with session_scope() as db:
        used = db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()
        assert len(used) == 2 and sum(x.quantity for x in used) == pytest.approx(3.35 / 60)
        assert all(x.project_id is None for x in used)
    assert "secret-drive-test" not in caplog.text


@needs_ffmpeg
def test_partial_failure_and_cancellation_while_fetching(client, setup, monkeypatch):
    _, auth, _ = setup
    refs = {"first.wav": {"url": SOURCE}, "second.wav": {"url": SOURCE.replace("/file", "/bad")}}

    def submit():
        return UUID(client.post(POST, headers=auth, json={"add_media": refs}).json()["job_id"])

    jid = submit()
    monkeypatch.setattr(
        jobs,
        "fetch_transport",
        httpx.MockTransport(lambda r: httpx.Response(200, content=b"invalid" if r.url.path == "/bad" else sound())),
    )
    assert run(jid) == JobStatus.SUCCEEDED
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]
    assert result["status"] == "partial" and result["media_seconds_used"] == 1.25
    assert result["media_status"]["second.wav"]["status"] == "error"
    bad = submit()
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(403)))
    assert run(bad) == JobStatus.FAILED
    assert client.get(f"{JOBS}/{bad}", headers=auth).json()["result"] == {
        "status": "error",
        "error_message": "No media files were imported.",
    }
    stopped = submit()

    def cancel_at_second(request):
        if request.url.path == "/bad":
            assert client.delete(f"{JOBS}/{stopped}", headers=auth).status_code == 204
            assert client.get(f"{JOBS}/{stopped}", headers=auth).json()["job_state"] == "running"
        return httpx.Response(200, content=sound())

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(cancel_at_second))
    assert run(stopped) == JobStatus.CANCELLED
    assert [r["state"] for r in client.get(f"{NATIVE}/imports/{stopped}/assets", headers=auth).json()] == [
        "success",
        "cancelled",
    ]


@needs_ffmpeg
def test_recover_catalog_commit_without_refetch_or_duplicate_charge(client, setup, monkeypatch):
    tenant, auth, _ = setup
    jid = UUID(client.post(POST, headers=auth, json={"add_media": {"owned.wav": {"url": SOURCE}}}).json()["job_id"])
    seen = []

    def fetch(request):
        seen.append(True)
        return httpx.Response(200, content=sound())

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    real_record = drive_import.record

    def fail(*args):
        raise OSError("simulated process failure after catalog commit")

    monkeypatch.setattr(drive_import, "record", fail)
    with pytest.raises(RetryableJobError):
        run(jid, False)
    monkeypatch.setattr(drive_import, "record", real_record)
    assert run(jid) == JobStatus.SUCCEEDED and len(seen) == 1 and len(drive_import.library().list(tenant)) == 1
    with session_scope() as db:
        assert len(db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()) == 1


@needs_ffmpeg
def test_mixed_signed_put_integrity_and_expiry(client, setup, monkeypatch):
    tenant, auth, sent = setup
    blob = sound(800)
    request = {
        "add_media": {
            "A/first.wav": {"file_size": len(blob), "content_type": "audio/wav"},
            "A/second.wav": {"file_size": len(blob), "content_type": "audio/wav"},
            "A/last.wav": {"url": SOURCE},
        }
    }
    auth = {**auth, "Idempotency-Key": "mixed-batch"}
    post = client.post(POST, headers=auth, json=request)
    assert post.status_code == 201, post.text
    first = post.json()
    assert post.headers["cache-control"] == "private, no-store"
    jid, links = UUID(first["job_id"]), first["upload_urls"]
    assert len(links) == 2 and claim(jid) is None and not sent
    url = links["A/first.wav"]["upload_url"]
    assert client.put(url + "X", headers=PUT_HEADERS, content=blob).status_code == 404
    assert client.put(url, headers=PUT_HEADERS, content=blob[:-1]).status_code == 400
    assert client.put(url, headers=PUT_HEADERS, content=b"x" * len(blob)).status_code == 400
    assert client.put(url, headers=PUT_HEADERS, content=blob).status_code == 204 and not sent
    assert client.put(url, headers=PUT_HEADERS, content=blob).status_code == 204
    assert client.put(url, headers=PUT_HEADERS, content=blob[:-1] + b"x").status_code == 409
    assert client.post(POST, headers=auth, json=request).json() == first
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(200, content=sound(1300)))
    )
    # The sweep closes only the missing artifact; accepted files and URL sources still complete.
    with session_scope() as db:
        db.get_one(Job, jid).created_at = utcnow() - timedelta(hours=4)
        # requeue_lost expires 100 waiting Drive jobs of every tenant per pass, and the shard database is shared: make
        # earlier tests' waiting jobs too young to be picked, so this job stays inside the batch.
        db.execute(
            update(Job)
            .where(
                Job.kind == drive_import.KIND,
                Job.status == JobStatus.QUEUED,
                Job.stage == drive_import.WAIT,
                Job.created_at <= utcnow() - TTL,
                Job.id != jid,
            )
            .values(created_at=utcnow())
        )
    assert jid in requeue_lost(lost_after_s=0)
    assert run(jid) == JobStatus.SUCCEEDED
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]
    assert (
        result["status"] == "partial"
        and result["media_seconds_used"] == 2.1
        and len(drive_import.library().list(tenant)) == 2
    )
    assert "expired" in result["media_status"]["A/second.wav"]["error_message"]


@pytest.mark.parametrize(
    "change,code",
    [
        ({"add_media": {}}, 400),
        ({"add_media": {"../oops.wav": {"url": SOURCE}}}, 400),
        ({"add_media": {"x.wav": {"url": "http://localhost/file"}}}, 400),
        ({"callback_url": "http://localhost/callback"}, 400),
        ({"folder_id": None}, 400),
        ({"add_media": {"test.wav": {"url": SOURCE, "language": "en"}}}, 400),
        ({"add_media": {"bad.wav": {"file_size": 25, "content_type": "video/mp4"}}}, 400),
    ],
)
def test_reject_invalid_batch_before_dispatch(client, setup, change, code):
    _, auth, sent = setup
    resp = client.post(POST, headers=auth, json={"add_media": {"a.wav": {"url": SOURCE}}, **change})
    assert resp.status_code == code and not sent


def test_rights_mandatory_and_queued_cancel(client, setup, make_tenant):
    _, auth, sent = setup
    _, other = make_tenant()
    body = {"add_media": {"x.wav": {"file_size": 50, "content_type": "audio/wav"}}}
    assert client.post(POST, json=body, headers={k: v for k, v in auth.items() if k not in RIGHTS}).status_code == 403
    assert client.post(POST, json=body).status_code == 401
    submitted = client.post(POST, headers=auth, json=body).json()
    jid = UUID(submitted["job_id"])
    assert client.delete(f"{JOBS}/{jid}", headers=other).status_code == 404
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    assert (
        client.put(submitted["upload_urls"]["x.wav"]["upload_url"], headers=PUT_HEADERS, content=bytes(50)).status_code
        == 409
    )
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["job_state"] == "cancelled" and not sent


@needs_ffmpeg
def test_late_attempt_cannot_overwrite_the_winner(client, setup, monkeypatch):
    tenant, auth, _ = setup
    body = {"add_media": {"take.wav": {"url": SOURCE}}}
    jid = UUID(client.post(POST, headers=auth, json=body).json()["job_id"])
    seen = []

    def fetch(_request):
        seen.append(True)
        if len(seen) == 1:
            with session_scope() as db:
                db.get_one(Job, jid).heartbeat_at = utcnow() - timedelta(hours=1)
            assert run(jid) == JobStatus.SUCCEEDED
            return httpx.Response(200, content=sound(1800))
        return httpx.Response(200, content=sound(1350))

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    assert run(jid) == JobStatus.SUCCEEDED and len(seen) == 2
    data = client.get(f"{JOBS}/{jid}", headers=auth).json()
    assert data["result"]["media_seconds_used"] == 1.35
    assert [a.duration_ms for a in drive_import.library().list(tenant)] == [1350]
    with session_scope() as db:
        assert db.get_one(Job, jid).attempts == 2
        assert db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == jid)) == 1


@needs_ffmpeg
def test_last_put_dispatches_and_recovery_of_lost_broker_ack(client, setup, monkeypatch):
    _, auth, _ = setup
    blob = sound(1000)
    req = {"add_media": {k: {"file_size": len(blob), "content_type": "audio/wav"} for k in ("one.wav", "two.wav")}}
    receipt = client.post(POST, headers=auth, json=req).json()
    jid, links = UUID(receipt["job_id"]), receipt["upload_urls"]
    attempts = []

    def unavailable(job_id):
        attempts.append(job_id)
        raise OSError("simulated unavailable broker")

    monkeypatch.setattr(worker, "enqueue", unavailable)
    for name in ("one.wav", "two.wav"):
        assert client.put(links[name]["upload_url"], content=blob, headers=PUT_HEADERS).status_code == 204
    assert attempts == [jid]
    assert jid in requeue_lost(lost_after_s=0)
    assert run(jid) == JobStatus.SUCCEEDED
    for uploaded in links.values():
        assert client.put(uploaded["upload_url"], content=blob, headers=PUT_HEADERS).status_code == 204
    assert attempts == [jid]
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]["media_seconds_used"] == 2


def test_oversize_direct_upload_rejected_before_reserving(make_tenant, client, monkeypatch):
    _, auth = make_tenant(plan="free")
    monkeypatch.setattr(worker, "enqueue", lambda jid: pytest.fail("unexpected dispatch"))
    body = {"add_media": {"large.wav": {"file_size": 51 * 1024 * 1024, "content_type": "audio/wav"}}}
    assert client.post(POST, headers=auth | RIGHTS, json=body).status_code == 429


@pytest.mark.usefixtures("only_own_webhooks")
def test_signed_callback_on_cancel_matches_status_and_replays(client, setup, monkeypatch):
    import json

    from video_studio import webhooks
    from video_studio.db import WebhookDelivery, WebhookSecret
    from video_studio.tenant_secrets import open_

    tenant, auth, _ = setup
    settings = get_settings()
    headers = {**auth, "Idempotency-Key": "drive-callback"}
    callback = "https://receiver.example/receiver-secret?access=private-test-query"
    files = {"take.wav": {"content_type": "audio/wav", "file_size": 4044}}
    body = {"callback_url": callback, "add_media": files}
    created = client.post(POST, json=body, headers=headers)
    assert created.status_code == 201
    jid = UUID(created.json()["job_id"])
    assert client.post(POST, json=body, headers=headers).json() == created.json()
    for changed in ({"add_media": files}, {**body, "callback_url": callback + "2"}):
        assert client.post(POST, json=changed, headers=headers).status_code == 409
    with session_scope() as db:
        job = db.get_one(Job, jid)
        record = db.scalar(select(WebhookDelivery).where(WebhookDelivery.job_id == jid))
        assert "private-test-query" not in str(job.options) and "receiver-secret" not in str(job.options)
        assert record.url == "https://receiver.example" and "private-test-query" not in record.descript_target
        assert open_(settings.signing_secret, tenant, record.descript_target) == callback
        secret = open_(settings.signing_secret, tenant, db.get_one(WebhookSecret, tenant).sealed)
    sent = []

    def receive(request):
        if request.headers["host"] == "receiver.example":
            sent.append(request)
        return httpx.Response(204)

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(receive))
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    expected = client.get(f"{JOBS}/{jid}", headers=auth).json()
    assert expected["job_state"] == "cancelled" and "private-test-query" not in str(expected)
    webhooks.deliver_due(settings)
    webhooks.deliver_due(settings)
    assert len(sent) == 1
    request = sent[0]
    assert request.url.path == "/receiver-secret" and request.url.query == b"access=private-test-query"
    signature = request.headers["x-vs-signature"]
    time_sent = int(signature.split(",")[0].removeprefix("t="))
    assert signature == webhooks.sign(secret, time_sent, request.content)
    assert json.loads(request.content) == expected
