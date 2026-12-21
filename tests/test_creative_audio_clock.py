"""Real encoded media controls for the generated creative audio sample clock."""

from __future__ import annotations

import hashlib
import shutil
import subprocess

import pytest

from video_studio.graphics.audio_clock import AudioClockError, verify_audio_clock


@pytest.mark.render
@pytest.mark.parametrize(
    ("fps", "frames", "source", "channels", "defect"),
    [
        (12, 24, "tone", 2, None),
        (29, 37, "tone", 2, None),
        (60, 1, "tone", 2, None),
        (60, 59, "tone", 2, None),
        (30, 30, "silence", 2, None),
        (24, 48, "silence", 2, None),
        (12, 24, "tone", 1, "mono"),
        (12, 24, "tone", 2, "drop_one"),
        (12, 24, "tone", 2, "drop_five"),
        (12, 24, "tone", 2, "drop_tail"),
    ],
)
def test_real_audio_clock(tmp_path, fps, frames, source, channels, defect):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    clean = tmp_path / "clean.mp4"
    audio = "sine=frequency=440:sample_rate=44100" if source == "tone" else "anullsrc=r=44100:cl=stereo"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=320x240:r={fps}",
            "-f",
            "lavfi",
            "-i",
            audio,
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
            str(channels),
            "-t",
            f"{round(frames * 1000 / fps) / 1000:.3f}",
            "-movflags",
            "+faststart",
            str(clean),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    candidate = clean
    if defect in {"drop_one", "drop_five", "drop_tail"}:
        candidate = tmp_path / "gap.mp4"
        end = 20 if defect == "drop_one" else 24
        expression = "gte(n,87)" if defect == "drop_tail" else f"between(n,20,{end})"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(clean),
                "-map",
                "0",
                "-c",
                "copy",
                "-bsf:a",
                f"noise=drop='{expression}'",
                str(candidate),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
    # Strict decode succeeds even with these structurally valid defects.
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(candidate),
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
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    print(f"{fps}/{frames}/{source}/{defect}: {candidate.stat().st_size} {digest}")
    if defect:
        with pytest.raises(AudioClockError, match="sample clock"):
            verify_audio_clock(candidate, frames, fps, timeout_s=30)
    else:
        verify_audio_clock(candidate, frames, fps, timeout_s=30)


@pytest.mark.parametrize(("frames", "fps", "timeout"), [(0, 12, 30), (7200, 12, 30), (24, True, 30), (24, 12, 0)])
def test_invalid_bounds_fail_before_probe(monkeypatch, tmp_path, frames, fps, timeout):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid bounds must not invoke ffprobe")

    monkeypatch.setattr(subprocess, "run", forbidden)
    with pytest.raises(AudioClockError, match="invalid"):
        verify_audio_clock(tmp_path / "unused.mp4", frames, fps, timeout_s=timeout)
