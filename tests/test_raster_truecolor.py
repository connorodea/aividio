"""Exercise real PNG samples Pillow reduces to eight bits during decode."""

import io
import struct
import zlib

import pytest
from PIL import Image

from video_studio.raster_asset import canonical_png, decode_image


def _chunk(name, data):
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))


def _png16(pixels, *, transparent=None):
    channels = len(pixels[0])
    header = struct.pack(">IIBBBBB", len(pixels), 1, 16, 2 if channels == 3 else 6, 0, 0, 0)
    raw = b"\0" + b"".join(struct.pack(">" + "H" * channels, *pixel) for pixel in pixels)
    data = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header)
    if transparent is not None:
        data += _chunk(b"tRNS", struct.pack(">HHH", *transparent))
    return data + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize("key", [(32768, 1000, 65535), (128, 3, 255), (0, 0, 0)])
def test_16bit_rgb_color_key_rejected_instead_of_silent_alpha_corruption(decode, key):
    pixels = [(32768, 1000, 65535), (32769, 1000, 65535), (0, 0, 0)]
    with pytest.raises(ValueError, match="16-bit RGB color-key transparency"):
        decode(_png16(pixels, transparent=key))


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize(
    ("pixels", "expected"),
    [
        ([(32768, 1000, 65535), (0, 0, 0)], [(128, 3, 255, 255), (0, 0, 0, 255)]),
        ([(32768, 1000, 65535, 0), (0, 0, 0, 32768)], [(128, 3, 255, 0), (0, 0, 0, 128)]),
    ],
)
def test_16bit_rgb_without_key_and_explicit_rgba_alpha_still_supported(decode, pixels, expected):
    result = decode(_png16(pixels))
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    with result:
        assert result.mode == "RGBA"
        assert [result.getpixel((x, 0)) for x in range(len(pixels))] == expected


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
def test_8bit_rgb_color_key_is_preserved(decode):
    source = Image.new("RGB", (2, 1), (128, 3, 255))
    source.putpixel((1, 0), (129, 3, 255))
    out = io.BytesIO()
    source.save(out, format="PNG", transparency=(128, 3, 255))
    result = decode(out.getvalue())
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    with result:
        assert result.getpixel((0, 0)) == (128, 3, 255, 0)
        assert result.getpixel((1, 0)) == (129, 3, 255, 255)
