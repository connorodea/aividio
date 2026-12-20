"""Tiny synthetic talking-head stand-ins made with ffmpeg's built-in sources (no media files in the repo)."""

import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio.edit_ops import Word

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

# A tone with a silent hole from 1.5 s to 2.6 s, standing in for speech with a long pause.
SPEECH_WORDS = [
    Word("Hello", 200, 600),
    Word("world.", 700, 1300),
    Word("This", 2700, 2950),
    Word("is", 3000, 3150),
    Word("fast!", 3200, 3800),
]


def make_video(path: Path, seconds: float = 4.0, size: str = "640x360", container: str = "mp4") -> Path:
    audio = f"aevalsrc='if(between(t,1.5,2.6),0,0.4*sin(2*PI*330*t))':s=48000:d={seconds}"
    codec = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    if container == "webm":
        codec = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-c:a", "libopus"]
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={seconds}",
         "-f", "lavfi", "-i", audio, *codec, "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    return path


def make_short_audio_video(path: Path, video_s: float, audio_s: float, size: str = "640x360") -> Path:
    """An honest MP4 whose audio track ends before its video (the container states the video's length)."""
    audio = f"aevalsrc='if(between(t,1.5,2.6),0,0.4*sin(2*PI*330*t))':s=48000:d={audio_s}"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={video_s}",
         "-f", "lavfi", "-i", audio, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )  # fmt: skip
    return path


def make_silent_video(path: Path, seconds: float = 2.0) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=30:duration={seconds}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )  # fmt: skip
    return path


def fake_transcriber(words=SPEECH_WORDS, language="en"):
    calls = []

    def transcribe(wav, lang, keep_fillers):
        calls.append((Path(wav), lang, keep_fillers))
        return list(words), language

    transcribe.calls = calls
    return transcribe


def make_mislabelled_mkv(path: Path, real_s: float, claimed_s: float, patch_tags: bool = False) -> Path:
    """An MKV whose Segment Duration field claims `claimed_s` while the streams really last `real_s`.

    ffmpeg writes Duration (EBML id 0x4489) as an 8-byte float in TimecodeScale units (1 ms); the byte patch
    below is what an attacker would do to slip a long video past a duration cap that trusts the header.
    With `patch_tags` the per-stream DURATION tags (HH:MM:SS.fffffffff) are rewritten to agree with it too.
    """
    import re
    import struct

    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=64x64:rate=5:duration={real_s}",
         "-f", "lavfi", "-i", f"sine=f=330:sample_rate=16000:d={real_s}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "libopus", "-b:a", "16k",
         "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    data = bytearray(path.read_bytes())
    at = data.find(b"\x44\x89\x88")
    assert at > 0, "no 8-byte Segment Duration element found"
    data[at + 3 : at + 11] = struct.pack(">d", claimed_s * 1000)
    if patch_tags:
        m, sec = divmod(claimed_s, 60)
        fake = f"{int(m // 60):02d}:{int(m % 60):02d}:{sec:012.9f}".encode()
        data = bytearray(re.sub(rb"\d\d:\d\d:\d\d\.\d{9}", fake, bytes(data)))
    path.write_bytes(bytes(data))
    return path
