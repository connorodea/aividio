"""Synthetic regressions for frame rates across the transition filter graph."""

import json
import shutil
import subprocess

import pytest

from video_studio.render import _xfade_base_cmd
from video_studio.timeline import CutFx, Timeline


@pytest.mark.parametrize(("fps", "transitions"), [(30, (6, 6)), (30, (0, 6, 6)), (24, (5, 5)), (60, (0, 5, 6))])
def test_chained_transitions_preserve_frame_count(tmp_path, fps, transitions):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")

    heads = [0, *(n // 2 for n in transitions)]
    tails = [*(n - n // 2 for n in transitions), 0]
    segments = []
    for index, tail in enumerate(tails):
        path = tmp_path / f"segment-{index}.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={'red' if index % 2 == 0 else 'blue'}:s=240x240:r={fps}",
                "-frames:v",
                str(fps + tail),
                "-threads",
                "1",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        segments.append(path)

    cuts = [CutFx(at_ms=(index + 1) * 1000, name="fade") if n else None for index, n in enumerate(transitions)]
    lengths = [fps + head + tail for head, tail in zip(heads, tails, strict=True)]
    timeline = Timeline(width=240, height=240, fps=fps, duration_ms=1000 * len(segments), assets=[], items=[])
    output = tmp_path / "base.mp4"
    result = subprocess.run(
        _xfade_base_cmd(timeline, segments, heads, cuts, list(transitions), lengths, output),
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-4000:]
    details = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(output)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    stream = json.loads(details.stdout)["streams"][0]
    assert int(stream["nb_read_frames"]) == fps * len(segments)
    assert stream["avg_frame_rate"] == f"{fps}/1"
    for index in range(len(segments)):
        sample = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                str(index + 0.5),
                "-i",
                str(output),
                "-frames:v",
                "1",
                "-vf",
                "scale=1:1",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "-",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        ).stdout
        assert len(sample) == 3
        red, _, blue = sample
        assert red > blue + 30 if index % 2 == 0 else blue > red + 30
