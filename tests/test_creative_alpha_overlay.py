"""Actual offline media for the private canonical alpha-overlay seam."""

import hashlib
import json
import math
import struct
import subprocess
import uuid

import pytest
from PIL import Image, ImageDraw

from tests.test_creative_timeline_footage import _asset, _timeline
from tests.test_creative_video_stage import _upload
from video_studio.db import session_scope
from video_studio.graphics.creative_overlay import CreativeOverlayError, prepare_creative_overlay
from video_studio.graphics.video_clock import verify_video_cadence
from video_studio.graphics.video_stage import stage_timeline_footage
from video_studio.render import RenderError, render
from video_studio.timeline import AudioClip


def _ff(*args, payload=None):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, args)],
        input=payload,
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout


def _encode_alpha(path, payload, *, fps, size, alpha=True, audio=False):
    args = [
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba" if alpha else "rgb24",
        "-s",
        f"{size[0]}x{size[1]}",
        "-r",
        fps,
        "-i",
        "pipe:0",
    ]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=1000:duration=2", "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac"]
    _ff(
        *args,
        "-c:v",
        "prores_ks",
        "-profile:v",
        "4444" if alpha else "3",
        "-pix_fmt",
        "yuva444p10le" if alpha else "yuv422p10le",
        "-threads",
        1,
        path,
        payload=payload,
    )


