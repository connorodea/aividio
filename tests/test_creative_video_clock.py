"""Real MP4 negative controls for constant presentation cadence."""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction

import pytest

from video_studio.graphics.video_clock import FrameClockError, verify_video_cadence


@pytest.mark.render
@pytest.mark.parametrize("bframes", [0, 2])
def test_real_cfr_and_nonuniform_cadence(tmp_path, bframes):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe unavailable")
    original = tmp_path / "cfr.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x240:r=12:d=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-bf",
            str(bframes),
            "-video_track_timescale",
            "12288",
            str(original),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    verify_video_cadence(original, 24, 12, timeout_s=30)
    if bframes:
        return  # Valid reordered PTS must be accepted too.
    shifted = tmp_path / "vfr.mp4"
    # Preserve aggregate duration and frame count while delaying the sixth frame.
    # The input encoder uses a 1/12288 MP4 time base, so 256 ticks is 1/48 s.
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(original),
            "-c:v",
            "copy",
            "-bsf:v",
            r"setts=pts=PTS+if(eq(N\,5)\,256\,0):dts=DTS+if(eq(N\,5)\,256\,0):duration=DURATION+if(eq(N\,4)\,256\,if(eq(N\,5)\,-256\,0))",
            str(shifted),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    for path in (original, shifted):
        stream = json.loads(
            subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(path)],
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
        )["streams"][0]
        assert Fraction(stream["avg_frame_rate"]) == 12
        assert int(stream["nb_frames"]) == 24
        assert int(stream["start_pts"]) == 0
        assert int(stream["duration_ts"]) * Fraction(stream["time_base"]) == 2
    with pytest.raises(FrameClockError, match="cadence does not match"):
        verify_video_cadence(shifted, 24, 12, timeout_s=30)


@pytest.mark.parametrize(("frames", "fps"), [(0, 12), (7201, 60), (24, 0), (24, 61), (True, 12)])
def test_invalid_clock_rejected_before_probe(tmp_path, frames, fps):
    with pytest.raises(FrameClockError, match="invalid creative video frame clock"):
        verify_video_cadence(tmp_path / "missing.mp4", frames, fps, timeout_s=30)
