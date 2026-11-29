"""Presentation overrun is not AAC encoder padding."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from fractions import Fraction

import pytest

from video_studio.graphics.audio_clock import AudioClockError, verify_audio_clock


def _tools():
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe unavailable")
    return ffmpeg, ffprobe


def _encode(ffmpeg, path, fps, frames, audio, *extra):
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=240x240:r={fps}",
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
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            *extra,
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )


def _record(ffprobe, path, fps, frames):
    info = json.loads(
        subprocess.check_output(
            [ffprobe, "-v", "error", "-show_streams", "-of", "json", str(path)],
            timeout=30,
        )
    )
    video, audio = info["streams"]
    assert int(video["nb_frames"]) == frames
    assert Fraction(video["avg_frame_rate"]) == fps
    print(
        f"{path.name}/{fps}/{frames}: {path.stat().st_size} "
        f"{hashlib.sha256(path.read_bytes()).hexdigest()} audio_duration_ts={audio['duration_ts']}"
    )
    return audio


@pytest.mark.render
@pytest.mark.parametrize("extra_ms", [0, 1, 2, 3, 10, 23, 24, 25])
def test_playable_audio_overrun(tmp_path, extra_ms):
    ffmpeg, ffprobe = _tools()
    path = tmp_path / f"overrun-{extra_ms}.mp4"
    # Independently bound the two source clocks: do not trim both with -t.
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=240x240:r=12:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={(2000 + extra_ms) / 1000:.3f}",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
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
    audio = _record(ffprobe, path, 12, 24)
    assert abs(int(audio["duration_ts"]) - round((2000 + extra_ms) * 44.1)) <= 1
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
            "0:v:0",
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
    if extra_ms > 1:
        with pytest.raises(AudioClockError, match="sample clock"):
            verify_audio_clock(path, 24, 12, timeout_s=30)
    else:
        verify_audio_clock(path, 24, 12, timeout_s=30)


@pytest.mark.render
@pytest.mark.parametrize("fps", range(12, 61))
@pytest.mark.parametrize("frames_kind", ["one", "second_plus_one"])
def test_canonical_mixer_rounding(tmp_path, fps, frames_kind):
    ffmpeg, ffprobe = _tools()
    frames = 1 if frames_kind == "one" else fps + 1
    seconds = f"{round(frames * 1000 / fps) / 1000:.3f}"
    path = tmp_path / f"mixer-{frames_kind}.mp4"
    # Exercise the real FFmpeg audio filter sequence used by render.py, not
    # the full worker: resampling, stereo, trim, delay, gain, pad, final trim.
    _encode(
        ffmpeg,
        path,
        fps,
        frames,
        "sine=frequency=440:sample_rate=48000",
        "-af",
        f"aresample=44100,aformat=channel_layouts=stereo,atrim=0:{seconds},"
        f"adelay=0|0,volume=0dB,apad,atrim=0:{seconds}",
        "-t",
        seconds,
    )
    _record(ffprobe, path, fps, frames)
    verify_audio_clock(path, frames, fps, timeout_s=30)
