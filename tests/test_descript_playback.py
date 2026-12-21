"""An open player renews only its own authorized publication revision."""

from datetime import timedelta
from uuid import UUID

import pytest

from tests.test_descript_publish import META
from tests.test_descript_publish_jobs import JOBS, POST
from tests.test_descript_publish_jobs import media_project as media_project
from tests.upload_fixtures import needs_ffmpeg
from video_studio import storage, worker
from video_studio.config import get_settings
from video_studio.db import JobStatus, StudioProject, session_scope, utcnow
from video_studio.descript_publish_model import PublishedRevision
from video_studio.jobs import execute


@pytest.fixture
def publish(client, media_project, monkeypatch):
    _, owner, pid = media_project
    monkeypatch.setattr(worker, "enqueue", lambda _: None)

    def make(level, media_type="Video"):
        posted = client.post(
            POST, headers=owner, json={"project_id": pid, "access_level": level, "media_type": media_type}
        )
        assert posted.status_code == 201, posted.text
        jid = UUID(posted.json()["job_id"])
        assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
        result = client.get(f"{JOBS}/{jid}", headers=owner).json()["result"]
        return jid, result["share_url"].rsplit("/", 1)[1], result["download_url"]

    return make


@needs_ffmpeg
def test_shared_player_survives_expiry_but_follows_replacement_withdrawal_and_deletion(
    client, media_project, publish, monkeypatch
):
    from video_studio import descript_publish

    _, owner, pid = media_project
    monkeypatch.setattr(get_settings(), "signed_url_ttl_s", 30)
    jid, slug, direct = publish("unlisted")
    url = f"/v1/studio/shared/{slug}"
    view = client.get(url)
    marker = view.headers["x-studio-playback-revision"]
    assert len(marker) == 64 and marker != jid.hex
    assert "noindex" in view.headers["x-robots-tag"]
    playback = f"{url}/playback/{marker}"
    original = client.get(direct, headers={"Range": "bytes=0-31"})
    assert original.status_code == 206 and original.content[4:8] == b"ftyp"
    with monkeypatch.context() as future:
        moment = utcnow() + timedelta(minutes=1)
        future.setattr(descript_publish, "utcnow", lambda: moment)
        future.setattr(storage.time, "time", lambda: moment.timestamp())
        assert client.get(direct).status_code == 403
        renewed = client.get(playback, headers={"Range": "bytes=0-31"})
        assert renewed.status_code == 206 and renewed.content == original.content
        assert renewed.headers["content-range"] == original.headers["content-range"]
        assert "no-store" in renewed.headers["cache-control"] and "noindex" in renewed.headers["x-robots-tag"]
        assert "Original." in client.get(playback, params={"captions": True}).text
    current, _, direct = publish("public")
    new = f"{url}/playback/{client.get(url).headers['x-studio-playback-revision']}"
    assert client.get(playback).status_code == 403
    assert client.get(new).status_code == 200
    response = client.post(
        f"/v1/studio/projects/{pid}/private-publications", headers=owner, json={"render_job_id": str(current)}
    )
    assert response.status_code == 201
    for target in (new, new + "?captions=true", direct):
        assert client.get(target).status_code == 404
    publish("public")
    assert client.get(new).status_code == 403 and client.get(direct).status_code == 403
    current_url = f"{url}/playback/{client.get(url).headers['x-studio-playback-revision']}"
    with session_scope() as db:
        db.get_one(StudioProject, UUID(pid)).deleted_at = utcnow()
    assert client.get(current_url).status_code == 404


@needs_ffmpeg
def test_private_player_requires_owner_and_retains_historical_revision_only_until_deadline(
    client, media_project, make_tenant, publish
):
    _, owner, pid = media_project
    _, other = make_tenant()
    jid, slug, _ = publish("private")
    marker = client.get(META + slug, headers=owner).headers["x-studio-playback-revision"]
    assert marker == jid.hex
    playback = f"/v1/studio/published/{slug}/playback/{marker}"
    assert client.get(playback).status_code == 401
    assert client.get(playback, headers=other).status_code == 404
    assert client.get(playback, headers={**owner, "Range": "bytes=0-31"}).status_code == 206
    with session_scope() as db:
        db.get_one(StudioProject, UUID(pid)).transcript = {"language": "en", "words": [["Next edition.", 100, 800]]}
    _, audio, _ = publish("private", "Audio")
    audio_revision = client.get(META + audio, headers=owner).headers["x-studio-playback-revision"]
    audio_view = f"/v1/studio/published/{audio}/playback"
    assert client.get(f"{audio_view}/{marker}", headers=owner).status_code == 404
    assert client.get(f"{audio_view}/{audio_revision}", headers=owner).headers["content-type"].startswith("audio/mp4")
    publish("public")
    captions = client.get(playback, headers=owner, params={"captions": True})
    assert captions.status_code == 200 and "Original." in captions.text and "Next edition." not in captions.text
    assert client.get(playback, headers=other).status_code == 404
    with session_scope() as db:
        pinned = db.get_one(PublishedRevision, jid)
        assert pinned.retain_until > utcnow()
        pinned.retain_until = utcnow() - timedelta(seconds=1)
    assert client.get(playback, headers=owner).status_code == 410