def _alpha(path, frames=60, fps=30, size=(320, 240), alpha=True, audio=False):
    # Independent synthetic fixture, not a substitute for Chromium capture.
    payload = bytearray()
    for i in range(frames):
        frame = Image.new("RGBA", size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(frame)
        if 10 <= i < 50:
            x = 16 + 2 * (i - 10)
            draw.rectangle((x, 170, x + 100, 220), fill=(250, 220, 10, 255))
            draw.text((x + 8, 185), "AIVIDIO", fill=(15, 15, 15, 255))
            draw.rectangle((x, 150, x + 100, 165), fill=(250, 220, 10, 128))
        payload.extend(frame.convert("RGBA" if alpha else "RGB").tobytes())
    _encode_alpha(path, payload, fps=fps, size=size, alpha=alpha, audio=audio)


def _prepare(path, root):
    return prepare_creative_overlay(path, root, width=320, height=240, frames=60, fps=30, timeout_s=30)


@pytest.mark.render
@pytest.mark.parametrize(
    "case", ["valid", "short", "long", "fps", "size", "opaque", "audio", "symlink", "outside", "invalid"]
)
def test_alpha_admission(tmp_path, case):
    root = tmp_path / "root"
    root.mkdir()
    path = root / "track.mov"
    if case == "invalid":
        path.write_bytes(b"not a movie")
    elif case == "symlink":
        target = root / "actual.mov"
        _alpha(target)
        path.symlink_to(target)
    elif case == "outside":
        path = tmp_path / "outside.mov"
        _alpha(path)
    else:
        _alpha(
            path,
            frames={"short": 59, "long": 61}.get(case, 60),
            fps=24 if case == "fps" else 30,
            size=(640, 240) if case == "size" else (320, 240),
            alpha=case != "opaque",
            audio=case == "audio",
        )
    if case == "valid":
        args = _prepare(path, root)
        assert args[-1] == str(path.resolve()) and "file" in args and "mov" in args
    else:
        with pytest.raises(CreativeOverlayError):
            _prepare(path, root)


def _tone(path, hz):
    _ff("-f", "lavfi", "-i", f"sine=frequency={hz}:sample_rate=44100:duration=0.6", "-ac", 2, "-c:a", "pcm_s16le", path)


def _source(path, color, count, fps=30):
    _ff(
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=320x240:r={fps}",
        "-frames:v",
        count,
        "-c:v",
        "libx264",
        "-threads",
        1,
        "-pix_fmt",
        "yuv420p",
        path,
    )
    return path.read_bytes()


def _pixel(frames, i, x, y):
    offset = ((i * 240 + y) * 320 + x) * 3
    return tuple(frames[offset : offset + 3])


def _rms(samples, start, end, ch):
    values = samples[round(start * 44100) * 2 + ch : round(end * 44100) * 2 + ch : 2]
    return math.sqrt(sum(x * x for x in values) / len(values))


def _amplitude(samples, start, end, hz, ch):
    values = samples[round(start * 44100) * 2 + ch : round(end * 44100) * 2 + ch : 2]
    projection = sum(
        v * complex(math.cos(2 * math.pi * hz * i / 44100), math.sin(2 * math.pi * hz * i / 44100))
        for i, v in enumerate(values)
    )
    return 2 * abs(projection) / len(values)


@pytest.mark.db
@pytest.mark.render
def test_transition_alpha_two_cues(tmp_path, data_dir, make_tenant):
    root = tmp_path / "job"
    root.mkdir()
    tenant = uuid.UUID(make_tenant()[0])
    a = _source(tmp_path / "red.mp4", "red", 38)
    b = _source(tmp_path / "blue.mp4", "blue", 30)
    overlay = root / "alpha.mov"
    _alpha(overlay)
    for name, hz in [("first", 440), ("second", 880)]:
        _tone(root / f"{name}.wav", hz)
    with session_scope() as db:
        a_id, ar, _ = _upload(db, data_dir, tenant, a, duration_ms=1267, has_audio=False)
        b_id, br, _ = _upload(db, data_dir, tenant, b, duration_ms=1000, has_audio=False)
        tl = _timeline([_asset(a_id, ar.sha256), _asset(b_id, br.sha256)], [1000, 1000], 30, [(1000, 500)])
        for name, start, gain in [("first", 200, -3.0), ("second", 1200, -9.0)]:
            path = root / f"{name}.wav"
            tl.assets.append(_asset(name, hashlib.sha256(path.read_bytes()).hexdigest(), "audio", path.name))
            tl.items.append(AudioClip(asset_id=name, start_ms=start, duration_ms=600, gain_db=gain))
        pins = {a_id: ar.sha256, b_id: br.sha256}
        with stage_timeline_footage(db, tenant, data_dir, root, tl, pins) as (bound, strict):
            out = root / "result.mp4"
            render(bound, root, root / "work", out, timeout_s=60, strict_video_assets=strict, creative_overlay=overlay)
            verify_video_cadence(out, 60, 30, timeout_s=30)
            info = json.loads(
                subprocess.check_output(
                    ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)], timeout=30
                )
            )
            v, a = info["streams"]
            assert (v["codec_name"], v["pix_fmt"], v["width"], v["height"]) == ("h264", "yuv420p", 320, 240)
            assert (a["codec_name"], a["channels"], a["sample_rate"]) == ("aac", 2, "44100")
            video = _ff("-i", out, "-map", "0:v:0", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
            assert len(video) == 60 * 320 * 240 * 3
            # Alpha zero keeps source colors; the lower third moves; semi-transparent strip blends.
            assert _pixel(video, 5, 10, 10)[0] > 200 and _pixel(video, 55, 10, 10)[2] > 200
            assert _pixel(video, 15, 35, 210)[0] > 200 and _pixel(video, 15, 35, 210)[1] > 160
            assert _pixel(video, 45, 35, 210)[2] > 200 and _pixel(video, 45, 105, 210)[1] > 160
            mixed = _pixel(video, 15, 35, 156)
            assert mixed[0] > 180 and 65 < mixed[1] < 160
            middle = _pixel(video, 30, 10, 10)
            assert middle[0] > 30 and middle[2] > 30
            raw = _ff("-i", out, "-map", "0:a:0", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1")
            samples = struct.unpack(f"<{len(raw) // 2}h", raw)
            for ch in range(2):
                assert _rms(samples, 0.02, 0.15, ch) < 40
                assert _rms(samples, 0.85, 1.15, ch) < 40
                assert _rms(samples, 1.85, 1.95, ch) < 40
                first = _amplitude(samples, 0.3, 0.7, 440, ch)
                second = _amplitude(samples, 1.3, 1.7, 880, ch)
                assert first > 500 and second > 250 and 1.7 < first / second < 2.3
                assert _amplitude(samples, 0.3, 0.7, 880, ch) < first * 0.05
                assert _amplitude(samples, 1.3, 1.7, 440, ch) < second * 0.05
            print(f"{out.name} {out.stat().st_size} bytes SHA256={hashlib.sha256(out.read_bytes()).hexdigest()}")


@pytest.mark.render
@pytest.mark.parametrize("fps", [12, 23, 29, 60])
def test_alpha_frame_selection(tmp_path, fps):
    count = 12
    source = tmp_path / "base.mp4"
    _source(source, "blue", count, fps)
    track = tmp_path / "alpha.mov"
    # Every even frame has an opaque yellow rectangle; every odd frame is transparent.
    frames = []
    for i in range(count):
        img = Image.new("RGBA", (320, 240), (0, 0, 0, 0))
        if i % 2 == 0:
            ImageDraw.Draw(img).rectangle((20, 20, 100, 100), fill=(255, 255, 0, 255))
        frames.append(img.tobytes())
    _encode_alpha(track, b"".join(frames), fps=fps, size=(320, 240))
    asset = _asset("base", hashlib.sha256(source.read_bytes()).hexdigest(), path=source.name)
    tl = _timeline([asset], [round(count * 1000 / fps)], fps)
    out = tmp_path / "final.mp4"
    render(
        tl,
        tmp_path,
        tmp_path / "work",
        out,
        timeout_s=60,
        strict_video_assets=frozenset({"base"}),
        creative_overlay=track,
    )
    verify_video_cadence(out, count, fps, timeout_s=30)
    decoded = _ff("-i", out, "-map", "0:v:0", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
    assert len(decoded) == count * 320 * 240 * 3
    for i in range(count):
        r, g, b = _pixel(decoded, i, 60, 60)
        if i % 2 == 0:
            assert r > 180 and g > 180 and b < 80, (fps, i, r, g, b)
        else:
            assert r < 80 and g < 80 and b > 180, (fps, i, r, g, b)


@pytest.mark.render
def test_overlay_failure_preserves_previous_output(tmp_path):
    track = tmp_path / "bad.mov"
    track.write_bytes(b"not a movie")
    out = tmp_path / "result.mp4"
    out.write_bytes(b"previous output")
    tl = _timeline([_asset("base", path="not-rendered.mp4")], [1000])
    with pytest.raises(RenderError, match="creative overlay does not match the timeline"):
        render(tl, tmp_path, tmp_path / "work", out, timeout_s=30, creative_overlay=track)
    assert out.read_bytes() == b"previous output"
    assert not (tmp_path / "work" / "seg_000.mp4").exists()


@pytest.mark.render
def test_no_overlay_preserves_legacy_render(tmp_path):
    path = tmp_path / "base.mp4"
    _source(path, "blue", 15)
    tl = _timeline([_asset("base", hashlib.sha256(path.read_bytes()).hexdigest(), path=path.name)], [1000])
    out = tmp_path / "legacy.mp4"
    render(tl, tmp_path, tmp_path / "work", out, timeout_s=30)
    verify_video_cadence(out, 30, 30, timeout_s=30)
    decoded = _ff("-i", out, "-map", "0:v:0", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
    assert all(_pixel(decoded, i, 60, 60)[2] > 180 for i in range(30))
