"""Creative motion contract and end-to-end local A/V fixture (no paid providers)."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import struct
import subprocess
import uuid
import wave

import pytest

from tests._creative_motion_evidence import assert_creative_motion_samples
from video_studio.db import Upload, UploadStatus, session_scope
from video_studio.graphics import motion_worker
from video_studio.graphics.creative_spec import CreativeSpec, compile_scene
from video_studio.graphics.motion_audio import AudioCue
from video_studio.graphics.motion_worker import _check_motion_stream, render_creative_motion
from video_studio.graphics.render import browser_status
from video_studio.ingest import source_path
from video_studio.render import RenderError, probe


def _spec():
    return CreativeSpec.model_validate(
        {
            "width": 320,
            "height": 240,
            "fps": 12,
            "frame_count": 24,
            "background": "#101820",
            "layers": [
                {
                    "kind": "rectangle",
                    "id": "marker",
                    "width": 24,
                    "height": 24,
                    "color": "#FF0000",
                    "end_frame": 24,
                    "keyframes": [{"frame": 0, "x": 10, "y": 20}, {"frame": 23, "x": 280, "y": 20}],
                },
                {
                    "kind": "text",
                    "id": "title",
                    "width": 300,
                    "height": 100,
                    "end_frame": 24,
                    "variable": "title",
                    "font_size": 24,
                    "keyframes": [{"frame": 0, "x": 10, "y": 80}],
                },
            ],
        }
    )


def _metadata():
    return {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "width": 320,
                "height": 240,
                "avg_frame_rate": "12/1",
                "nb_frames": "24",
                "time_base": "1/12288",
                "start_pts": 0,
                "duration_ts": 24576,
            }
        ]
    }


@pytest.mark.parametrize(
    "change",
    [
        {"duration_ts": "N/A"},
        {"duration_ts": 0},
        {"time_base": "0/1"},
        {"start_pts": 20},
        {"nb_frames": "23"},
        {"nb_frames": "N/A"},
        {"avg_frame_rate": "11/1"},
        {"avg_frame_rate": "0/0"},
        {"width": 640},
        {"codec_name": "vp9"},
        {"pix_fmt": "yuv444p"},
    ],
)
def test_motion_metadata_refuses_mismatch(change):
    scene = compile_scene(_spec(), {"title": "Frame clock"})
    info = _metadata()
    info["streams"][0].update(change)
    with pytest.raises(RenderError, match="stream contract"):
        _check_motion_stream(info, scene, with_audio=False)


def test_motion_metadata_audio_contract():
    scene = compile_scene(_spec(), {"title": "Frame clock"})
    info = _metadata()
    _check_motion_stream(info, scene, with_audio=False)
    with pytest.raises(RenderError, match="stream contract"):
        _check_motion_stream(info, scene, with_audio=True)
    info["streams"].append(
        {
            "codec_type": "audio",
            "codec_name": "aac",
            "sample_rate": "44100",
            "time_base": "1/44100",
            "start_pts": 0,
            "duration_ts": 88200,
        }
    )
    _check_motion_stream(info, scene, with_audio=True)
    with pytest.raises(RenderError, match="stream contract"):
        _check_motion_stream(info, scene, with_audio=False)


@pytest.mark.parametrize(
    "change",
    [
        {"duration_ts": 22050},
        {"start_pts": 20992},
        {"sample_rate": "48000"},
        {"duration_ts": "N/A"},
        {"time_base": "0/1"},
    ],
)
def test_motion_audio_clock_refuses_mismatch(change):
    scene = compile_scene(_spec(), {"title": "Frame clock"})
    info = _metadata()
    audio = {
        "codec_type": "audio",
        "codec_name": "aac",
        "sample_rate": "44100",
        "time_base": "1/44100",
        "start_pts": 0,
        "duration_ts": 88200,
    }
    audio.update(change)
    info["streams"].append(audio)
    with pytest.raises(RenderError, match="stream contract"):
        _check_motion_stream(info, scene, with_audio=True)


@pytest.mark.render
@pytest.mark.parametrize(
    ("name", "audio_args", "valid"),
    [
        ("silent", [], True),
        ("full", ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2", "-c:a", "aac"], True),
        ("short", ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.5", "-c:a", "aac"], False),
        (
            "delayed",
            [
                "-itsoffset",
                "0.5",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100:duration=1.5",
                "-c:a",
                "aac",
            ],
            False,
        ),
    ],
)
def test_motion_stream_clock_real_mp4(tmp_path, name, audio_args, valid):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    out = tmp_path / f"{name}.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:r=12:d=2",
            *audio_args,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            str(out),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    info = probe(out)
    # Container duration alone cannot distinguish the two malformed audio streams.
    assert float(info["format"]["duration"]) == pytest.approx(2, abs=0.01)
    scene = compile_scene(_spec(), {"title": "Frame clock"})
    if valid:
        _check_motion_stream(info, scene, with_audio=bool(audio_args))
    else:
        with pytest.raises(RenderError, match="stream contract"):
            _check_motion_stream(info, scene, with_audio=True)


def _upload_tone(db, data_dir, tenant, frequency):
    upload_id = uuid.uuid4()
    path = source_path(data_dir, tenant, upload_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 44100
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(
            b"".join(struct.pack("<h", round(8000 * math.sin(2 * math.pi * frequency * n / rate))) for n in range(rate))
        )
    payload = path.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    db.add(
        Upload(
            id=upload_id,
            tenant_id=tenant,
            filename="tone.wav",
            size_bytes=len(payload),
            received_bytes=len(payload),
            status=UploadStatus.READY,
            container="wav",
            duration_ms=1000,
            has_audio=True,
            sha256=digest,
        )
    )
    db.flush()
    return str(upload_id), digest


@pytest.mark.db
@pytest.mark.render
def test_real_creative_motion_two_pinned_cues(make_tenant, data_dir, tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    tenant = uuid.UUID(make_tenant()[0])
    out = tmp_path / "motion.mp4"
    with session_scope() as db:
        first, d1 = _upload_tone(db, data_dir, tenant, 440)
        second, d2 = _upload_tone(db, data_dir, tenant, 880)
        cues = [
            AudioCue(asset_id=first, asset_sha256=d1, start_frame=3, end_frame=9),
            AudioCue(asset_id=second, asset_sha256=d2, start_frame=15, end_frame=21, gain_db=-6),
        ]
        assert (
            render_creative_motion(
                db,
                tenant,
                data_dir,
                out,
                _spec(),
                cues,
                variables={"title": "Frame clock"},
                timeout_s=60,
            )
            == out
        )
    info = probe(out)
    _check_motion_stream(info, compile_scene(_spec(), {"title": "Frame clock"}), with_audio=True)
    assert abs(float(info["format"]["duration"]) - 2) <= 1 / 12
    assert_creative_motion_samples(ffmpeg, out)
    assert list(tmp_path.iterdir()) == [out]


@pytest.mark.render
@pytest.mark.parametrize("corrupt_stream", [None, "v:0", "a:0", "audio_gap"])
def test_worker_rejects_corrupt_samples_before_atomic_publication(tmp_path, monkeypatch, corrupt_stream):
    """Real samples and metadata; substitute only the two expensive encoding stages."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe unavailable")
    valid = tmp_path / "valid.mp4"
    silent = tmp_path / "silent.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x240:r=12:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            str(valid),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-i", str(valid), "-map", "0:v:0", "-c:v", "copy", "-an", str(silent)],
        capture_output=True,
        check=True,
        timeout=30,
    )
    fixture = valid
    if corrupt_stream == "audio_gap":
        fixture = tmp_path / "gap.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(valid),
                "-map",
                "0",
                "-c",
                "copy",
                "-bsf:a",
                "noise=drop='between(n,20,20)'",
                str(fixture),
            ],
            capture_output=True,
            check=True,
            timeout=30,
        )
    elif corrupt_stream:
        # Damage only the last encoded packet, leaving the MP4 sample table and clocks intact.
        packets = json.loads(
            subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    corrupt_stream,
                    "-show_packets",
                    "-of",
                    "json",
                    str(valid),
                ],
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
        )["packets"]
        pos, size = int(packets[-1]["pos"]), int(packets[-1]["size"])
        payload = bytearray(valid.read_bytes())
        assert 0 < pos < pos + size <= len(payload)
        payload[pos : pos + size] = b"\xff" * size
        fixture = tmp_path / "corrupt.mp4"
        fixture.write_bytes(payload)
    scene = compile_scene(_spec(), {"title": "Frame clock"})
    _check_motion_stream(probe(fixture), scene, with_audio=True)

    def fake_graphics(_scene, destination, **_kwargs):
        shutil.copyfile(silent, destination)

    def fake_render(_timeline, _root, _work, destination, **_kwargs):
        shutil.copyfile(fixture, destination)

    monkeypatch.setattr(motion_worker, "render_scene", fake_graphics)
    monkeypatch.setattr(motion_worker, "render", fake_render)
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    out = output_dir / "motion.mp4"
    previous = b"previous artifact must survive a failed retry"
    out.write_bytes(previous)

    def run():
        # No audio upload references: staging does not access the DB in this case.
        return render_creative_motion(
            None,
            uuid.uuid4(),
            tmp_path,
            out,
            _spec(),
            variables={"title": "Frame clock"},
            timeout_s=30,
        )

    if corrupt_stream:
        message = "decoded audio sample clock" if corrupt_stream == "audio_gap" else "strict A/V decode"
        with pytest.raises(RenderError, match=message):
            run()
        assert out.read_bytes() == previous
    else:
        assert run() == out
        assert out.read_bytes() == valid.read_bytes()
    assert list(output_dir.iterdir()) == [out]
