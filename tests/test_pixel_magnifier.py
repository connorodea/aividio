"""Select a saved magnifier through the catalog and decode its signed render."""

import hashlib
import io
import subprocess
import uuid

import pytest
from PIL import Image
from pydantic import ValidationError

from tests.test_creative_element_api import ELEMENTS, upload
from tests.test_creative_render_api import RENDERS, submit
from video_studio.config import get_settings
from video_studio.graphics.creative_design import CreativeDesign
from video_studio.graphics.creative_spec import CreativeSpec, compile_scene
from video_studio.jobs import execute
from video_studio.render import probe


def picture(codec):
    image = Image.new("RGB", (10, 10))
    image.putdata([(x * 24, y * 24, (x + y) * 12) for y in range(10) for x in range(10)])
    if codec == "RGBA":
        image = image.convert("RGBA")
        image.putpixel((2, 2), (255, 0, 0, 0))
        image.putpixel((6, 3), (200, 80, 20, 128))
        codec = "PNG"
    out = io.BytesIO()
    image.save(out, codec, quality=96, subsampling=0)
    return out.getvalue()


def design(source, width, height):
    layer = {
        "id": "detail",
        "kind": "pixel_magnifier_v1",
        "width": width,
        "height": height,
        "end_frame": 36,
        "asset_id": "original",
        "asset_sha256": hashlib.sha256(source).hexdigest(),
        "origin": [1, 1],
        "focus": [5, 2],
    }
    return {
        "design_id": "pixel-magnifier",
        "revision": 1,
        "composition": {"width": width, "height": height, "frame_count": 36, "fps": 24, "layers": [layer]},
    }


def test_magnifier_rejects_wrong_pins_and_crop_bounds():
    source = picture("PNG")
    composition = design(source, 96, 64)["composition"]
    layer = composition["layers"][0]
    with pytest.raises(ValueError, match="digest"):
        compile_scene(CreativeSpec.model_validate(composition), resolved_images={"original": picture("JPEG")})
    layer["origin"] = [3, 0]
    with pytest.raises(ValueError, match="crop"):
        compile_scene(CreativeSpec.model_validate(composition), resolved_images={"original": source})
    layer["focus"] = [8, 0]
    with pytest.raises(ValidationError):
        CreativeSpec.model_validate(composition)


@pytest.mark.db
@pytest.mark.render
@pytest.mark.parametrize(
    ("width", "height", "codec", "suffix"),
    [(448, 252, "PNG", "png"), (252, 448, "JPEG", "jpg"), (448, 252, "RGBA", "png")],
)
def test_magnifier_http_render(client, make_tenant, chromium, monkeypatch, tmp_path, width, height, codec, suffix):
    tenant, owner = make_tenant()
    _, other = make_tenant()
    source = picture(codec)
    asset = upload(tenant, f"screen.{suffix}", source)
    recipe = design(source, width, height)
    ref = CreativeDesign.model_validate(recipe).reference.model_dump(mode="json")
    body = {
        "library_id": "pocket-labs",
        "reference": ref,
        "title": "Pixel magnifier",
        "license": "Original test image",
        "design": recipe,
        "asset_bindings": {"original": asset},
    }
    assert client.post(ELEMENTS, json=body, headers=other).status_code == 404
    assert client.post(ELEMENTS, json=body, headers=owner).status_code == 201
    catalog = client.get(ELEMENTS, headers=owner).json()
    assert any(entry["reference"] == ref for entry in catalog)
    request = {"library_id": "pocket-labs", "reference": ref, "format": "mp4"}
    assert submit(client, request, other).status_code == 404
    estimate_response = client.post(RENDERS + "/estimate", json=request, headers=owner)
    assert estimate_response.status_code == 200, estimate_response.text
    estimated = estimate_response.json()
    assert (estimated["fps"], estimated["frame_count"], estimated["duration_ms"]) == (24, 36, 1500)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _: None)
    submitted = submit(client, request, owner)
    assert submitted.status_code == 202, submitted.text
    jid = submitted.json()["id"]
    assert execute(uuid.UUID(jid), get_settings(), None, True).value == "succeeded"
    links = client.get(f"/v1/jobs/{jid}/files", headers=owner).json()["files"]
    assert client.get(f"/v1/jobs/{jid}/files", headers=other).status_code == 404
    fetched = client.get(links["output.mp4"])
    assert fetched.status_code == 200
    output = tmp_path / f"magnifier-{width}x{height}.mp4"
    output.write_bytes(fetched.content)
    streams = probe(output)["streams"]
    (video,) = [s for s in streams if s["codec_type"] == "video"]
    assert (video["codec_name"], video["width"], video["height"], video["nb_frames"]) == ("h264", width, height, "36")
    assert video["avg_frame_rate"] == "24/1"
    (audio,) = [stream for stream in streams if stream["codec_type"] == "audio"]
    assert audio["codec_name"] == "aac"
    assert not any(stream["codec_type"] == "subtitle" for stream in streams)
    pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(output), "-map", "0:a", "-f", "s16le", "pipe:1"])
    assert pcm and not any(pcm)
    rgb = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-threads", "1", "-i", str(output), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    )
    assert len(rgb) == 36 * width * height * 3
    with Image.open(io.BytesIO(source)) as original:

        def compare(frame, x, y, source_x, source_y):
            offset = 3 * (frame * width * height + y * width + x)
            expected = original.getpixel((source_x, source_y))
            if len(expected) == 4:
                alpha = expected[3] / 255
                expected = tuple(
                    round(c * alpha + bg * (1 - alpha)) for c, bg in zip(expected[:3], (20, 24, 30), strict=True)
                )
            assert max(abs(a - b) for a, b in zip(rgb[offset : offset + 3], expected, strict=True)) <= 9

        side = min(width, height)
        for row in range(8):
            for col in range(8):
                x = int((width - side) / 2 + (col + 0.5) * side / 8)
                y = int((height - side) / 2 + (row + 0.5) * side / 8)
                compare(0, x, y, col + 1, row + 1)
        compare(12, width // 2, height // 2, 5, 4)
        for frame in (24, 35):
            compare(frame, width // 2, height // 2, 6, 3)
