"""Private publications from finished Studio cuts through authenticated HTTP, FFmpeg and PostgreSQL."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from tests.test_studio_api import project_from, run
from tests.upload_fixtures import make_video, needs_ffmpeg
from video_studio import objectstore, storage
from video_studio.config import get_settings
from video_studio.db import StudioProject, session_scope, utcnow
from video_studio.descript_publish_model import PublishedPage, PublishedRevision

META = "/v1/descript/published_projects/"


@pytest.fixture
def rendered(client, make_tenant, tmp_path):
    owner, auth = make_tenant()
    project = project_from(client, auth, make_video(tmp_path / "source.mp4", 2.0, "320x180").read_bytes(), "Cut one")
    pid = UUID(project["id"])
    with session_scope() as db:
        db.get_one(StudioProject, pid).transcript = {
            "language": "en",
            "words": [["First.", 0, 800], ["Take.", 900, 1400]],
        }
    job = run(client, auth, client.post(f"/v1/studio/projects/{pid}/render", headers=auth, json={}))
    assert job["status"] == "succeeded", job["error"]
    return UUID(owner), auth, pid, UUID(job["id"])


def publish(client, headers, pid, jid):
    return client.post(
        f"/v1/studio/projects/{pid}/private-publications", json={"render_job_id": str(jid)}, headers=headers
    )


@needs_ffmpeg
def test_private_published_render_republish_with_concurrent_readers(client, make_tenant, rendered, monkeypatch):
    owner, auth, pid, jid = rendered
    _, foreign = make_tenant()
    with ThreadPoolExecutor(2) as pool:
        outputs = [r.result() for r in [pool.submit(publish, client, auth, pid, jid) for _ in range(2)]]
    assert [r.status_code for r in outputs] == [201, 201]
    assert outputs[0].json() == outputs[1].json()
    slug = outputs[0].json()["slug"]
    assert outputs[0].json()["share_url"].endswith("/published/" + slug)
    detail = f"/v1/descript/projects/{pid}"
    first_publish = client.get(detail, headers=auth).json()["publishes"][0]
    meta = client.get(META + slug, headers=auth)
    assert meta.status_code == 200, meta.text
    body = meta.json()
    assert body["privacy"] == "private" and body["project_id"] == str(pid) and body["publish_type"] == "video"
    assert body["metadata"]["duration_seconds"] == 2.0 and body["metadata"]["title"] == "Cut one"
    assert body["subtitles"].startswith("WEBVTT\n") and "First." in body["subtitles"]
    old_url = body["download_url"]
    binary = client.get(old_url, headers=auth)
    assert binary.status_code == 200 and binary.content[4:8] == b"ftyp"
    assert client.get(old_url + "?captions=1", headers=auth).text == body["subtitles"]
    assert client.get(old_url, headers={**auth, "Range": "bytes=0-31"}).content == binary.content[:32]
    assert client.get(META + slug).status_code == 401 and client.get(META + slug, headers=foreign).status_code == 404
    assert client.get(old_url).status_code == 401 and client.get(old_url, headers=foreign).status_code == 404
    assert client.get("/v1/media/" + old_url.rsplit("/", 1)[1]).status_code == 403
    assert client.get(META + uuid4().hex, headers=auth).status_code == 404
    assert publish(client, foreign, pid, jid).status_code == 404
    purge = f"/v1/jobs/{jid}/purge"
    assert client.post(purge, headers=auth, json={"confirm_downloaded": True}).status_code == 409
    with session_scope() as db:
        project = db.get_one(StudioProject, pid)
        project.name = "Cut two"
        project.transcript = {"language": "en", "words": [["Second.", 0, 800]]}
    assert client.get(META + slug, headers=auth).json()["subtitles"] == body["subtitles"]
    latest = run(client, auth, client.post(f"/v1/studio/projects/{pid}/render", headers=auth, json={}))
    assert latest["status"] == "succeeded"
    assert publish(client, auth, pid, latest["id"]).json() == outputs[0].json()
    changed = client.get(META + slug, headers=auth).json()
    assert changed["metadata"]["title"] == "Cut two" and "Second." in changed["subtitles"]
    republished = client.get(detail, headers=auth).json()["publishes"]
    assert len(republished) == 1 and republished[0]["name"] == "Cut two"
    assert republished[0]["published_at"] == first_publish["published_at"]
    assert republished[0]["updated_at"] > first_publish["updated_at"]
    assert client.get(old_url + "?captions=1", headers=auth).text == body["subtitles"]
    assert client.get(old_url, headers=auth).content == binary.content
    assert publish(client, auth, pid, jid).status_code == 409
    assert client.post(purge, headers=auth, json={"confirm_downloaded": True}).status_code == 409
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(PublishedPage).where(PublishedPage.project_id == pid)) == 1
        db.get_one(PublishedRevision, jid).retain_until = utcnow() - timedelta(seconds=1)
    assert client.post(purge, headers=auth, json={"confirm_downloaded": True}).status_code == 200
    assert client.get(old_url, headers=auth).status_code == 404
    monkeypatch.setattr(storage.time, "time", lambda: utcnow().timestamp() + 3600)
    assert client.get(changed["download_url"], headers=auth).status_code == 403
    with session_scope() as db:
        db.get_one(StudioProject, pid).deleted_at = utcnow()
    assert client.get(META + slug, headers=auth).status_code == 404


@needs_ffmpeg
def test_s3_publication_uses_verified_canonical_objects_and_refuses_tampering(client, rendered, monkeypatch):
    owner, auth, pid, jid = rendered
    directory = storage.job_dir(get_settings().data_dir, owner, jid)
    objects = {
        objectstore.object_key(owner, jid, name): (directory / name).read_bytes()
        for name in ("output.mp4", "transcript.vtt")
    }

    class Store:
        def exists(self, key):
            return key in objects

        def get_file(self, key, path):
            Path(path).write_bytes(objects[key])

    monkeypatch.setattr(objectstore, "from_settings", lambda _: Store())
    monkeypatch.setattr(get_settings(), "storage_backend", "s3")
    key = objectstore.object_key(owner, jid, "output.mp4")
    original = objects[key]
    objects[key] = b"wrong object"
    assert publish(client, auth, pid, jid).status_code == 409
    objects[key] = original
    response = publish(client, auth, pid, jid)
    assert response.status_code == 201
    meta = client.get(META + response.json()["slug"], headers=auth).json()
    assert (
        hashlib.sha256(client.get(meta["download_url"], headers=auth).content).digest()
        == hashlib.sha256(original).digest()
    )
    objects[key] = b"changed"
    assert client.get(meta["download_url"], headers=auth).status_code == 409
