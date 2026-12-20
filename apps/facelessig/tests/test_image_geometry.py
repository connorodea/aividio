"""Offline geometric regression against the actual provider-image conversion path."""

from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from faceless import compose, generate


@pytest.mark.parametrize("aspect", ["4:5", "9:16", "1:1"])
def test_provider_image_keeps_square_geometry_when_converted_to_ig_aspect(aspect):
    # Provider returns a valid but imperfectly matched canvas. A white square
    # should remain square after an aspect-preserving crop and down/upscale.
    source_size = (1024, 1024) if aspect == "1:1" else (1024, 1536)
    source = Image.new("RGB", source_size, (10, 10, 10))
    w, h = source_size
    ImageDraw.Draw(source).rectangle(
        (w // 2 - 128, h // 2 - 128, w // 2 + 127, h // 2 + 127),
        fill=(250, 250, 250),
    )
    encoded = BytesIO()
    source.save(encoded, "PNG")
    image_bytes = base64.b64encode(encoded.getvalue()).decode("ascii")
    calls = []

    def fake_generate(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(data=[SimpleNamespace(b64_json=image_bytes)])

    fake_client = SimpleNamespace(images=SimpleNamespace(generate=fake_generate))
    result = generate._generate_background(
        client=fake_client,
        style_name="nature",
        prompt="Centered square geometric test pattern",
        aspect=aspect,
        quality="low",
    )

    assert result.size == compose.parse_aspect(aspect)
    assert len(calls) == 1
    assert calls[0]["size"] == ("1024x1024" if aspect == "1:1" else "1024x1536")
    assert calls[0]["n"] == 1

    # LANCZOS interpolates at edges, so threshold before measuring bounding box.
    bright = result.convert("L").point(lambda value: 255 if value > 200 else 0)
    bounds = bright.getbbox()
    assert bounds is not None
    left, top, right, bottom = bounds
    height = bottom - top
    width = right - left
    assert height > 0 and width > 0
    assert 0.97 <= width / height <= 1.03, f"Square distorted at {aspect}: {width}x{height}"
