"""Regression coverage for PNG grayscale samples expanded by Pillow."""

import io
import struct
import zlib

import pytest
from PIL import Image

from video_studio.raster_asset import canonical_png, decode_image


def _chunk(name, data):
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))


def _grayscale_png(depth, key):
    # Three samples: 0, 1, and the maximum at the declared depth.
    maximum = (1 << depth) - 1
    samples = [0, 1, maximum]
    packed = 0
    for sample in samples:
        packed = (packed << depth) | sample
    padding = (-len(samples) * depth) % 8
    raw = b"\0" + (packed << padding).to_bytes((len(samples) * depth + 7) // 8, "big")
    header = struct.pack(">IIBBBBB", len(samples), 1, depth, 0, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header)
    if key is not None:
        png += _chunk(b"tRNS", struct.pack(">H", key))
    return png + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize("depth", [1, 2, 4, 8])
@pytest.mark.parametrize("key_kind", ["none", "zero", "one", "maximum"])
def test_grayscale_transparency_uses_original_sample_space(decode, depth, key_kind):
    maximum = (1 << depth) - 1
    key = {"none": None, "zero": 0, "one": 1, "maximum": maximum}[key_kind]
    result = decode(_grayscale_png(depth, key))
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    with result:
        assert result.mode == "RGBA"
        assert [result.getpixel((x, 0)) for x in range(3)] == [
            (sample * 255 // maximum,) * 3 + (0 if sample == key else 255,) for sample in (0, 1, maximum)
        ]


@pytest.mark.parametrize("depth", [2, 4])
def test_invalid_lowbit_grayscale_key_rejected(depth):
    with pytest.raises(ValueError, match="invalid raster image"):
        decode_image(_grayscale_png(depth, 1 << depth))
