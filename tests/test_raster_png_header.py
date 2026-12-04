"""The original PNG header must describe the pixels used for alpha conversion."""

import io
import struct
import zlib

import pytest
from PIL import Image

from video_studio.raster_asset import canonical_png, decode_image


def _chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def _header(depth, color_type):
    return struct.pack(">IIBBBBB", 2, 1, depth, color_type, 0, 0, 0)


def _png(depth, color_type, raw, before=(), after=()):
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", _header(depth, color_type))
        + b"".join(_chunk(kind, data) for kind, data in before)
        + _chunk(b"IDAT", zlib.compress(raw))
        + b"".join(_chunk(kind, data) for kind, data in after)
        + _chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize("depth,color_type", [(8, 0), (2, 0), (8, 2), (8, 4), (8, 6)])
def test_duplicate_header_rejected(decode, depth, color_type):
    # A second IHDR changes the effective depth/type Pillow decodes, but the
    # first IHDR still supplies the original byte offsets used for alpha.
    source = _png(depth, color_type, b"\0\x10", [(b"IHDR", _header(2, 0)), (b"tRNS", b"\0\1")])
    with pytest.raises(ValueError):
        decode(source)


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize("color_type,raw", [(4, b"\0\x10\xff\x20\x80"), (6, b"\0\xff\0\0\xff\0\xff\0\x80")])
@pytest.mark.parametrize("late", [False, True])
def test_explicit_alpha_disallows_color_key(decode, color_type, raw, late):
    key = [(b"tRNS", b"\0\1")]
    with pytest.raises(ValueError):
        decode(_png(8, color_type, raw, before=() if late else key, after=key if late else ()))


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize(
    "depth,color_type,raw,before,expected",
    [
        (2, 0, b"\0\x10", [(b"tRNS", b"\0\1")], [(0, 0, 0, 255), (85, 85, 85, 0)]),
        (8, 4, b"\0\x10\xff\x20\x80", [], [(16, 16, 16, 255), (32, 32, 32, 128)]),
        (8, 6, b"\0\xff\0\0\xff\0\xff\0\x80", [], [(255, 0, 0, 255), (0, 255, 0, 128)]),
    ],
)
def test_valid_single_header_preserves_alpha(decode, depth, color_type, raw, before, expected):
    result = decode(_png(depth, color_type, raw, before) + b"discarded trailing data")
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    with result:
        assert [result.getpixel((x, 0)) for x in range(2)] == expected
