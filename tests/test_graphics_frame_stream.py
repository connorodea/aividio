"""Capture protocol must deliver exactly the promised frame stream."""

from __future__ import annotations

import io
import json
import shutil
import struct
import subprocess
import sys

import pytest
from PIL import Image

from video_studio.graphics import render as graphics


def _packet(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def test_exact_frames():
    output = io.BytesIO()
    graphics._pipe_frames(io.BytesIO(_packet(b"first") + _packet(b"second")), output, 2)
    assert output.getvalue() == b"firstsecond"


@pytest.mark.parametrize("tail", [b"x", _packet(b"unexpected")])
def test_extra_capture_bytes_rejected(tail):
    output = io.BytesIO()
    with pytest.raises(graphics.GraphicsRenderError, match="trailing bytes"):
        graphics._pipe_frames(io.BytesIO(_packet(b"first") + tail), output, 1)
    assert output.getvalue() == b"first"


@pytest.mark.parametrize("data", [b"", b"\x00\x00", struct.pack(">I", 3) + b"a"])
def test_truncated_capture_rejected(data):
    with pytest.raises(EOFError, match="closed its frame stream early"):
        graphics._pipe_frames(io.BytesIO(data), io.BytesIO(), 1)


@pytest.mark.parametrize("size", [0, graphics.MAX_FRAME_BYTES + 1])
def test_invalid_frame_size_rejected(size):
    with pytest.raises(graphics.GraphicsRenderError, match="invalid frame size"):
        graphics._pipe_frames(io.BytesIO(struct.pack(">I", size)), io.BytesIO(), 1)


def test_surplus_stream_larger_than_pipe_buffer_is_rejected():
    # The child cannot exit until its large surplus is consumed. Waiting for
    # its exit before checking EOF would hang. Only a single extra byte is read.
    script = (
        "import sys, struct; s=sys.stdout.buffer; "
        "s.write(struct.pack('>I', 1)+b'x'); s.flush(); "
        "s.write(b'z'*1048576); s.flush()"
    )
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE)
    try:
        assert proc.stdout is not None
        with pytest.raises(graphics.GraphicsRenderError, match="trailing bytes"):
            graphics._pipe_frames(proc.stdout, io.BytesIO(), 1)
    finally:
        proc.kill()
        proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()


@pytest.mark.render
def test_real_ffmpeg_receives_exact_frame_count(tmp_path):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg and ffprobe required")
    packets = []
    for i in range(24):
        buffer = io.BytesIO()
        Image.new("RGB", (320, 240), (i * 10, 30, 60)).save(buffer, format="PNG")
        packets.append(_packet(buffer.getvalue()))
    output = tmp_path / "exact.mp4"
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-framerate",
        "12",
        "-c:v",
        "png",
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(output),
    ]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert proc.stdin is not None
        graphics._pipe_frames(io.BytesIO(b"".join(packets)), proc.stdin, 24)
        proc.stdin.close()
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stderr):
            if pipe is not None:
                pipe.close()
    raw = subprocess.check_output([ffprobe, "-v", "error", "-show_streams", "-of", "json", str(output)], timeout=10)
    stream = json.loads(raw)["streams"][0]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("h264", 320, 240)
    assert stream["nb_frames"] == "24"
    assert stream["duration"] == "2.000000"
