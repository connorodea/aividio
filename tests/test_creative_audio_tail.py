"""Exercise AAC presentation duration independently of padded decoder coverage."""

from __future__ import annotations

import hashlib
import shutil
import subprocess

import pytest

from video_studio.graphics.audio_clock import AudioClockError, verify_audio_clock


@pytest.mark.render
@pytest.mark.parametrize(
    "fps,frames", sorted({(fps, n) for fps in (1, 7, 13, 17, 23, 24, 25, 29, 30, 47, 59, 60) for n in (1, 2, fps + 1)})
)
def test_rounded_scene_duration(tmp_path, fps, frames):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    path = tmp_path / "scene.mp4"
    seconds = f"{round(frames * 1000 / fps) / 1000:.3f}"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=64x64:r={fps}",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ac",
            "2",
            "-t",
            seconds,
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    print(f"{fps}/{frames}: {path.stat().st_size} {hashlib.sha256(path.read_bytes()).hexdigest()}")
    verify_audio_clock(path, frames, fps, timeout_s=30)


@pytest.mark.render
@pytest.mark.parametrize("gap_ms", [0, 1, 2, 3, 4, 10, 24])
def test_aac_padding_cannot_hide_short_presentation(tmp_path, gap_ms):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    path = tmp_path / "tail.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:r=12:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={(2000 - gap_ms) / 1000:.3f}",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    print(f"tail/{gap_ms}: {path.stat().st_size} {hashlib.sha256(path.read_bytes()).hexdigest()}")
    if gap_ms > 1:
        with pytest.raises(AudioClockError, match="sample clock"):
            verify_audio_clock(path, 24, 12, timeout_s=30)
    else:
        verify_audio_clock(path, 24, 12, timeout_s=30)
