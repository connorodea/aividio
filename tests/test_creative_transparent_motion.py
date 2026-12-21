"""Transparent motion must use the existing SceneSpec renderer and its alpha MOV path."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from video_studio.graphics.creative_spec import CreativeSpec, compile_scene
from video_studio.graphics.render import browser_status, render_scene


def _spec(fps=30, count=12):
    source = io.BytesIO()
    Image.new("RGBA", (8, 8), (0, 255, 0, 128)).save(source, format="PNG")
    logo = source.getvalue()
    payload = {
        "width": 64,
        "height": 64,
        "fps": fps,
        "frame_count": count,
        "background": "#00000000",
        "layers": [
            {
                "kind": "rectangle",
                "id": "box",
                "width": 16,
                "height": 16,
                "color": "#FF0000",
                "end_frame": count,
                "keyframes": [{"frame": 0, "x": 4, "y": 12, "opacity": 0.5}],
            },
            {
                "kind": "image",
                "id": "logo",
                "width": 8,
                "height": 8,
                "asset_id": "logo",
                "asset_sha256": hashlib.sha256(logo).hexdigest(),
                "end_frame": count,
                "keyframes": [{"frame": 0, "x": 4, "y": 40}],
            },
            {
                "kind": "text",
                "id": "title",
                "width": 20,
                "height": 16,
                "font_size": 12,
                "variable": "title",
                "end_frame": count,
                "keyframes": [{"frame": 0, "x": 40, "y": 0}],
            },
        ],
    }
    if count > 1:
        payload["layers"][0]["keyframes"].append({"frame": count - 1, "x": 44, "y": 12, "opacity": 1})
    return CreativeSpec.model_validate(payload), {"logo": logo}


def _compile(fps=30, count=12, **kwargs):
    spec, images = _spec(fps, count)
    return compile_scene(spec, {"title": "AI"}, resolved_images=images, **kwargs)


@pytest.mark.parametrize("fps", [1, 12, 23, 29, 30, 60])
@pytest.mark.parametrize("count", [1, 12])
def test_transparent_motion_contract(fps, count):
    alpha = _compile(fps, count, transparent_motion=True)
    opaque = _compile(fps, count)
    assert alpha.transparent and not opaque.transparent
    assert alpha.frame_count == opaque.frame_count == count
    assert alpha.html == opaque.html  # no change to binding or trusted DOM program
    assert alpha.fps == fps


@pytest.mark.parametrize(
    "kwargs",
    [
        {"transparent_motion": 1},
        {"transparent_motion": "true"},
        {"transparent_motion": None},
        {"transparent_motion": True, "still_frame": 0},
        {"transparent_motion": True, "transparent": True},
        {"transparent": True},
        {"transparent": 1},
    ],
)
def test_incompatible_capture_modes_rejected(kwargs):
    with pytest.raises(ValueError):
        _compile(**kwargs)


def test_legacy_still_and_default_preserved():
    assert _compile(still_frame=3, transparent=True).transparent
    assert _compile(still_frame=3, transparent=True).frame_count == 1
    assert not _compile(still_frame=3).transparent
    assert _compile(transparent_motion=False) == _compile()


def test_motion_does_not_relax_asset_or_variable_checks():
    spec, images = _spec()
    for variables, assets in [({}, images), ({"title": "AI"}, {}), ({"title": "AI"}, {"logo": b"bad"})]:
        with pytest.raises(ValueError):
            compile_scene(spec, variables, resolved_images=assets, transparent_motion=True)


@pytest.mark.render
@pytest.mark.parametrize(("fps", "count"), [(12, 1), (12, 12), (23, 12), (29, 12), (60, 12)])
def test_real_alpha_motion(tmp_path: Path, fps, count):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    scene = _compile(fps, count, transparent_motion=True)
    path = tmp_path / "motion.mov"
    assert render_scene(scene, path, timeout_s=60).frames == count
    info = json.loads(
        subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)], timeout=30)
    )
    (stream,) = info["streams"]
    assert stream["codec_name"] == "prores" and stream["profile"] == "4444"
    assert stream["pix_fmt"] in {"yuva444p10le", "yuva444p12le"}
    assert int(stream["nb_frames"]) == count
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-xerror",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-pix_fmt",
            "rgba",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        timeout=30,
    )
    assert len(raw) == count * 64 * 64 * 4

    def pixel(frame, x, y):
        index = ((frame * 64 + y) * 64 + x) * 4
        return tuple(raw[index : index + 4])

    assert pixel(0, 30, 30)[3] <= 2
    assert any(pixel(0, x, y)[3] > 180 for y in range(16) for x in range(40, 60))
    r, g, b, a = pixel(0, 10, 20)
    assert r > 200 and g < 45 and b < 45 and 120 <= a <= 137
    r, g, b, a = pixel(0, 7, 43)
    assert g > 200 and r < 45 and b < 45 and 120 <= a <= 137
    if count > 1:
        assert pixel(count - 1, 10, 20)[3] <= 2
        r, g, b, a = pixel(count - 1, 50, 20)
        assert r > 200 and g < 45 and b < 45 and a >= 250
    print(f"{fps}fps {count} frames {path.stat().st_size} bytes SHA256={hashlib.sha256(path.read_bytes()).hexdigest()}")


def test_motion_capture_mode_is_not_public_spec_input():
    spec, _ = _spec()
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate({**spec.model_dump(), "transparent_motion": True})


def test_alpha_motion_rejects_mp4_before_output(tmp_path):
    out = tmp_path / "existing.mp4"
    out.write_bytes(b"prior artifact")
    with pytest.raises(ValueError, match="transparent video output must be .mov"):
        render_scene(_compile(transparent_motion=True), out, timeout_s=60)
    assert out.read_bytes() == b"prior artifact"
