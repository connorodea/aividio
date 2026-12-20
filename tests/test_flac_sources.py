import hashlib
import subprocess
from uuid import UUID

import httpx
import pytest
from sqlalchemy import func, select

from tests.test_descript_handoff import REDEEM, issue, partner  # noqa: F401 - partner configures the tenant grant
from tests.test_descript_import import _asr, _wav
from tests.upload_fixtures import needs_ffmpeg
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, StudioUsage, Upload, session_scope
from video_studio.graphics.audio_stage import stage_motion_audio
from video_studio.graphics.motion_audio import AudioCue
from video_studio.ingest import UploadRejected, source_path, validate_audio_probe
from video_studio.jobs import execute
from video_studio.media_library import _probe_music
from video_studio.studio import jobs


def encode(tmp_path, name, codec):
    source = tmp_path / "input.wav"
    source.write_bytes(_wav())
    target = tmp_path / name
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-c:a", codec, str(target)], check=True)
    return target


@pytest.mark.parametrize(
    ("family", "fmt", "streams"),
    [
        ("flac", "flac", ["aac"]),
        ("isobmff", "mov,mp4,m4a,3gp,3g2,mj2", ["flac"]),
        ("flac", "flac", ["flac", "flac"]),
    ],
)
def test_container_codec_and_track_count_agree(family, fmt, streams):
    info = {
        "format": {"format_name": fmt, "duration": "2"},
        "streams": [{"codec_type": "audio", "codec_name": s, "sample_rate": "44100", "channels": 1} for s in streams],
    }
    with pytest.raises(UploadRejected, match="native FLAC"):
        validate_audio_probe(info, 20, family)


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "codec", "expected"),
    [
        ("track.flac", "flac", JobStatus.SUCCEEDED),
        ("fake.oga", "flac", JobStatus.FAILED),
        ("fake.m4a", "aac", JobStatus.FAILED),
        ("fake.wav", "pcm_s16le", JobStatus.FAILED),
    ],
)
def test_confirm_partner_flac_verifies_bytes_before_attach(
    client,
    make_tenant,
    partner,  # noqa: F811
    monkeypatch,
    tmp_path,
    name,
    codec,
    expected,
):
    data = encode(tmp_path, name, codec).read_bytes()
    token = issue(client, partner, uri="https://media.example.com/track.FLAC")
    drive, auth = make_tenant()
    response = client.post(REDEEM, headers=auth, json={**token, "drive_id": drive})
    assert response.status_code == 201
    project_id = UUID(response.json()["project_id"])
    with session_scope() as db:
        job_id = db.scalars(select(Job.id).where(Job.tenant_id == UUID(drive))).one()
    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=data)))
    _asr(monkeypatch, lambda *args: ([], "en"))
    assert execute(job_id, get_settings(), None, False) == expected
    with session_scope() as db:
        project = db.get_one(StudioProject, project_id)
        uploads = list(db.scalars(select(Upload).where(Upload.tenant_id == UUID(drive))))
        charges = db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == job_id))
        if expected == JobStatus.SUCCEEDED:
            assert len(uploads) == charges == 1 and uploads[0].id == project.upload_id
            upload = uploads[0]
            assert upload.content_type == "audio/flac" and upload.container == "flac"
            assert upload.sha256 == hashlib.sha256(data).hexdigest()
            assert source_path(get_settings().data_dir, project.tenant_id, upload.id).read_bytes() == data
        else:
            assert not uploads and charges == 0 and project.upload_id is None


@needs_ffmpeg
def test_native_upload_and_music_library_use_verified_flac(client, make_tenant, tmp_path):
    media = encode(tmp_path, "audio.flac", "flac")
    data = media.read_bytes()
    music = _probe_music(media, max_music_seconds=3)
    assert (music.audio_codec, music.container, music.canonical_ext, music.content_type) == (
        "flac",
        "flac",
        ".flac",
        "audio/flac",
    )
    owner, auth = make_tenant()
    one = client.post(
        "/v1/studio/media", headers=auth, files={"file": ("Original.FLAC", data, "application/octet-stream")}
    )
    assert one.status_code == 201
    upload = client.get("/v1/uploads/" + one.json()["upload_id"], headers=auth).json()
    assert upload["content_type"] == "audio/flac" and upload["duration_ms"] == 1250
    digest = hashlib.sha256(data).hexdigest()
    cue = AudioCue(asset_id=upload["id"], asset_sha256=digest, end_frame=10)
    with session_scope() as db, stage_motion_audio(db, UUID(owner), get_settings().data_dir, tmp_path, [cue]) as staged:
        asset = staged[upload["id"]].asset
        assert asset.path.endswith(".flac") and (tmp_path / asset.path).read_bytes() == data
    mislabeled = client.post("/v1/studio/media", headers=auth, files={"file": ("Not WAV.wav", data, "audio/wav")})
    assert mislabeled.status_code == 422


