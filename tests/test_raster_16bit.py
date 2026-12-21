import io

import pytest
from PIL import Image, PngImagePlugin

from video_studio.raster_asset import canonical_png, decode_image


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
@pytest.mark.parametrize("transparent", [None, 32768, 32769])
def test_grayscale_16bit_preserves_tonal_range_and_exact_transparency(decode, transparent):
    values = [0, 255, 256, 16384, 32768, 32769, 65535]
    image = Image.new("I;16", (len(values), 1))
    for x, value in enumerate(values):
        image.putpixel((x, 0), value)
    out = io.BytesIO()
    kwargs = {} if transparent is None else {"transparency": transparent}
    image.save(out, format="PNG", **kwargs)
    result = decode(out.getvalue())
    if isinstance(result, bytes):
        result = Image.open(io.BytesIO(result))
    with result:
        assert result.mode == "RGBA"
        assert result.size == (len(values), 1)
        assert [result.getpixel((x, 0)) for x in range(len(values))] == [
            (value >> 8, value >> 8, value >> 8, 0 if value == transparent else 255) for value in values
        ]


def test_grayscale_16bit_exif_orientation_precedes_alpha_conversion():
    image = Image.new("I;16", (3, 2), 16384)
    image.putpixel((0, 0), 32768)
    exif = Image.Exif()
    exif[274] = 6
    out = io.BytesIO()
    image.save(out, format="PNG", transparency=32768, exif=exif)
    with decode_image(out.getvalue()) as result:
        assert result.size == (2, 3)
        assert result.getpixel((1, 0)) == (128, 128, 128, 0)
        assert result.getpixel((0, 0)) == (64, 64, 64, 255)
        assert not result.getexif()


def test_grayscale_16bit_invalid_transparency_metadata_is_rejected():
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("transparency", "not a sample")
    out = io.BytesIO()
    Image.new("I;16", (2, 2)).save(out, format="PNG", pnginfo=metadata)
    with pytest.raises(ValueError, match="invalid raster image"):
        decode_image(out.getvalue())
