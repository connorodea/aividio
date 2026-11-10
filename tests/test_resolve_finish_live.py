"""Live round trip: exported FCPXML -> DaVinci Resolve Studio -> MP4. Opt-in, needs Resolve Studio on this host.

Run with: VS_RESOLVE_LIVE=1 pytest -m resolve tests/test_resolve_finish_live.py
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio.edit_ops import Edl, Segment
from video_studio.resolve_finish import finish_with_resolve
from video_studio.studio.timeline_export import ExportSource, to_fcpxml

pytestmark = [
    pytest.mark.resolve,
    pytest.mark.skipif(os.environ.get("VS_RESOLVE_LIVE") != "1", reason="set VS_RESOLVE_LIVE=1 to drive Resolve"),
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"),
]


def _probe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def test_resolve_finishes_exported_timeline_to_vertical_mp4(tmp_path):
    job = tmp_path / "job-live01"
    job.mkdir()
    clip = job / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=1080x1920:rate=30:duration=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(clip),
        ],
        check=True,
    )

    edl = Edl(5000, (Segment(0, 5000, 0),), ())
    source = ExportSource(
        name="clip.mp4", path=str(clip), duration_ms=5000, width=1080, height=1920, fps=30.0, has_audio=True
    )
    timeline = job / "timeline.fcpxml"
    timeline.write_text(to_fcpxml(edl, source, (), name="UPS-680 live"), encoding="utf-8")

    out = tmp_path / "final.mp4"
    result = finish_with_resolve(job, timeline, out, timeout_s=600)

    assert result.output == out
    assert out.is_file()
    # The throwaway project must be gone; no other project may be touched.
    assert result.project_name not in result.remaining_project_names
    assert result.remaining_project_names == ()

    probe = _probe(out)
    duration = float(probe["format"]["duration"])
    assert 4.5 <= duration <= 5.5, probe
    video = [s for s in probe["streams"] if s["codec_type"] == "video"]
    audio = [s for s in probe["streams"] if s["codec_type"] == "audio"]
    assert video and video[0]["codec_name"] == "h264"
    assert (video[0]["width"], video[0]["height"]) == (1080, 1920)
    assert audio, "rendered MP4 has no audio stream"
