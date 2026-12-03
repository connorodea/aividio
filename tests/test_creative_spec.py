"""Contract and optional real-render checks for the creative SceneSpec adapter."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import shutil
import subprocess

import pytest
from PIL import Image, PngImagePlugin
from pydantic import ValidationError

from video_studio.graphics.creative_spec import CreativeSpec, compile_scene
from video_studio.graphics.render import browser_status, render_scene


def _payload() -> dict:
    return {
        "width": 64,
        "height": 64,
        "fps": 12,
        "frame_count": 12,
        "layers": [
            {
                "kind": "rectangle",
                "id": "box",
                "width": 12,
                "height": 12,
                "color": "#FF0000",
                "end_frame": 12,
                "keyframes": [{"frame": 0, "y": 10}, {"frame": 11, "x": 48, "y": 10}],
            }
        ],
    }


def _text_payload() -> dict:
    data = _payload()
    data["layers"].append(
        {
            "kind": "text",
            "id": "headline",
            "width": 64,
            "height": 32,
            "end_frame": 12,
            "variable": "headline",
        }
    )
    return data


def test_scene_contract_and_frame_selection():
    spec = CreativeSpec.model_validate(_payload())
    full = compile_scene(spec)
    still = compile_scene(spec, still_frame=6)
    assert (full.width, full.height, full.fps, full.frame_count) == (64, 64, 12, 12)
    assert still.frame_count == 1
    assert compile_scene(spec).html == full.html
    for frame in (-1, 12, True, 1.5):
        with pytest.raises(ValueError):
            compile_scene(spec, still_frame=frame)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"frame_ranges": ()}, "at least one frame"),
        ({"frame_ranges": ((False, 2),)}, "outside the composition"),
        ({"frame_ranges": ((5, 6), (0, 3))}, "ascending order"),
        ({"frame_ranges": ((2, 3),), "still_frame": 3}, "mutually exclusive"),
        ({"frame_ranges": ((2, 3),), "transparent_motion": True}, "full composition"),
    ],
)
def test_compile_rejects_invalid_frame_selection(options, message):
    with pytest.raises(ValueError, match=message):
        compile_scene(CreativeSpec.model_validate(_payload()), **options)


def test_variables_are_text_not_markup():
    spec = CreativeSpec.model_validate(_text_payload())
    value = '</ScRiPt><script>alert("inert")</script>'
    scene = compile_scene(spec, {"headline": value})
    assert scene.html is not None
    assert value not in scene.html
    match = re.search(r'<script id="creative-data" type="application/json">(.*?)</script>', scene.html, re.S)
    assert match is not None
    data = json.loads(match.group(1))
    assert data["layers"][1]["text"] == value
    assert data["layers"][1].get("variable") is None
    for variables in ({}, {"headline": "ok", "extra": "no"}, {"headline": 42}, {"headline": "a" * 2049}):
        with pytest.raises(ValueError):
            compile_scene(spec, variables)


@pytest.mark.parametrize(
    "change",
    [
        {"width": 63},
        {"height": True},
        {"fps": "12"},
        {"frame_count": 0},
        {"frame_count": 1441},
        {"width": 3840, "height": 2160, "frame_count": 1440},
        {"html": "<script></script>"},
    ],
)
def test_rejects_invalid_canvas_and_unknown_fields(change):
    payload = _payload()
    payload.update(change)
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"end_frame": 13},
        {"start_frame": 12},
        {"keyframes": [{"frame": 1}]},
        {"keyframes": [{"frame": 0}, {"frame": 0}]},
        {"keyframes": [{"frame": 0}, {"frame": 12}]},
        {"keyframes": [{"frame": 0, "opacity": float("nan")}]},
        {"keyframes": [{"frame": 0, "x": True}]},
        {"keyframes": [{"frame": 0, "scale": 0}]},
        {"color": "url(https://example.invalid)"},
        {"src": "/etc/passwd"},
    ],
)
def test_rejects_invalid_layers(change):
    payload = _payload()
    payload["layers"][0].update(change)
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(payload)


def test_duplicate_layer_ids_rejected():
    payload = _payload()
    payload["layers"] *= 2
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(payload)


def test_literal_and_variable_mutually_exclusive():
    payload = _text_payload()
    payload["layers"][1]["text"] = "ambiguous"
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(payload)


@pytest.mark.render
def test_real_motion_frames(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg unavailable")
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    spec = CreativeSpec.model_validate(_payload())
    out = tmp_path / "motion.mp4"
    result = render_scene(compile_scene(spec), out, timeout_s=60)
    assert result.frames == 12
    decoded = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(out),
            "-vf",
            r"select=eq(n\,0)+eq(n\,6)+eq(n\,11)",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout
    frame_bytes = 64 * 64 * 3
    assert len(decoded) == frame_bytes * 3
    for index, x in enumerate((5, 31, 53)):
        offset = index * frame_bytes + (15 * 64 + x) * 3
        r, g, b = decoded[offset : offset + 3]
        assert r > 180 and g < 70 and b < 70


def _image_bytes(color=(0, 255, 0, 255), *, size=(12, 12), metadata=False):
    out = io.BytesIO()
    image = Image.new("RGBA", size, color)
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text("private", "source-only-metadata")
    image.save(out, format="PNG", pnginfo=info)
    return out.getvalue()


def _image_payload(source):
    data = _payload()
    data["layers"].append(
        {
            "kind": "image",
            "id": "logo",
            "asset_id": "logo-asset",
            "asset_sha256": hashlib.sha256(source).hexdigest(),
            "width": 12,
            "height": 12,
            "end_frame": 12,
            "keyframes": [{"frame": 0, "y": 10}, {"frame": 11, "x": 48, "y": 10}],
        }
    )
    return data


def _bound_data(scene):
    match = re.search(r'<script id="creative-data" type="application/json">(.*?)</script>', scene.html, re.S)
    assert match is not None
    return json.loads(match.group(1))


def test_image_binding_deduplicates_and_strips_metadata():
    source = _image_bytes(metadata=True)
    payload = _image_payload(source)
    payload["layers"].append({**payload["layers"][-1], "id": "duplicate-logo"})
    spec = CreativeSpec.model_validate(payload)
    scene = compile_scene(spec, resolved_images={"logo-asset": source})
    data = _bound_data(scene)
    assert list(data["images"]) == ["logo-asset"]
    prefix = "data:image/png;base64,"
    assert data["images"]["logo-asset"].startswith(prefix)
    png = base64.b64decode(data["images"]["logo-asset"][len(prefix) :], validate=True)
    with Image.open(io.BytesIO(png)) as image:
        assert image.size == (12, 12)
        assert image.getpixel((0, 0)) == (0, 255, 0, 255)
        assert "private" not in image.info
    assert compile_scene(spec, resolved_images={"logo-asset": source}).html == scene.html


def test_image_binding_requires_exact_refs_and_digest():
    source = _image_bytes()
    spec = CreativeSpec.model_validate(_image_payload(source))
    for supplied in (
        {},
        {"logo-asset": source, "extra": source},
        {"logo-asset": b"wrong digest"},
        {"logo-asset": "https://example.invalid/logo.png"},
        {"logo-asset": bytearray(source)},
    ):
        with pytest.raises(ValueError):
            compile_scene(spec, resolved_images=supplied)


@pytest.mark.parametrize("source", [b"<svg/>", b"not an image", b""])
def test_image_binding_refuses_non_raster_even_with_correct_digest(source):
    spec = CreativeSpec.model_validate(_image_payload(source))
    with pytest.raises(ValueError):
        compile_scene(spec, resolved_images={"logo-asset": source})


def test_image_binding_refuses_oversized_dimensions_and_animation():
    wide = _image_bytes(size=(2049, 1))
    animated = io.BytesIO()
    first = Image.new("RGBA", (8, 8), (255, 0, 0, 255))
    first.save(
        animated,
        format="PNG",
        save_all=True,
        append_images=[Image.new("RGBA", (8, 8), (0, 255, 0, 255))],
        duration=100,
    )
    for source in (wide, animated.getvalue(), b"x" * (512 * 1024 + 1)):
        spec = CreativeSpec.model_validate(_image_payload(source))
        with pytest.raises(ValueError):
            compile_scene(spec, resolved_images={"logo-asset": source})


def test_image_references_reject_paths_and_conflicting_hashes():
    payload = _image_payload(_image_bytes())
    payload["layers"][-1]["asset_id"] = "../private/logo"
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(payload)
    payload = _image_payload(_image_bytes())
    payload["layers"].append({**payload["layers"][-1], "id": "other-logo", "asset_sha256": "0" * 64})
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(payload)


@pytest.mark.render
def test_real_image_layer_matches_selected_motion_frame(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg unavailable")
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    source = _image_bytes()
    spec = CreativeSpec.model_validate(_image_payload(source))
    resolved = {"logo-asset": source}
    motion = tmp_path / "logo-motion.mp4"
    still = tmp_path / "logo-frame.mp4"
    assert render_scene(compile_scene(spec, resolved_images=resolved), motion, timeout_s=60).frames == 12
    assert render_scene(compile_scene(spec, resolved_images=resolved, still_frame=6), still, timeout_s=60).frames == 1

    def pixels(path, frame):
        return subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(path),
                "-vf",
                f"select=eq(n\\,{frame})",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        ).stdout

    for frame in (pixels(motion, 6), pixels(still, 0)):
        assert len(frame) == 64 * 64 * 3
        offset = (15 * 64 + 31) * 3
        r, g, b = frame[offset : offset + 3]
        assert g > 180 and r < 70 and b < 70
