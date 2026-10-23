import subprocess
from pathlib import Path

import pytest

from video_studio import captions, clips
from video_studio.longvideo import (
    cut_vertical,
    extract_audio_wav,
    probe_media,
    segments_from_words,
)

SRC_W, SRC_H, SRC_DUR = 1280, 720, 12


def _which(binary: str) -> str | None:
    return subprocess.run(["which", binary], capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def source_video(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("longvideo") / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={SRC_W}x{SRC_H}:rate=25:duration={SRC_DUR}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=12",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def test_probe_media(source_video):
    info = probe_media(source_video)
    assert info["width"] == SRC_W
    assert info["height"] == SRC_H
    assert info["has_audio"] is True
    assert abs(info["duration_ms"] - SRC_DUR * 1000) < 500


def test_probe_no_video(tmp_path):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"")
    with pytest.raises(ValueError):
        probe_media(audio)


def test_extract_audio(source_video, tmp_path):
    wav = extract_audio_wav(source_video, tmp_path / "audio.wav")
    assert wav.exists()
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate,channels,codec_name",
            "-of",
            "default=nw=1:nk=0",
            str(wav),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "pcm_s16le" in out
    assert "16000" in out
    assert "channels=1" in out


def test_cut_vertical(source_video, tmp_path):
    clip = clips.Clip(start_ms=4000, end_ms=7000, score=1.0, text="x", reasons=())
    out = cut_vertical(source_video, clip, tmp_path / "clip.mp4")
    assert out.exists()
    info = probe_media(out)
    assert abs(info["duration_ms"] - 3000) <= 150
    assert info["width"] == 1080
    assert info["height"] == 1920
    out_streams = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,pix_fmt",
            "-of",
            "csv=p=0",
            str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert "h264" in out_streams
    assert "yuv420p" in out_streams


def test_cut_vertical_sidecar_srt(source_video, tmp_path):
    cues = [
        captions.Cue("Hello world", 4200, 800),
        captions.Cue("Far away", 500_000, 500),
    ]
    clip = clips.Clip(start_ms=4000, end_ms=7000, score=1.0, text="x", reasons=())
    out = cut_vertical(source_video, clip, tmp_path / "clip2.mp4", srt_cues=cues)
    srt = out.with_suffix(".srt")
    assert srt.exists()
    text = srt.read_text()
    assert "00:00:00,200 -->" in text  # 4200 - 4000
    assert "Hello world" in text
    assert "Far away" not in text  # outside clip range


def test_segments_from_words():
    words = [
        ("One", 0, 300),
        ("two.", 400, 800),
        ("Three", 2000, 2300),
        ("four?", 2400, 2900),
        ("Five", 15_000, 15_300),
        ("six", 15_600, 16_000),
        ("seven", 17_500, 17_800),
    ]
    segs = segments_from_words(words, max_gap_ms=700, max_len_ms=8000)
    # "six" ends at 16.0 s and "seven" starts at 17.5 s: a 1.5 s gap > max_gap_ms, so it breaks there too.
    assert [s.text for s in segs] == ["One two.", "Three four?", "Five six", "seven"]
    assert segs[0].start_ms == 0 and segs[0].end_ms == 800
    # gap break: 2900 -> 15000 > 700
    assert segs[2].start_ms == 15_000


def test_segments_length_cap():
    words = [("w", i * 1000, i * 1000 + 900) for i in range(12)]
    segs = segments_from_words(words, max_gap_ms=10_000, max_len_ms=8000)
    assert len(segs) >= 2
    for s in segs:
        assert s.end_ms - s.start_ms <= 8000 + 1000
