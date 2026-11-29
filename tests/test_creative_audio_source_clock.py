"""Real source audio clocks: a gap and overlap can cancel in aggregate counts."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess

import pytest

from video_studio.graphics.motion_worker import _verify_audio_prefix
from video_studio.render import RenderError


def _tools():
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe unavailable")
    return ffmpeg, ffprobe


def _encode(ffmpeg, path, rate, *options):
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate={rate}:duration=3",
            "-ac",
            "2",
            *options,
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    print(f"{path.name}: {path.stat().st_size} {hashlib.sha256(path.read_bytes()).hexdigest()}")


@pytest.mark.render
@pytest.mark.parametrize("rate", [8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 96000])
@pytest.mark.parametrize("suffix", ["wav", "mp3", "m4a"])
@pytest.mark.parametrize("duration_ms", [17, 2000])
def test_contiguous_resampled_prefix(tmp_path, rate, suffix, duration_ms):
    ffmpeg, _ = _tools()
    path = tmp_path / f"normal-{rate}.{suffix}"
    _encode(ffmpeg, path, rate)
    _verify_audio_prefix(path, duration_ms, timeout_s=30)


@pytest.mark.render
@pytest.mark.parametrize("offset", [-512, -64, 64, 512])
def test_compensating_source_clock_discontinuities(tmp_path, offset):
    ffmpeg, ffprobe = _tools()
    path = tmp_path / f"offset-{offset}.m4a"
    # Move a contiguous group of frames, then return to the original clock.
    # The stream duration and total decoded samples remain unchanged.
    _encode(ffmpeg, path, 44100, "-af", f"asetpts=PTS+if(between(N\\,20480\\,40959)\\,{offset}\\,0)", "-c:a", "aac")
    data = json.loads(
        subprocess.check_output(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_frames",
                "-show_streams",
                "-show_entries",
                "frame=best_effort_timestamp,nb_samples:stream=start_pts,duration_ts,time_base",
                "-of",
                "json",
                str(path),
            ],
            timeout=30,
        )
    )
    stream = data["streams"][0]
    assert stream["time_base"] == "1/44100"
    assert stream["start_pts"] == 0 and stream["duration_ts"] == 132300
    cursor = 0
    deltas = set()
    for frame in data["frames"]:
        deltas.add(int(frame["best_effort_timestamp"]) - cursor)
        cursor += frame["nb_samples"]
    assert offset in deltas
    # A cue ending before the discontinuity remains valid.
    _verify_audio_prefix(path, 400, timeout_s=30)
    with pytest.raises(RenderError, match="requested interval"):
        _verify_audio_prefix(path, 2000, timeout_s=30)
