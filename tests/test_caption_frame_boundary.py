"""Real encodes of the final source frame must retain a playable video stream."""

import json
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from video_studio import caption_pipeline as cp
from video_studio.edit_ops import Edl, Segment, snap_edl


@pytest.mark.parametrize("fps", [30, 60, 120])
def test_captioning_only_the_last_source_frame_keeps_video_and_audio(tmp_path: Path, fps):
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=90x160:rate={fps}:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    blank = tmp_path / "caption.png"
    Image.new("RGBA", (160, 284), (0, 0, 0, 0)).save(blank)
    captions = tmp_path / "captions.txt"
    captions.write_text("file 'caption.png'\nduration 0.1\nfile 'caption.png'\n")
    edl = snap_edl(Edl(1000, (Segment(round(1000 - 1000 / fps), 1000, 0),), ()), fps)
    output = tmp_path / "output.mp4"
    cp.render_upload(
        source, "mp4", edl, (90, 160, 0, 0), None, captions, tmp_path / "work", output, 30, 1000, size=(160, 284)
    )
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)],
        check=True,
        capture_output=True,
        text=True,
    )
    streams = json.loads(result.stdout)["streams"]
    assert [s["codec_type"] for s in streams].count("video") == 1
    assert [s["codec_type"] for s in streams].count("audio") == 1
    video = next(s for s in streams if s["codec_type"] == "video")
    assert int(video["nb_frames"]) >= 1
