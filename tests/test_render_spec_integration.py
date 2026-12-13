"""Real FFmpeg integration tests for declarative RenderSpec v1.

Renders a real 3-second 1080x1920 MP4 with image + trimmed video + audio +
captions + text card + xfade transition, verifies duration/resolution/audio via
ffprobe, checks byte-for-byte determinism (-bitexact, fixed seeds), and checks
single-frame PNG extraction.
"""

from __future__ import annotations

import io
import math
import struct
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image

from video_studio.render import _ffmpeg, probe
from video_studio.render_spec import RenderSpec
from video_studio.render_spec_job import extract_frame_png, render_spec_sync

pytestmark = pytest.mark.render


def _make_sample_video(path: Path, *, duration_s: float = 3.0) -> Path:
    """Create a deterministic 3s 1080x1920 input video: red for 0..0.5s, bright green for 0.5..3.0s."""
    subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            "color=c=#CC2222:s=1080x1920:r=30:d=0.5",
            "-f",
            "lavfi",
            "-i",
            f"color=c=#1E8844:s=1080x1920:r=30:d={duration_s - 0.5:.2f}",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            "threads=1:sliced-threads=0:non-deterministic=0",
            "-r",
            "30",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return path


def _audio_rms(mp4_path: Path) -> float:
    raw = subprocess.check_output(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-i",
            str(mp4_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "44100",
            "-f",
            "s16le",
            "pipe:1",
        ],
        timeout=30,
    )
    assert len(raw) >= 2
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


def test_real_3s_1080x1920_multitrack_mp4_determinism_and_frame_preview(tmp_path):
    src_video = _make_sample_video(tmp_path / "source_clip.mp4")
    video_upload_id = uuid.uuid4()

    spec_dict = {
        "schema_version": "1",
        "name": "3s Portrait Integration Test",
        "seed": 1337,
        "output": {
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "format": "mp4",
            "background": "#0A0A0A",
            "audio_sample_rate": 44100,
            "audio_channels": 2,
        },
        "tracks": [
            {
                "id": "main_visuals",
                "kind": "video",
                "clips": [
                    {
                        "id": "intro_still",
                        "kind": "image",
                        "solid_color": "#1A3A7A",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 1500,
                        "motion": "zoom_in",
                    },
                    {
                        "id": "trimmed_video",
                        "kind": "video",
                        "upload_id": str(video_upload_id),
                        "start_ms": 1500,
                        "in_ms": 500,
                        "out_ms": 2000,
                        "motion": "none",
                        "muted": True,
                    },
                ],
            },
            {
                "id": "music_tone",
                "kind": "audio",
                "clips": [
                    {
                        "id": "tone_bed",
                        "kind": "audio",
                        "tone_hz": 440.0,
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 3000,
                        "gain_db": -6.0,
                        "fade_in_ms": 100,
                        "fade_out_ms": 100,
                    }
                ],
            },
            {
                "id": "captions",
                "kind": "caption",
                "clips": [
                    {
                        "kind": "caption",
                        "text": "Scene one declarative timeline",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 1500,
                    },
                    {
                        "kind": "caption",
                        "text": "Scene two trimmed video",
                        "start_ms": 1500,
                        "in_ms": 0,
                        "out_ms": 1500,
                    },
                ],
            },
            {
                "id": "cards",
                "kind": "text",
                "clips": [
                    {
                        "kind": "text",
                        "role": "text",
                        "text": "3s 9:16 Render",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": 1200,
                    }
                ],
            },
        ],
        "transitions": [{"at_ms": 1500, "name": "fade", "duration_ms": 400}],
    }

    spec = RenderSpec.model_validate(spec_dict)
    local_files = {str(video_upload_id): src_video}

    out1 = tmp_path / "run1" / "output.mp4"
    summary1 = render_spec_sync(spec, out1, tmp_path / "work1", local_files=local_files, timeout_s=120)

    # ffprobe verification: duration ~3.0s, resolution 1080x1920, H.264 yuv420p, AAC stereo 44.1kHz.
    info = probe(out1)
    v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
    a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(v_streams) == 1
    assert len(a_streams) == 1

    v, a = v_streams[0], a_streams[0]
    assert (v["width"], v["height"]) == (1080, 1920)
    assert v["codec_name"] == "h264"
    assert v["pix_fmt"] == "yuv420p"
    assert a["codec_name"] == "aac"
    assert int(a["sample_rate"]) == 44100
    assert int(a["channels"]) == 2

    duration_s = float(info["format"]["duration"])
    assert abs(duration_s - 3.0) <= 0.15, f"expected ~3.0s, got {duration_s}s"
    assert _audio_rms(out1) > 0.01, "expected audible 440Hz tone in rendered MP4"

    # Byte-for-byte determinism check: rendering the same spec again yields the exact same SHA-256.
    out2 = tmp_path / "run2" / "output.mp4"
    summary2 = render_spec_sync(spec, out2, tmp_path / "work2", local_files=local_files, timeout_s=120)
    assert summary1["sha256"] == summary2["sha256"], "deterministic render hashes must match"
    assert out1.read_bytes() == out2.read_bytes()

    # Single-frame preview extraction at t=0.5s (blue intro still) and t=2.2s (green trimmed video after in_ms=500).
    png_early = extract_frame_png(out1, 0.5)
    png_late = extract_frame_png(out1, 2.2)
    with Image.open(io.BytesIO(png_early)) as im1, Image.open(io.BytesIO(png_late)) as im2:
        assert im1.size == (1080, 1920)
        assert im2.size == (1080, 1920)
        r1, g1, b1 = im1.convert("RGB").getpixel((20, 20))
        r2, g2, b2 = im2.convert("RGB").getpixel((20, 20))
        # Early frame is blue (#1A3A7A); late frame is trimmed past red 0..0.5s into green (#1E8844).
        assert b1 > r1 + 30
        assert g2 > r2 + 30
