"""Invalid PNG color keys must not wrap into real transparent pixels."""

import io
import struct
import zlib

import pytest
from PIL import Image

from video_studio.raster_asset import canonical_png, decode_image


def _chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def _png(depth, color_type, keys):
    header = struct.pack(">IIBBBBB", 2, 1, depth, color_type, 0, 0, 0)
    if color_type == 0:
        raw = bytes((0, 1 << (8 - 2 * depth))) if depth < 8 else b"\0\0\1"
    else:
        raw = b"\0\0\0\0\1\1\1"
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + b"".join(_chunk(b"tRNS", key) for key in keys)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize(
    ("depth", "color_type", "key"),
    [
        (1, 0, struct.pack(">H", 2)),
        (1, 0, struct.pack(">H", 256)),
        (8, 0, struct.pack(">H", 256)),
        (8, 0, struct.pack(">H", 257)),
        (8, 2, struct.pack(">HHH", 256, 0, 0)),
        (8, 2, struct.pack(">HHH", 1, 257, 1)),
        (8, 0, b"\0\1\0"),
        (8, 2, b"\0\1\0\1\0\1\0"),
    ],
)
def test_invalid_color_key_rejected(decode, depth, color_type, key):
    with pytest.raises(ValueError, match="invalid raster image"):
        decode(_png(depth, color_type, [key]))


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
def test_duplicate_color_key_rejected(decode):
    with pytest.raises(ValueError, match="invalid raster image"):
        decode(_png(8, 0, [b"\0\0", b"\0\1"]))


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize(("depth", "color_type"), [(1, 0), (2, 0), (4, 0), (8, 0), (8, 2)])
@pytest.mark.parametrize("transparent", [None, 0, 1])
def test_valid_color_key_preserves_pixels(decode, depth, color_type, transparent):
    keys = [] if transparent is None else [struct.pack(">H", transparent) * (3 if color_type == 2 else 1)]
    result = decode(_png(depth, color_type, keys))
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    tone = 255 // ((1 << depth) - 1)
    with result:
        assert [result.getpixel((x, 0)) for x in range(2)] == [
            (sample * tone,) * 3 + (0 if sample == transparent else 255,) for sample in (0, 1)
        ]
