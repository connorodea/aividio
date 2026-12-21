"""M4A staging must not trust a container duration for an ambiguous audio stream."""

import shutil
import subprocess

import pytest

from video_studio.graphics import audio_stage
from video_studio.graphics.audio_stage import AudioStageError, _validate_m4a_clock
from video_studio.ingest import ffprobe


@pytest.mark.render
@pytest.mark.parametrize("case", ["normal", "delayed", "multiple"])
def test_m4a_clock_real_media(tmp_path, case):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    path = tmp_path / f"{case}.m4a"
    args = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1"]
    if case == "delayed":
        args = ["-itsoffset", "1", *args]
    if case == "multiple":
        args += ["-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=2", "-map", "0:a", "-map", "1:a"]
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", *args, "-c:a", "aac", str(path)], capture_output=True, check=True, timeout=30
    )
    info = ffprobe(path, demuxer="mov")
    duration_ms = round(float(info["format"]["duration"]) * 1000)
    assert duration_ms >= 1000
    if case == "normal":
        _validate_m4a_clock(path, duration_ms)
    else:
        with pytest.raises(AudioStageError, match="one zero-based audio stream"):
            _validate_m4a_clock(path, duration_ms)


@pytest.mark.parametrize(
    "change",
    [
        {"duration_ts": 22050},
        {"duration_ts": "N/A"},
        {"start_pts": 4410},
        {"time_base": "0/1"},
        {"time_base": "1/0"},
        {"start_pts": None},
    ],
)
def test_m4a_clock_rejects_invalid_metadata(tmp_path, monkeypatch, change):
    stream = {"codec_type": "audio", "start_pts": 0, "duration_ts": 44100, "time_base": "1/44100", **change}
    monkeypatch.setattr(audio_stage, "ffprobe", lambda *args, **kwargs: {"streams": [stream]})
    with pytest.raises(AudioStageError, match="one zero-based audio stream"):
        _validate_m4a_clock(tmp_path / "unused.m4a", 1000)
