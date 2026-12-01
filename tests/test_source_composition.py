import math
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from pydantic import ValidationError

from video_studio.render import RenderError
from video_studio.studio.source_composition import CompositionClip, CompositionPlan, render_composition
from video_studio.studio.sources import Source, probe

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg and ffprobe are required"
)


def _ffmpeg(*args):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=20
    ).stdout


def _source(directory: Path, name: str, color: str, video_format: str, codec: str, tone: int | None, seconds: str):
    path = directory / name
    args = ["-f", "lavfi", "-i", f"color=c={color}:{video_format}"]
    if tone is not None:
        rate = 32000 if color == "red" else 44100
        args += ["-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate={rate}", "-c:a", "aac"]
    _ffmpeg(*args, "-t", seconds, "-c:v", codec, "-pix_fmt", "yuv420p", str(path))
    return probe(path, "matroska" if path.suffix == ".mkv" else "mov")


def _picture(path, second):
    data = _ffmpeg(
        "-ss",
        str(second),
        "-i",
        str(path),
        "-frames:v",
        "1",
        "-vf",
        "crop=2:2:(iw-2)/2:(ih-2)/2",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    )
    return tuple(data[:3])


def _sound(path, second):
    raw = _ffmpeg(
        "-ss", str(second), "-i", str(path), "-t", "0.25", "-vn", "-ac", "1", "-ar", "12000", "-f", "s16le", "-"
    )
    samples = np.frombuffer(raw, dtype="<i2").astype(float)
    assert len(samples) == 3000
    spectrum = abs(np.fft.rfft(samples * np.hanning(len(samples))))
    return int(np.argmax(spectrum)) * 4, math.sqrt(float(np.mean(samples**2)))


def _plan(ids, *, muted=False):
    clips = tuple(
        CompositionClip(asset_id=asset_id, mute=muted and i == len(ids) - 1) for i, asset_id in enumerate(ids)
    )
    return CompositionPlan(width=160, height=120, clips=clips)


def test_path_free_editable_graph_and_limits():
    a, b = uuid4(), uuid4()
    plan = _plan([b, a, b])
    persisted = plan.model_dump(mode="json")
    assert [clip["asset_id"] for clip in persisted["clips"]] == [str(b), str(a), str(b)]
    assert all(clip.keys() == {"asset_id", "mute"} for clip in persisted["clips"])
    assert CompositionPlan.model_validate_json(plan.model_dump_json()) == plan
    persisted["clips"].reverse()
    persisted["clips"].pop()
    assert [clip.asset_id for clip in CompositionPlan.model_validate(persisted).clips] == [b, a]
    with pytest.raises(ValidationError):
        CompositionPlan(width=101, clips=plan.clips)
    with pytest.raises(ValidationError):
        CompositionClip(asset_id=a, path="/private/file.mov")


def test_preflight_keeps_inputs_and_prior_output(tmp_path):
    asset_id = uuid4()
    plan = _plan([asset_id])
    path = tmp_path / "source.mp4"
    path.write_bytes(b"source")
    source = Source(path, "mov", True, True, 1000, 64, 64, 30)
    output = tmp_path / "current.mp4"
    output.write_bytes(b"last good render")
    with pytest.raises(RenderError, match="overlaps"):
        render_composition(plan, {asset_id: source}, path)
    with pytest.raises(RenderError, match="validated local video"):
        render_composition(plan, {}, output)
    with pytest.raises(RenderError, match="four minutes"):
        render_composition(plan, {asset_id: replace(source, duration_ms=241_000)}, output)
    with pytest.raises(RenderError, match="timeout"):
        render_composition(plan, {asset_id: source}, output, timeout_s=0)
    assert path.read_bytes() == b"source" and output.read_bytes() == b"last good render"


@needs_ffmpeg
def test_ordered_av_and_script_wide_mute(tmp_path):
    a, b = uuid4(), uuid4()
    sources = {
        a: _source(tmp_path, "red.mp4", "red", "size=192x96:rate=25", "libx264", 440, "1.2"),
        b: _source(tmp_path, "blue.mkv", "blue", "size=96x160:rate=24", "mpeg4", 880, "1.05"),
    }
    output = tmp_path / "edit.mp4"
    plan = _plan([b, a, b])
    result = render_composition(plan, sources, output, timeout_s=30)
    duration = (2 * sources[b].duration_ms + sources[a].duration_ms) / 1000
    assert abs(result["duration_ms"] - duration * 1000) <= 17
    assert (result["width"], result["height"], result["size_bytes"]) == (160, 120, output.stat().st_size)
    for second, channel, tone in [(0.3, 2, 880), (1.4, 0, 440), (2.7, 2, 880)]:
        rgb = _picture(output, second)
        assert rgb[channel] > 210 and max(c for i, c in enumerate(rgb) if i != channel) < 35
        frequency, rms = _sound(output, second)
        assert abs(frequency - tone) <= 4 and rms > 400
    muted = tmp_path / "muted.mp4"
    render_composition(_plan([b, a, b], muted=True), sources, muted, timeout_s=30)
    assert all(_sound(muted, second)[1] < 1 for second in (0.3, 1.4, 2.7))
    assert _picture(muted, 1.4)[0] > 210


@needs_ffmpeg
def test_silent_source_and_failed_retry_preserve_published_output(tmp_path):
    a, b = uuid4(), uuid4()
    sources = {
        a: _source(tmp_path, "silent.mp4", "red", "size=128x80:rate=30", "libx264", None, "1"),
        b: _source(tmp_path, "tone.mp4", "blue", "size=80x128:rate=30", "libx264", 660, "1"),
    }
    output = tmp_path / "current.mp4"
    plan = _plan([a, b])
    render_composition(plan, sources, output, timeout_s=30)
    assert _sound(output, 0.3)[1] < 1
    assert _sound(output, 1.3)[0] == 660
    old = output.read_bytes()

    def cancel_before_replace(fraction):
        if fraction == 1:
            raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError, match="cancelled"):
        render_composition(plan, sources, output, timeout_s=30, progress=cancel_before_replace)
    assert output.read_bytes() == old
    sources[b].path.write_bytes(b"damaged video")
    with pytest.raises(RenderError):
        render_composition(plan, sources, output, timeout_s=30)
    assert output.read_bytes() == old
    assert not list(tmp_path.glob(".composition-*"))
