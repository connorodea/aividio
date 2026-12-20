"""Decode the files returned by official publish jobs and verify native default geometry."""

import json
import subprocess
from uuid import UUID

import pytest

from tests.test_studio_api import project_from
from tests.upload_fixtures import needs_ffmpeg
from video_studio import worker
from video_studio.config import get_settings
from video_studio.db import JobStatus
from video_studio.jobs import execute
from video_studio.render import RenderError
from video_studio.studio.render import scaled_size


def make_source(path, size, *, duration=1.25, sar="1"):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=8:d={duration}",
         "-f", "lavfi", "-i", f"sine=f=330:d={duration}", "-vf", f"setsar={sar}",
         "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip


def decoded_size(path):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-xerror", "-threads", "2", "-i", str(path),
         "-map", "0:v", "-map", "0:a", "-f", "null", "-"], check=True,
    )  # fmt: skip
    report = json.loads(
        subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    )
    video = next(s for s in report["streams"] if s["codec_type"] == "video")
    audio = next(s for s in report["streams"] if s["codec_type"] == "audio")
    assert video["codec_name"] == "h264" and audio["codec_name"] == "aac"
    assert video["sample_aspect_ratio"] == "1:1"
    assert float(report["format"]["duration"]) == pytest.approx(1.25, abs=0.02)
    return video["width"], video["height"]


@needs_ffmpeg
@pytest.mark.parametrize("portrait", [False, True])
def test_all_high_resolutions_preserve_shape_and_previous_defaults(
    client, make_tenant, tmp_path, monkeypatch, portrait
):
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    _, auth = make_tenant()
    width, height = (180, 320) if portrait else (2560, 1440)
    source = tmp_path / "source.mp4"
    make_source(source, f"{width}x{height}")
    pid = project_from(client, auth, source.read_bytes())["id"]

    def rendered_size(jid, native=False):
        assert execute(UUID(jid), get_settings(), None, True) == JobStatus.SUCCEEDED
        if native:
            url = client.get(f"/v1/jobs/{jid}/files", headers=auth).json()["files"]["output.mp4"]
        else:
            url = client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()["result"]["download_url"]
        media = client.get(url, headers=auth)
        assert media.status_code == 200
        output = tmp_path / f"{jid}.mp4"
        output.write_bytes(media.content)
        return decoded_size(output)

    default_size = (180, 320) if portrait else (1920, 1080)
    native = client.post(f"/v1/studio/projects/{pid}/render", headers=auth, json={"normalize": False})
    assert native.status_code == 202
    assert rendered_size(native.json()["id"], native=True) == default_size
    for resolution, expected in [(None, default_size), ("1440p", (2560, 1440)), ("4K", (3840, 2160))]:
        options = {"resolution": resolution} if resolution else {}
        created = client.post("/v1/descript/jobs/publish", headers=auth, json={"project_id": pid, **options})
        assert created.status_code == 201, created.text
        assert rendered_size(created.json()["job_id"]) == (expected[::-1] if portrait and resolution else expected)


def test_high_resolution_bounds_preserve_nonstandard_aspects_without_stretching():
    assert scaled_size(900, 600, 2160) == (3240, 2160)
    assert scaled_size(600, 900, 1440) == (1440, 2160)
    assert scaled_size(1080, 1080, 2160) == (2160, 2160)
    assert scaled_size(4096, 2304) == (1920, 1080)
    with pytest.raises(RenderError, match="3840-pixel"):
        scaled_size(4096, 1024, 2160)
    with pytest.raises(RenderError, match="1920-pixel"):
        scaled_size(4096, 1024, 1080)


@needs_ffmpeg
def test_rotated_anamorphic_edit_uses_display_aspect_and_only_the_chosen_frames(
    client, make_tenant, tmp_path, monkeypatch
):
    from video_studio.db import StudioProject, session_scope
    from video_studio.edit_ops import Edl, Segment

    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    _, auth = make_tenant()
    original, rotated = tmp_path / "anamorphic.mp4", tmp_path / "phone.mp4"
    make_source(original, "720x240", duration=2, sar="4/9")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", str(original), "-c", "copy", str(rotated)],
        check=True,
    )
    pid = project_from(client, auth, rotated.read_bytes())["id"]
    with session_scope() as db:
        p = db.get_one(StudioProject, UUID(pid))
        p.edl = Edl(2000, (Segment(1250, 2000, 0), Segment(0, 500, 750)), ()).to_json()
    out = client.post("/v1/descript/jobs/publish", headers=auth, json={"project_id": pid, "resolution": "1440p"})
    assert out.status_code == 201, out.text
    jid = out.json()["job_id"]
    assert execute(UUID(jid), get_settings(), None, True) == JobStatus.SUCCEEDED
    url = client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()["result"]["download_url"]
    result = tmp_path / "edited.mp4"
    result.write_bytes(client.get(url, headers=auth).content)
    assert decoded_size(result) == (1440, 1920)


@needs_ffmpeg
def test_ultrawide_display_is_rejected_before_uhd_encoding(client, make_tenant, tmp_path, monkeypatch):
    from video_studio.db import Job, session_scope

    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    _, auth = make_tenant()
    source = tmp_path / "ultrawide.mp4"
    make_source(source, "320x240", duration=1, sar="3")
    pid = project_from(client, auth, source.read_bytes())["id"]
    resp = client.post("/v1/descript/jobs/publish", headers=auth, json={"project_id": pid, "resolution": "4K"})
    assert resp.status_code == 201
    jid = UUID(resp.json()["job_id"])
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert "3840-pixel long-side limit" in db.get_one(Job, jid).error
    assert client.get(f"/v1/descript/jobs/{jid}", headers=auth).json()["result"]["status"] == "error"
