"""Real decoded samples, including MP3 encoder padding hidden by duration metadata."""

import json
import shutil
import subprocess
from fractions import Fraction

import pytest

from video_studio.graphics.motion_worker import _verify_audio_prefix
from video_studio.render import RenderError


@pytest.mark.render
@pytest.mark.parametrize("suffix,codec", [("wav", "pcm_s16le"), ("mp3", "libmp3lame"), ("m4a", "aac")])
@pytest.mark.parametrize("rate", [44100, 48000])
def test_audio_prefix_real_media(tmp_path, suffix, codec, rate):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg unavailable")
    path = tmp_path / f"tone.{suffix}"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate={rate}:duration=1",
            "-c:a",
            codec,
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    for duration_ms in (17, 500, 999, 1000):
        _verify_audio_prefix(path, duration_ms, timeout_s=30)
    with pytest.raises(RenderError, match="shorter"):
        _verify_audio_prefix(path, 1040, timeout_s=30)


@pytest.mark.render
def test_audio_prefix_rejects_unreadable_media(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    path = tmp_path / "bad.mp3"
    path.write_bytes(b"not audio")
    with pytest.raises(RenderError, match="could not be decoded"):
        _verify_audio_prefix(path, 500, timeout_s=30)


@pytest.mark.parametrize("duration_ms", [0, -1, True, 120_001])
def test_audio_prefix_refuses_unbounded_duration(tmp_path, duration_ms):
    with pytest.raises(RenderError, match="invalid creative audio prefix duration"):
        _verify_audio_prefix(tmp_path / "unused", duration_ms, timeout_s=30)


@pytest.mark.db
@pytest.mark.render
def test_worker_rejects_mp3_padding_before_capture(make_tenant, data_dir, tmp_path, monkeypatch):
    import hashlib
    import uuid

    from video_studio.db import Upload, UploadStatus, session_scope
    from video_studio.graphics import motion_worker
    from video_studio.graphics.creative_spec import CreativeSpec
    from video_studio.graphics.motion_audio import AudioCue
    from video_studio.ingest import source_path

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    tenant, upload = uuid.UUID(make_tenant()[0]), uuid.uuid4()
    source = source_path(data_dir, tenant, upload)
    source.parent.mkdir(parents=True)
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:a",
            "libmp3lame",
            "-f",
            "mp3",
            str(source),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    payload = source.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    # Model metadata persisted by older ingest runtimes, which counted encoder
    # delay/padding. Newer ffprobe versions report the gapless format duration,
    # so derive the legacy padded clock from this real file's encoded packets.
    packets = json.loads(
        subprocess.run(
            [
                shutil.which("ffprobe"),
                "-v",
                "error",
                "-f",
                "mp3",
                "-show_packets",
                "-show_entries",
                "packet=duration_time",
                "-of",
                "json",
                str(source),
            ],
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
    )["packets"]
    duration_ms = round(sum(Fraction(packet["duration_time"]) for packet in packets) * 1000)
    assert duration_ms >= 1033  # 31 frames at 30 fps: accepted by metadata, not decoded samples.
    spec = CreativeSpec.model_validate(
        {
            "width": 320,
            "height": 240,
            "fps": 30,
            "frame_count": 60,
            "background": "#101820",
            "layers": [
                {
                    "kind": "rectangle",
                    "id": "marker",
                    "width": 24,
                    "height": 24,
                    "color": "#FF0000",
                    "end_frame": 60,
                    "keyframes": [{"frame": 0, "x": 0, "y": 0}],
                }
            ],
        }
    )
    cue = AudioCue(asset_id=str(upload), asset_sha256=digest, end_frame=31)
    out = tmp_path / "motion.mp4"
    out.write_bytes(b"previous artifact")

    def unexpected_capture(*_args, **_kwargs):
        pytest.fail("capture started before audio prefix validation")

    monkeypatch.setattr(motion_worker, "render_scene", unexpected_capture)
    with session_scope() as db:
        db.add(
            Upload(
                id=upload,
                tenant_id=tenant,
                filename="tone.mp3",
                size_bytes=len(payload),
                received_bytes=len(payload),
                status=UploadStatus.READY,
                container="mp3",
                duration_ms=duration_ms,
                has_audio=True,
                sha256=digest,
            )
        )
        db.flush()
        with pytest.raises(RenderError, match="shorter"):
            motion_worker.render_creative_motion(db, tenant, data_dir, out, spec, (cue,), timeout_s=30)
    assert out.read_bytes() == b"previous artifact"
    assert list(tmp_path.iterdir()) == [out]
