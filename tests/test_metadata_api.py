"""metadata.json + cover.jpg through the HTTP API, for topic, script and upload jobs (Celery runs eagerly)."""

import io
import json

import pytest
from PIL import Image

from tests.upload_fixtures import fake_transcriber, make_video, needs_ffmpeg

pytestmark = [pytest.mark.db]

SCRIPT = "Bread needs only four things.\n\nFlour, water, salt and yeast.\n\nTime does the rest."


def _get(client, url):
    return client.get(url.removeprefix("http://testserver"))


def _check_bundle(client, h, other, job_id):
    job = client.get(f"/v1/jobs/{job_id}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["metadata"]["source"] == "fallback"  # tests run offline: no script LLM
    links = client.get(f"/v1/jobs/{job_id}/files", headers=h).json()["files"]
    assert {"metadata.json", "cover.jpg", "output.mp4"} <= set(links)

    r = _get(client, links["metadata.json"])
    assert r.status_code == 200 and r.headers["content-type"] == "application/json"
    meta = r.json()
    assert 0 < len(meta["title"]) <= 100 and meta["description"].strip()
    assert 3 <= len(meta["hashtags"]) <= 8 and all(t.startswith("#") for t in meta["hashtags"])
    assert meta["title"] == job["result"]["metadata"]["title"]

    r = _get(client, links["cover.jpg"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    img = Image.open(io.BytesIO(r.content))
    assert img.format == "JPEG" and img.size == (1080, 1920)
    box, safe = meta["cover"]["text_box"], meta["cover"]["safe_zone"]
    assert safe[0] <= box[0] and safe[1] <= box[1] and box[2] <= safe[2] and box[3] <= safe[3]

    # Tenant isolation: another tenant's key sees none of it.
    assert client.get(f"/v1/jobs/{job_id}", headers=other).status_code == 404
    assert client.get(f"/v1/jobs/{job_id}/files", headers=other).status_code == 404
    # A tampered token for the new files is refused.
    token = links["cover.jpg"].rsplit("/", 1)[1]
    assert client.get(f"/v1/media/{token[:-3]}xyz").status_code == 403
    return links, meta


def _purge(client, h, job_id, links):
    r = client.post(f"/v1/jobs/{job_id}/purge", json={"confirm_downloaded": True}, headers=h)
    assert r.status_code == 200 and r.json()["purged_at"]
    assert _get(client, links["metadata.json"]).status_code == 404
    assert _get(client, links["cover.jpg"]).status_code == 404
    assert client.get(f"/v1/jobs/{job_id}/files", headers=h).status_code == 410


@needs_ffmpeg
@pytest.mark.render
def test_topic_job_bundle_download_isolation_and_purge(client, make_tenant):
    _, h = make_tenant("meta-topic")
    _, other = make_tenant("meta-other")
    r = client.post("/v1/jobs", json={"topic": "How bees make honey"}, headers=h)
    assert r.status_code == 202, r.text
    links, meta = _check_bundle(client, h, other, r.json()["id"])
    assert meta["cover"]["frame"] == "visual_00"
    assert (
        client.post(f"/v1/jobs/{r.json()['id']}/purge", json={"confirm_downloaded": True}, headers=other).status_code
        == 404
    )
    _purge(client, h, r.json()["id"], links)


@needs_ffmpeg
@pytest.mark.render
def test_script_job_bundle_quotes_the_script(client, make_tenant):
    _, h = make_tenant("meta-script")
    _, other = make_tenant("meta-other2")
    r = client.post("/v1/jobs", json={"topic": "Simple bread", "script": SCRIPT}, headers=h)
    assert r.status_code == 202, r.text
    links, meta = _check_bundle(client, h, other, r.json()["id"])
    assert meta["description"].startswith("Bread needs only four things. Flour, water, salt and yeast.")
    _purge(client, h, r.json()["id"], links)


@needs_ffmpeg
@pytest.mark.render
def test_upload_job_bundle(client, make_tenant, tmp_path, monkeypatch):
    from tests.test_upload_api import upload

    monkeypatch.setattr("video_studio.caption_pipeline.whisper_transcriber", lambda settings, **_: fake_transcriber())
    monkeypatch.setattr("video_studio.caption_pipeline.load_speech_model", lambda settings: None)
    _, h = make_tenant("meta-upload")
    _, other = make_tenant("meta-other3")
    up = upload(client, h, make_video(tmp_path / "talk.mp4", 4.0, "640x360").read_bytes())
    r = client.post("/v1/jobs", json={"source_upload_id": up["id"], "captions": {"zoom": False}}, headers=h)
    assert r.status_code == 202, r.text
    links, meta = _check_bundle(client, h, other, r.json()["id"])
    assert meta["cover"]["frame"].startswith("output.mp4@")
    _purge(client, h, r.json()["id"], links)


def test_files_of_an_unfinished_job_are_not_listed(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, h = make_tenant("meta-queued")
    job = client.post("/v1/jobs", json={"topic": "still queued"}, headers=h).json()
    assert client.get(f"/v1/jobs/{job['id']}/files", headers=h).status_code == 409


@needs_ffmpeg
@pytest.mark.render
def test_edit_keeps_metadata_and_redraws_cover(client, make_tenant, data_dir):
    import uuid

    from video_studio.storage import job_dir

    tenant_id, h = make_tenant("meta-edit")
    parent = client.post("/v1/jobs", json={"topic": "Why cats purr"}, headers=h).json()
    parent = client.get(f"/v1/jobs/{parent['id']}", headers=h).json()
    assert parent["status"] == "succeeded", parent["error"]
    r = client.post(
        f"/v1/jobs/{parent['id']}/edits", json={"captions": [{"index": 0, "text": "Kittens vibrate"}]}, headers=h
    )
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert child["status"] == "succeeded", child["error"]
    parent_dir = job_dir(data_dir, uuid.UUID(tenant_id), uuid.UUID(parent["id"]))
    d = job_dir(data_dir, uuid.UUID(tenant_id), uuid.UUID(child["id"]))
    assert (d / "cover.jpg").is_file()
    child_meta = json.loads((d / "metadata.json").read_text())
    parent_meta = json.loads((parent_dir / "metadata.json").read_text())
    assert child_meta["title"] == parent["result"]["metadata"]["title"]
    assert {"kittens", "vibrate"} <= set(child_meta["tags"])
    assert "kittens" not in parent_meta["tags"]


@needs_ffmpeg
@pytest.mark.render
def test_a_failed_bundle_does_not_fail_the_rendered_job(client, make_tenant, monkeypatch):
    def broken(*_args, **_kwargs):
        raise ValueError("cover frame unreadable")

    monkeypatch.setattr("video_studio.metadata.write_bundle", broken)
    _, h = make_tenant("meta-broken")
    r = client.post("/v1/jobs", json={"topic": "Why the sky is blue"}, headers=h)
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    assert "metadata" not in job["result"]
    files = client.get(f"/v1/jobs/{job['id']}/files", headers=h).json()["files"]
    assert "output.mp4" in files and "metadata.json" not in files
