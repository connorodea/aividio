"""Bounded PNG/JPEG decoding shared by creative uploads and raster layers."""

import io

from PIL import Image, ImageOps

MAX_IMAGE_SOURCE_BYTES = 512 * 1024
MAX_IMAGE_DIMENSION = 2048
MAX_IMAGE_PIXELS = 4_000_000


def decode_image(source: bytes) -> Image.Image:
    """Decode only bounded, single-frame PNG/JPEG; discard metadata and trailing data."""
    if type(source) is not bytes or not 0 < len(source) <= MAX_IMAGE_SOURCE_BYTES:
        raise ValueError("image must be bounded bytes")
    try:
        with Image.open(io.BytesIO(source), formats=["PNG", "JPEG"]) as image:
            if (
                not 1 <= image.width <= MAX_IMAGE_DIMENSION
                or not 1 <= image.height <= MAX_IMAGE_DIMENSION
                or image.width * image.height > MAX_IMAGE_PIXELS
                or getattr(image, "n_frames", 1) != 1
            ):
                raise ValueError("image dimensions or frame count exceed budget")
            image.verify()
        with Image.open(io.BytesIO(source), formats=["PNG", "JPEG"]) as image:
            image.load()
            rgba = ImageOps.exif_transpose(image).convert("RGBA")
            # A fresh image prevents EXIF, ICC, textual and other source metadata
            # from surviving re-encoding. Pixel alpha is preserved.
            return Image.frombytes("RGBA", rgba.size, rgba.tobytes())
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("invalid raster image") from exc


def canonical_png(source: bytes) -> bytes:
    with decode_image(source) as image:
        out = io.BytesIO()
        image.save(out, format="PNG", compress_level=6)
        return out.getvalue()
