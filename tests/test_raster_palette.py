"""Indexed PNG colors and alpha must be defined by the original palette."""

import io
import struct
import zlib

import pytest
from PIL import Image

from video_studio.raster_asset import canonical_png, decode_image


def _chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


_PALETTE = b"\xff\0\0\0\xff\0"


def _png(depth, chunks, samples=(0, 1), after=()):
    header = struct.pack(">IIBBBBB", 2, 1, depth, 3, 0, 0, 0)
    if depth < 8:
        raw = bytes((0, samples[0] << (8 - depth) | samples[1] << (8 - 2 * depth)))
    else:
        raw = bytes((0, *samples))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + b"".join(_chunk(kind, data) for kind, data in chunks)
        + _chunk(b"IDAT", zlib.compress(raw))
        + b"".join(_chunk(kind, data) for kind, data in after)
        + _chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize(
    ("depth", "chunks", "samples", "after"),
    [
        (8, [], (0, 1), []),
        (8, [(b"PLTE", b"")], (0, 1), []),
        (8, [(b"PLTE", _PALETTE + b"\0")], (0, 1), []),
        (1, [(b"PLTE", _PALETTE + b"\0\0\xff")], (0, 1), []),
        (8, [(b"PLTE", _PALETTE), (b"PLTE", _PALETTE)], (0, 1), []),
        (8, [(b"PLTE", _PALETTE), (b"tRNS", b"")], (0, 1), []),
        (8, [(b"PLTE", _PALETTE), (b"tRNS", b"\0\xff\0")], (0, 1), []),
        (8, [(b"PLTE", _PALETTE), (b"tRNS", b"\0"), (b"tRNS", b"\xff\0")], (0, 1), []),
        (8, [(b"tRNS", b"\0"), (b"PLTE", _PALETTE)], (0, 1), []),
        (8, [(b"PLTE", _PALETTE)], (0, 1), [(b"tRNS", b"\0")]),
        (8, [], (0, 1), [(b"PLTE", _PALETTE)]),
        (8, [(b"PLTE", _PALETTE)], (0, 2), []),
        (4, [(b"PLTE", _PALETTE)], (0, 15), []),
        (2, [(b"PLTE", _PALETTE)], (0, 3), []),
        (1, [(b"PLTE", _PALETTE[:3])], (0, 1), []),
    ],
)
def test_invalid_palette_rejected(decode, depth, chunks, samples, after):
    with pytest.raises(ValueError):
        decode(_png(depth, chunks, samples, after))


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize("depth", [1, 2, 4, 8])
@pytest.mark.parametrize("alpha", [None, b"\0", b"\x80", b"\xff\0", b"\x80\x40"])
def test_valid_palette_preserves_color_and_alpha(decode, depth, alpha):
    chunks = [(b"PLTE", _PALETTE)]
    if alpha is not None:
        chunks.append((b"tRNS", alpha))
    result = decode(_png(depth, chunks))
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    alphas = ((alpha or b"") + b"\xff\xff")[:2]
    with result:
        assert [result.getpixel((x, 0)) for x in range(2)] == [
            (255, 0, 0, alphas[0]),
            (0, 255, 0, alphas[1]),
        ]