@needs_ffmpeg
@pytest.mark.parametrize("target", ["project_media", "drive_media"])
def test_signed_project_and_drive_put_verify_flac_type_and_content(client, make_tenant, monkeypatch, tmp_path, target):
    from video_studio import worker

    data = encode(tmp_path, "original.flac", "flac").read_bytes()
    owner, auth = make_tenant()
    if target == "drive_media":
        auth = {**auth, "X-Studio-Media-Rights": "customer-owned"}
    queued = []
    monkeypatch.setattr(worker, "enqueue", queued.append)
    monkeypatch.setattr(get_settings(), "public_base_url", "https://testserver")
    name = "Original.flac"
    body = {"add_media": {name: {"content_type": "audio/x-flac", "file_size": len(data)}}}
    receipt = client.post("/v1/descript/jobs/import/" + target, headers=auth, json=body)
    assert receipt.status_code == 201, receipt.text
    link = receipt.json()["upload_urls"][name]
    put = client.put(link["upload_url"], headers={"Content-Type": "application/octet-stream"}, content=data)
    assert put.status_code == 204, put.text
    if target == "project_media":
        _asr(monkeypatch, lambda *args: ([], "en"))
        assert execute(UUID(receipt.json()["job_id"]), get_settings(), None, False) == JobStatus.SUCCEEDED
        up = client.get("/v1/uploads/" + link["asset_id"], headers=auth).json()
        assert up["content_type"] == "audio/flac"
        with session_scope() as db:
            assert db.get(Upload, UUID(link["asset_id"])).container == "flac"
        assert source_path(get_settings().data_dir, UUID(owner), UUID(link["asset_id"])).read_bytes() == data
    else:
        path = "/v1/studio/drive-media/assets/" + link["asset_id"]
        meta = client.get(path, headers=auth)
        assert meta.status_code == 200 and meta.json()["content_type"] == "audio/flac"
        fetched = client.get(path + "/content", headers=auth)
        assert fetched.content == data and fetched.headers["content-type"] == "audio/flac"


@needs_ffmpeg
@pytest.mark.parametrize("cover_type", ["png", "jpg"])
def test_tagged_native_flac_retains_artwork_and_renders_as_audio(client, make_tenant, tmp_path, cover_type):
    from PIL import Image

    from video_studio.ingest import ffprobe
    from video_studio.media_library import MediaLibraryValidationError

    wav = tmp_path / "audio.wav"
    wav.write_bytes(_wav())
    image = tmp_path / ("cover." + cover_type)
    Image.new("RGB", (48, 32), "purple").save(image)
    flac = tmp_path / "with-art.flac"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(wav),
            "-i",
            str(image),
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "flac",
            "-c:v",
            "copy",
            "-disposition:v:0",
            "attached_pic",
            str(flac),
        ],
        check=True,
    )
    assert ffprobe(flac, demuxer="flac")["streams"][1]["disposition"]["attached_pic"] == 1
    with pytest.raises(MediaLibraryValidationError, match="audio only"):
        _probe_music(flac, max_music_seconds=3)
    tenant, auth = make_tenant()
    data = flac.read_bytes()
    accepted = client.post("/v1/studio/media", headers=auth, files={"file": (flac.name, data, "audio/flac")})
    assert accepted.status_code == 201
    project = accepted.json()
    retained = source_path(get_settings().data_dir, UUID(tenant), UUID(project["upload_id"]))
    assert retained.read_bytes() == data
    render = client.post("/v1/studio/projects/" + project["id"] + "/render", headers=auth, json={})
    assert render.status_code == 202, render.text
    jid = render.json()["id"]
    job = client.get("/v1/jobs/" + jid, headers=auth).json()
    assert job["status"] == "succeeded" and job["result"]["file"] == "output.m4a", job["error"]
    from video_studio.storage import job_dir

    output = job_dir(get_settings().data_dir, UUID(tenant), UUID(jid)) / "output.m4a"
    streams = ffprobe(output, demuxer="mov")["streams"]
    assert [(s["codec_type"], s["codec_name"]) for s in streams] == [("audio", "aac")]

    from video_studio import edit_ops as edl_ops
    from video_studio.studio.render import _assemble
    from video_studio.studio.sources import probe

    source = probe(retained, "flac")
    cut = edl_ops.Edl(1250, (edl_ops.Segment(750, 1250, 0), edl_ops.Segment(0, 500, 500)), ())
    assembled, _ = _assemble(source, cut, tmp_path / "assemble", 30, lambda _: None)
    joined_streams = ffprobe(assembled.path, demuxer="matroska")["streams"]
    assert [stream["codec_type"] for stream in joined_streams] == ["audio"]
