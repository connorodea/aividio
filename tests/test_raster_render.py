"""Exercise the canonical raster boundary in an actual offline landscape encode."""

import hashlib
import json
import shutil
import struct
import subprocess
import zlib

import pytest

from video_studio.raster_asset import canonical_png


def _chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def _grayscale_source():
    # Adjacent 16-bit samples quantize to the same gray, but only one is transparent.
    row = b"\0" + b"".join(struct.pack(">H", sample) * 80 for sample in (32768, 32769, 16384, 65535))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 320, 180, 16, 0, 0, 0, 0))
        + _chunk(b"tRNS", struct.pack(">H", 32768))
        + _chunk(b"IDAT", zlib.compress(row * 180))
        + _chunk(b"IEND", b"")
    )


def _run(*args):
    return subprocess.run(args, capture_output=True, check=True, timeout=60).stdout


@pytest.mark.render
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_canonical_grayscale_alpha_survives_landscape_encode(tmp_path):
    asset = tmp_path / "canonical.png"
    asset.write_bytes(canonical_png(_grayscale_source()))
    output = tmp_path / "fixture.mp4"
    _run(
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=640x360:r=30:d=2",
        "-loop",
        "1",
        "-framerate",
        "30",
        "-i",
        str(asset),
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=2",
        "-filter_complex_threads",
        "1",
        "-filter_complex",
        "[0:v][1:v]overlay=160:90[v]",
        "-map",
        "[v]",
        "-map",
        "2:a:0",
        "-t",
        "2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-threads",
        "1",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(output),
    )
    measured = json.loads(_run("ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(output)))
    video, audio = measured["streams"]
    assert (video["codec_name"], video["width"], video["height"], video["pix_fmt"]) == ("h264", 640, 360, "yuv420p")
    assert video["avg_frame_rate"] == "30/1"
    assert int(video["nb_read_frames"]) == 60
    assert audio["codec_name"] == "aac"
    assert audio["sample_rate"] == "48000"
    assert float(video["duration"]) == pytest.approx(2, abs=0.04)
    assert float(audio["duration"]) == pytest.approx(2, abs=0.04)
    _run("ffmpeg", "-v", "error", "-xerror", "-i", str(output), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
    frames = _run(
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(output),
        "-vf",
        r"select=eq(n\,0)+eq(n\,59)",
        "-fps_mode",
        "passthrough",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    )
    assert len(frames) == 2 * 640 * 360 * 3
    for frame in range(2):
        samples = []
        for x in (200, 280, 360, 440):
            offset = ((frame * 360 + 180) * 640 + x) * 3
            samples.append(tuple(frames[offset : offset + 3]))
        print(f"frame={frame * 59}, rgb={samples}")
        expected = [(0, 0, 255), (128, 128, 128), (64, 64, 64), (255, 255, 255)]
        for actual, target in zip(samples, expected, strict=True):
            assert all(abs(a - b) <= 8 for a, b in zip(actual, target, strict=True)), (actual, target)
    print(f"{output.name} sha256={hashlib.sha256(output.read_bytes()).hexdigest()}")
