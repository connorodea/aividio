import hashlib
import io

import pytest
from PIL import Image, PngImagePlugin

from video_studio.ingest import UploadRejected, finalize
from video_studio.raster_asset import canonical_png, decode_image


def _png(image, **kwargs):
    out = io.BytesIO()
    image.save(out, format="PNG", **kwargs)
    return out.getvalue()


@pytest.mark.parametrize("key", ["xmp", "transparency"])
@pytest.mark.parametrize("decode", [decode_image, canonical_png])
def test_malformed_reserved_metadata_is_rejected(key, decode):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text(key, "not structured metadata")
    source = _png(Image.new("RGB", (32, 24), "red"), pnginfo=metadata)
    with pytest.raises(ValueError, match="invalid raster image"):
        decode(source)


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P"])
def test_valid_text_metadata_is_stripped(mode):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "ordinary text")
    source = _png(Image.new(mode, (32, 24)), pnginfo=metadata)
    with Image.open(io.BytesIO(canonical_png(source))) as result:
        assert result.mode == "RGBA"
        assert result.size == (32, 24)
        assert "Comment" not in result.info


def test_valid_rgb_transparency_is_preserved():
    image = Image.new("RGB", (32, 24), "red")
    image.putpixel((1, 1), (0, 0, 255))
    source = _png(image, transparency=(255, 0, 0))
    with decode_image(source) as decoded:
        assert decoded.getpixel((0, 0)) == (255, 0, 0, 0)
        assert decoded.getpixel((1, 1)) == (0, 0, 255, 255)


def test_valid_jpeg_orientation_is_preserved():
    image = Image.new("RGB", (32, 24), "red")
    exif = Image.Exif()
    exif[274] = 6
    out = io.BytesIO()
    image.save(out, format="JPEG", exif=exif)
    with decode_image(out.getvalue()) as decoded:
        assert decoded.size == (24, 32)
        assert not decoded.getexif()


@pytest.mark.parametrize("key", ["xmp", "transparency"])
def test_invalid_metadata_rejects_and_removes_partial_upload(key, tmp_path):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text(key, "not structured metadata")
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buffer, format="PNG", pnginfo=metadata)
    part, dest = tmp_path / "source.part", tmp_path / "source"
    part.write_bytes(buffer.getvalue())
    with pytest.raises(UploadRejected, match="bounded single-frame"):
        finalize(part, dest, 60, image_filename="still.png")
    assert not part.exists()
    assert not dest.exists()


def test_valid_text_metadata_finalizes_without_rewriting_upload(tmp_path):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "ordinary text")
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buffer, format="PNG", pnginfo=metadata)
    data = buffer.getvalue()
    part, dest = tmp_path / "source.part", tmp_path / "source"
    part.write_bytes(data)
    info, digest = finalize(part, dest, 60, image_filename="still.png")
    assert (info.container, info.width, info.height) == ("png", 32, 32)
    assert digest == hashlib.sha256(data).hexdigest()
    assert dest.read_bytes() == data
    assert not part.exists()


@pytest.fixture(params=["PNG", "JPEG"])
def broken_exif_image(request):
    if request.param == "PNG":
        # TIFF header lacks its four-byte IFD offset.
        exif = bytes.fromhex("4578696600004d4d002a")
    else:
        # Malformed TIFF field plus orientation 6 triggers EXIF reserialization.
        exif = bytes.fromhex(
            "4578696600004d4d002a00000008000201200002000000050000002601120003000000010006000000000000746573740000"
        )
    out = io.BytesIO()
    Image.new("RGB", (32, 24), "red").save(out, format=request.param, exif=exif)
    return request.param.lower(), out.getvalue()


@pytest.mark.parametrize("decode", [decode_image, canonical_png])
def test_malformed_binary_exif_is_rejected(broken_exif_image, decode):
    _, data = broken_exif_image
    with pytest.raises(ValueError, match="invalid raster image"):
        decode(data)


def test_malformed_binary_exif_removes_partial_upload(broken_exif_image, tmp_path):
    extension, data = broken_exif_image
    part, dest = tmp_path / "source.part", tmp_path / "source"
    part.write_bytes(data)
    with pytest.raises(UploadRejected, match="bounded single-frame"):
        finalize(part, dest, 60, image_filename=f"still.{extension}")
    assert not part.exists()
    assert not dest.exists()


@pytest.mark.parametrize("format_name", ["PNG", "JPEG"])
def test_valid_binary_exif_upload_preserves_bytes_and_display_dimensions(format_name, tmp_path):
    exif = Image.Exif()
    exif[274] = 6
    out = io.BytesIO()
    Image.new("RGB", (32, 24), "red").save(out, format=format_name, exif=exif)
    data = out.getvalue()
    part, dest = tmp_path / "source.part", tmp_path / "source"
    part.write_bytes(data)
    info, digest = finalize(part, dest, 60, image_filename=f"still.{format_name.lower()}")
    assert (info.container, info.width, info.height) == (format_name.lower(), 24, 32)
    assert digest == hashlib.sha256(data).hexdigest()
    assert dest.read_bytes() == data
    assert not part.exists()
    with Image.open(io.BytesIO(canonical_png(data))) as result:
        assert result.size == (24, 32)
        assert not result.getexif()
