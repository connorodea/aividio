"""Bounded PNG/JPEG decoding shared by creative uploads and raster layers."""

import io
import struct

from PIL import Image, ImageMath, ImageOps

MAX_IMAGE_SOURCE_BYTES = 512 * 1024
MAX_IMAGE_DIMENSION = 2048
MAX_IMAGE_PIXELS = 4_000_000


def _validate_png_color_key(source: bytes) -> int | None:
    """Check original PNG color keys and return the indexed palette size, if any."""
    if len(source) < 33 or source[8:16] != b"\0\0\0\rIHDR":
        raise ValueError("invalid raster image")
    depth, color_type = source[24:26]
    channels = 1 if color_type == 0 else 3
    offset = 8
    seen_key = seen_data = False
    palette_size = None
    while offset + 12 <= len(source):
        size, kind = struct.unpack_from(">I4s", source, offset)
        end = offset + 12 + size
        if end > len(source):
            raise ValueError("invalid raster image")
        if kind == b"IHDR" and offset != 8:
            raise ValueError("invalid raster image")
        if kind == b"IEND":
            if color_type == 3 and palette_size is None:
                raise ValueError("invalid raster image")
            return palette_size
        if kind == b"IDAT":
            if color_type == 3 and palette_size is None:
                raise ValueError("invalid raster image")
            seen_data = True
        if kind == b"PLTE" and color_type == 3:
            if palette_size is not None or seen_data or size % 3 or not 1 <= size // 3 <= 1 << depth:
                raise ValueError("invalid raster image")
            palette_size = size // 3
        if kind == b"tRNS":
            if seen_key or seen_data or color_type not in (0, 2, 3):
                raise ValueError("invalid raster image")
            if color_type == 3:
                if palette_size is None or not 1 <= size <= palette_size:
                    raise ValueError("invalid raster image")
            else:
                if size != 2 * channels:
                    raise ValueError("invalid raster image")
                samples = struct.unpack_from(">" + "H" * channels, source, offset + 8)
                if any(sample >= 1 << depth for sample in samples):
                    raise ValueError("invalid raster image")
            seen_key = True
        offset = end
    raise ValueError("invalid raster image")


def decode_image(source: bytes) -> Image.Image:
    """Decode only bounded, single-frame PNG/JPEG; discard metadata and trailing data."""
    if type(source) is not bytes or not 0 < len(source) <= MAX_IMAGE_SOURCE_BYTES:
        raise ValueError("image must be bounded bytes")
    try:
        palette_size = None
        with Image.open(io.BytesIO(source), formats=["PNG", "JPEG"]) as image:
            if (
                not 1 <= image.width <= MAX_IMAGE_DIMENSION
                or not 1 <= image.height <= MAX_IMAGE_DIMENSION
                or image.width * image.height > MAX_IMAGE_PIXELS
                or getattr(image, "n_frames", 1) != 1
            ):
                raise ValueError("image dimensions or frame count exceed budget")
            image.verify()
            if image.format == "PNG":
                palette_size = _validate_png_color_key(source)
        with Image.open(io.BytesIO(source), formats=["PNG", "JPEG"]) as image:
            image.load()
            # Pillow otherwise silently maps undefined palette indices to fallback colors.
            if palette_size is not None and (image.mode != "P" or image.getextrema()[1] >= palette_size):
                raise ValueError("invalid raster image")
            # The validated PNG IHDR stores bit depth and color type at bytes 24–25.
            # Pillow reduces RGB16 to RGB8 on load, so comparing the original
            # tRNS key against those reduced samples can erase or invent alpha.
            # Reject this unsupported combination rather than misrender an asset.
            if image.format == "PNG" and source[24:26] == b"\x10\x02" and "transparency" in image.info:
                raise ValueError("16-bit RGB color-key transparency is unsupported; use RGBA PNG")
            oriented = ImageOps.exif_transpose(image)
            if image.format == "PNG" and source[24:26] in (b"\x02\x00", b"\x04\x00"):
                # Pillow expands 2/4-bit grayscale samples to L but retains the
                # original tRNS sample. Scale the key into the same sample space.
                transparency = oriented.info.get("transparency")
                if transparency is not None:
                    maximum = (1 << source[24]) - 1
                    if type(transparency) is not int or not 0 <= transparency <= maximum:
                        raise ValueError("invalid raster image")
                    oriented.info["transparency"] = transparency * 255 // maximum
            if oriented.mode in ("I;16", "I;16L", "I;16B"):
                # Pillow's direct RGBA conversion clips 16-bit grayscale to 255
                # and compares transparency after losing the original sample.
                transparency = oriented.info.get("transparency")
                if transparency is not None and (type(transparency) is not int or not 0 <= transparency <= 65535):
                    raise ValueError("invalid raster image")
                pixels = oriented.convert("I")
                gray = ImageMath.lambda_eval(lambda a: a["pixels"] >> 8, pixels=pixels).convert("L")
                rgba = gray.convert("RGBA")
                if transparency is not None:
                    alpha = ImageMath.lambda_eval(lambda a: (a["pixels"] != transparency) * 255, pixels=pixels).convert(
                        "L"
                    )
                    rgba.putalpha(alpha)
            else:
                rgba = oriented.convert("RGBA")
            # A fresh image prevents EXIF, ICC, textual and other source metadata
            # from surviving re-encoding. Pixel alpha is preserved.
            return Image.frombytes("RGBA", rgba.size, rgba.tobytes())
    except (OSError, SyntaxError, TypeError, struct.error, Image.DecompressionBombError) as exc:
        raise ValueError("invalid raster image") from exc


def canonical_png(source: bytes) -> bytes:
    with decode_image(source) as image:
        out = io.BytesIO()
        image.save(out, format="PNG", compress_level=6)
        return out.getvalue()
