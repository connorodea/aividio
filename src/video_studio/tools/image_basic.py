"""Pure-CPU Pillow/NumPy image tools (no ML models, no network calls)."""

from __future__ import annotations

import math
from collections import deque
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from video_studio.tools.base import Tool, ToolInputError, ToolOutput

BUNDLED_FONT_PATH = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "DejaVuSans-Bold.ttf"

MAX_CANVAS_DIM = 8192
MAX_SOURCE_PIXELS = 64_000_000
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"})
OUTPUT_FORMATS = ("png", "jpeg", "webp")

SOCIAL_PRESETS: dict[str, tuple[int, int]] = {
    "ig-post": (1080, 1080),
    "ig-square": (1080, 1080),
    "ig-portrait": (1080, 1350),
    "ig-landscape": (1080, 566),
    "ig-story": (1080, 1920),
    "ig-reel": (1080, 1920),
    "tiktok": (1080, 1920),
    "tiktok-cover": (1080, 1920),
    "yt-thumbnail": (1280, 720),
    "yt-short": (1080, 1920),
    "yt-banner": (2560, 1440),
    "x-post": (1600, 900),
    "x-header": (1500, 500),
    "x-card": (1200, 628),
    "linkedin-post": (1200, 627),
    "linkedin-square": (1200, 1200),
    "linkedin-banner": (1584, 396),
    "pinterest-pin": (1000, 1500),
    "pinterest-square": (1000, 1000),
    "pinterest-long": (1000, 2100),
}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _parse_color(value: Any) -> tuple[int, int, int, int]:
    """Parse a hex/CSS color string (or 'transparent') into an RGBA tuple."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("color must be a non-empty string")
    text = value.strip()
    if text.lower() == "transparent":
        return (0, 0, 0, 0)
    rgb = ImageColor.getrgb(text)
    if len(rgb) == 3:
        return (rgb[0], rgb[1], rgb[2], 255)
    return (rgb[0], rgb[1], rgb[2], rgb[3])


def _rgba_to_hex(rgba: tuple[int, int, int, int]) -> str:
    r, g, b, a = rgba
    if a == 255:
        return f"#{r:02x}{g:02x}{b:02x}"
    return f"#{r:02x}{g:02x}{b:02x}{a:02x}"


def _open_image(path: Path, field_path: str) -> Image.Image:
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_file():
        raise ToolInputError([{"path": field_path, "message": f"file does not exist: {path}"}])
    try:
        with Image.open(path) as opened:
            if opened.width * opened.height > MAX_SOURCE_PIXELS:
                raise ToolInputError([{"path": field_path, "message": "image exceeds pixel limit"}])
            opened.load()
            img = ImageOps.exif_transpose(opened)
            return img.convert("RGBA")
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ToolInputError([{"path": field_path, "message": f"unreadable image: {exc}"}]) from exc


def _check_input_file(inputs: dict[str, Path], key: str, errors: list[dict[str, str]]) -> Path | None:
    raw = inputs.get(key)
    if raw is None:
        errors.append({"path": f"inputs.{key}", "message": f"missing required input '{key}'"})
        return None
    path = Path(raw)
    if not path.is_file():
        errors.append({"path": f"inputs.{key}", "message": f"input file not found: {path}"})
        return None
    return path


def _reject_unknown_params(params: dict[str, Any], allowed: set[str], errors: list[dict[str, str]]) -> None:
    for key in sorted(params):
        if key not in allowed:
            errors.append({"path": f"params.{key}", "message": f"unknown parameter '{key}'"})


def _load_bundled_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(BUNDLED_FONT_PATH), max(6, int(size)))


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: int, draw: ImageDraw.ImageDraw) -> list[str]:
    """Wrap text preserving explicit newlines and splitting overlong single words."""
    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = ""
        for word in words:
            candidate = f"{current} {word}" if current else word
            if draw.textlength(candidate, font=font) <= max_width:
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            if draw.textlength(word, font=font) <= max_width:
                current = word
            else:
                chunk = ""
                for ch in word:
                    if chunk and draw.textlength(chunk + ch, font=font) > max_width:
                        lines.append(chunk)
                        chunk = ch
                    else:
                        chunk += ch
                current = chunk
        if current:
            lines.append(current)
    return lines or [""]


def _save_image(
    img: Image.Image,
    out_dir: Path,
    stem: str,
    fmt: str,
    quality: int = 92,
    jpeg_bg: tuple[int, int, int, int] = (255, 255, 255, 255),
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = "jpg" if fmt == "jpeg" else fmt
    out_path = out_dir / f"{stem}.{ext}"
    if fmt == "jpeg":
        bg = Image.new("RGBA", img.size, (jpeg_bg[0], jpeg_bg[1], jpeg_bg[2], 255))
        flat = Image.alpha_composite(bg, img.convert("RGBA")).convert("RGB")
        flat.save(out_path, format="JPEG", quality=quality, optimize=True)
    elif fmt == "webp":
        img.convert("RGBA").save(out_path, format="WEBP", quality=quality)
    else:
        img.convert("RGBA").save(out_path, format="PNG", compress_level=6)
    return out_path


def _saliency_crop_box(img: Image.Image, target_w: int, target_h: int) -> tuple[int, int, int, int]:
    """Compute crop box matching target aspect ratio maximizing combined edge + color-contrast saliency."""
    src_w, src_h = img.size
    target_aspect = target_w / target_h
    src_aspect = src_w / src_h

    if abs(src_aspect - target_aspect) < 1e-6:
        return (0, 0, src_w, src_h)

    if src_aspect > target_aspect:
        crop_h = src_h
        crop_w = max(1, min(src_w, round(src_h * target_aspect)))
    else:
        crop_w = src_w
        crop_h = max(1, min(src_h, round(src_w / target_aspect)))

    max_side = 256
    scale = min(1.0, max_side / max(src_w, src_h))
    sw = max(2, round(src_w * scale))
    sh = max(2, round(src_h * scale))
    small = img.convert("RGB").resize((sw, sh), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32) / 255.0

    # Luminance gradient energy (edges/details).
    lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    gx = np.abs(np.diff(lum, axis=1, prepend=lum[:, :1]))
    gy = np.abs(np.diff(lum, axis=0, prepend=lum[:1, :]))
    edge_map = gx + gy

    # Global color contrast (distance from mean RGB).
    mean_rgb = arr.mean(axis=(0, 1), keepdims=True)
    color_dist = np.linalg.norm(arr - mean_rgb, axis=2)

    # Mild center bias breaks ties on uniform backgrounds.
    yy = np.linspace(-1.0, 1.0, sh, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, sw, dtype=np.float32)[None, :]
    center_bias = np.exp(-0.5 * ((xx / 0.9) ** 2 + (yy / 0.9) ** 2))

    saliency = (edge_map * 1.5 + color_dist) * (0.75 + 0.25 * center_bias) + 1e-4 * center_bias

    # 2D summed-area table to find globally optimal window of scaled crop dimensions.
    win_w = max(1, min(sw, round(crop_w * scale)))
    win_h = max(1, min(sh, round(crop_h * scale)))

    integral = np.pad(saliency.astype(np.float64), ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    window_sums = (
        integral[win_h:, win_w:] - integral[:-win_h, win_w:] - integral[win_h:, :-win_w] + integral[:-win_h, :-win_w]
    )
    best_idx = int(np.argmax(window_sums))
    best_y, best_x = divmod(best_idx, window_sums.shape[1])

    x0 = max(0, min(src_w - crop_w, round(best_x / scale)))
    y0 = max(0, min(src_h - crop_h, round(best_y / scale)))
    return (x0, y0, x0 + crop_w, y0 + crop_h)


def _center_crop_box(src_w: int, src_h: int, target_w: int, target_h: int) -> tuple[int, int, int, int]:
    target_aspect = target_w / target_h
    src_aspect = src_w / src_h
    if src_aspect > target_aspect:
        crop_h = src_h
        crop_w = max(1, min(src_w, round(src_h * target_aspect)))
    else:
        crop_w = src_w
        crop_h = max(1, min(src_h, round(src_w / target_aspect)))
    x0 = (src_w - crop_w) // 2
    y0 = (src_h - crop_h) // 2
    return (x0, y0, x0 + crop_w, y0 + crop_h)


class SocialResizeTool(Tool):
    name: ClassVar[str] = "social-resize"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Resize an image to social-media platform presets (IG/TikTok/YT/X/LinkedIn/Pinterest) "
        "with fit, fill, or saliency/center smart-crop."
    )
    inputs: ClassVar[dict[str, str]] = {"image": "image/*"}
    license: ClassVar[str] = "MIT-CMU AND BSD-3-Clause"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "preset": {
                "type": "string",
                "enum": sorted(SOCIAL_PRESETS.keys()),
                "description": "Social platform preset dimensions.",
            },
            "width": {"type": "integer", "minimum": 16, "maximum": MAX_CANVAS_DIM},
            "height": {"type": "integer", "minimum": 16, "maximum": MAX_CANVAS_DIM},
            "mode": {
                "type": "string",
                "enum": ["fit", "fill", "smart-crop"],
                "default": "smart-crop",
                "description": "fit=letterbox inside target; fill=center-crop to cover; smart-crop=saliency/center.",
            },
            "crop_anchor": {
                "type": "string",
                "enum": ["saliency", "center"],
                "default": "saliency",
                "description": "Crop focus strategy when mode is smart-crop.",
            },
            "background": {
                "type": "string",
                "default": "#000000",
                "description": "Background fill color for fit mode (hex, CSS name, or 'transparent').",
            },
            "format": {"type": "string", "enum": list(OUTPUT_FORMATS), "default": "png"},
            "quality": {"type": "integer", "minimum": 1, "maximum": 100, "default": 92},
        },
    }

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _check_input_file(inputs, "image", errors)
        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
            raise ToolInputError(errors)

        _reject_unknown_params(params, set(self.params_schema["properties"]), errors)

        preset = params.get("preset")
        width = params.get("width")
        height = params.get("height")
        if preset is None and (width is None or height is None):
            errors.append({"path": "params.preset", "message": "provide either 'preset' or both 'width' and 'height'"})
        if preset is not None and preset not in SOCIAL_PRESETS:
            errors.append({"path": "params.preset", "message": f"unknown preset '{preset}'"})
        for dim_name, dim_val in (("width", width), ("height", height)):
            if dim_val is not None and (not _is_int(dim_val) or not 16 <= dim_val <= MAX_CANVAS_DIM):
                errors.append({"path": f"params.{dim_name}", "message": f"must be integer in 16..{MAX_CANVAS_DIM}"})

        mode = params.get("mode", "smart-crop")
        if mode not in ("fit", "fill", "smart-crop"):
            errors.append({"path": "params.mode", "message": "must be one of: fit, fill, smart-crop"})

        crop_anchor = params.get("crop_anchor", "saliency")
        if crop_anchor not in ("saliency", "center"):
            errors.append({"path": "params.crop_anchor", "message": "must be one of: saliency, center"})

        bg = params.get("background", "#000000")
        try:
            _parse_color(bg)
        except ValueError as exc:
            errors.append({"path": "params.background", "message": str(exc)})

        fmt = params.get("format", "png")
        if fmt not in OUTPUT_FORMATS:
            errors.append({"path": "params.format", "message": f"must be one of: {', '.join(OUTPUT_FORMATS)}"})

        quality = params.get("quality", 92)
        if not _is_int(quality) or not 1 <= quality <= 100:
            errors.append({"path": "params.quality", "message": "must be integer in 1..100"})

        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        img = _open_image(Path(inputs["image"]), "inputs.image")
        preset = params.get("preset")
        if preset is not None:
            default_w, default_h = SOCIAL_PRESETS[preset]
            target_w = int(params.get("width", default_w))
            target_h = int(params.get("height", default_h))
        else:
            target_w = int(params["width"])
            target_h = int(params["height"])

        mode = str(params.get("mode", "smart-crop"))
        crop_anchor = str(params.get("crop_anchor", "saliency"))
        bg_rgba = _parse_color(params.get("background", "#000000"))
        fmt = str(params.get("format", "png"))
        quality = int(params.get("quality", 92))
        src_w, src_h = img.size

        paste_box: list[int] | None = None
        if mode == "fit":
            scale = min(target_w / src_w, target_h / src_h)
            new_w = max(1, round(src_w * scale))
            new_h = max(1, round(src_h * scale))
            resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (target_w, target_h), bg_rgba)
            px = (target_w - new_w) // 2
            py = (target_h - new_h) // 2
            canvas.alpha_composite(resized, (px, py))
            out_img = canvas
            crop_box = (0, 0, src_w, src_h)
            paste_box = [px, py, px + new_w, py + new_h]
        elif mode == "fill" or crop_anchor == "center":
            crop_box = _center_crop_box(src_w, src_h, target_w, target_h)
            out_img = img.crop(crop_box).resize((target_w, target_h), Image.Resampling.LANCZOS)
        else:
            crop_box = _saliency_crop_box(img, target_w, target_h)
            out_img = img.crop(crop_box).resize((target_w, target_h), Image.Resampling.LANCZOS)

        slug = preset if preset is not None else f"{target_w}x{target_h}"
        out_path = _save_image(out_img, out_dir, f"social_resize_{slug}", fmt, quality=quality, jpeg_bg=bg_rgba)
        data: dict[str, Any] = {
            "preset": preset,
            "mode": mode,
            "crop_anchor": crop_anchor,
            "source_size": [src_w, src_h],
            "output_size": [target_w, target_h],
            "crop_box": list(crop_box),
            "format": fmt,
        }
        if paste_box is not None:
            data["paste_box"] = paste_box
        return ToolOutput(files=[out_path], data=data)


class CheckerboardTool(Tool):
    name: ClassVar[str] = "checkerboard"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = "Generate a checkerboard image with configurable size, square pitch, and colors."
    inputs: ClassVar[dict[str, str]] = {}
    license: ClassVar[str] = "MIT-CMU AND BSD-3-Clause"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "size": {
                "oneOf": [
                    {"type": "integer", "minimum": 1, "maximum": MAX_CANVAS_DIM},
                    {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1, "maximum": MAX_CANVAS_DIM},
                        "minItems": 2,
                        "maxItems": 2,
                    },
                ],
                "description": "Canvas dimensions as [width, height] or single square integer.",
            },
            "width": {"type": "integer", "minimum": 1, "maximum": MAX_CANVAS_DIM, "default": 512},
            "height": {"type": "integer", "minimum": 1, "maximum": MAX_CANVAS_DIM, "default": 512},
            "square": {"type": "integer", "minimum": 1, "maximum": 4096, "default": 32},
            "colors": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 2,
                "maxItems": 2,
                "default": ["#ffffff", "#cccccc"],
                "description": "Two alternating colors (hex, CSS name, or 'transparent').",
            },
            "format": {"type": "string", "enum": list(OUTPUT_FORMATS), "default": "png"},
        },
    }

    def _resolve_size(self, params: dict[str, Any]) -> tuple[int, int]:
        if "size" in params:
            size = params["size"]
            if _is_int(size):
                return int(size), int(size)
            return int(size[0]), int(size[1])
        return int(params.get("width", 512)), int(params.get("height", 512))

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
            raise ToolInputError(errors)

        _reject_unknown_params(params, set(self.params_schema["properties"]), errors)

        if "size" in params:
            size = params["size"]
            if _is_int(size):
                if not 1 <= size <= MAX_CANVAS_DIM:
                    errors.append({"path": "params.size", "message": f"must be integer in 1..{MAX_CANVAS_DIM}"})
            elif isinstance(size, list) and len(size) == 2 and all(_is_int(v) for v in size):
                if not (1 <= size[0] <= MAX_CANVAS_DIM and 1 <= size[1] <= MAX_CANVAS_DIM):
                    errors.append({"path": "params.size", "message": f"dimensions must be in 1..{MAX_CANVAS_DIM}"})
            else:
                errors.append({"path": "params.size", "message": "must be an integer or [width, height] integer pair"})
        else:
            for dim_name in ("width", "height"):
                val = params.get(dim_name, 512)
                if not _is_int(val) or not 1 <= val <= MAX_CANVAS_DIM:
                    errors.append({"path": f"params.{dim_name}", "message": f"must be integer in 1..{MAX_CANVAS_DIM}"})

        square = params.get("square", 32)
        if not _is_int(square) or not 1 <= square <= 4096:
            errors.append({"path": "params.square", "message": "must be integer in 1..4096"})

        colors = params.get("colors", ["#ffffff", "#cccccc"])
        if not isinstance(colors, list) or len(colors) != 2:
            errors.append({"path": "params.colors", "message": "must be a 2-element list of color strings"})
        else:
            for idx, color in enumerate(colors):
                try:
                    _parse_color(color)
                except ValueError as exc:
                    errors.append({"path": f"params.colors[{idx}]", "message": str(exc)})

        fmt = params.get("format", "png")
        if fmt not in OUTPUT_FORMATS:
            errors.append({"path": "params.format", "message": f"must be one of: {', '.join(OUTPUT_FORMATS)}"})

        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        width, height = self._resolve_size(params)
        square = int(params.get("square", 32))
        colors_raw = params.get("colors", ["#ffffff", "#cccccc"])
        c0 = _parse_color(colors_raw[0])
        c1 = _parse_color(colors_raw[1])
        fmt = str(params.get("format", "png"))

        ys = np.arange(height, dtype=np.int32) // square
        xs = np.arange(width, dtype=np.int32) // square
        even_mask = ((ys[:, None] + xs[None, :]) & 1) == 0

        arr = np.empty((height, width, 4), dtype=np.uint8)
        arr[even_mask] = c0
        arr[~even_mask] = c1
        img = Image.fromarray(arr, mode="RGBA")
        out_path = _save_image(img, out_dir, "checkerboard", fmt)
        return ToolOutput(
            files=[out_path],
            data={
                "width": width,
                "height": height,
                "square": square,
                "colors": [_rgba_to_hex(c0), _rgba_to_hex(c1)],
                "format": fmt,
            },
        )


def _kmeans_rgb(pixels: np.ndarray, k: int, max_iter: int, seed: int) -> tuple[np.ndarray, np.ndarray]:
    """Deterministic k-means++ clustering on (N, 3) float32 RGB array. Returns (centroids, labels)."""
    n = pixels.shape[0]
    unique_rgb = np.unique(pixels.astype(np.uint8), axis=0)
    effective_k = min(k, len(unique_rgb))
    if effective_k <= 1:
        centroid = pixels.mean(axis=0, keepdims=True)
        return centroid, np.zeros(n, dtype=np.int32)

    rng = np.random.default_rng(seed)
    centroids = np.empty((effective_k, 3), dtype=np.float32)
    first_idx = int(rng.integers(0, n))
    centroids[0] = pixels[first_idx]

    min_dist_sq = np.sum((pixels - centroids[0]) ** 2, axis=1)
    for c_idx in range(1, effective_k):
        total = float(min_dist_sq.sum())
        if total <= 0.0:
            centroids[c_idx] = unique_rgb[c_idx % len(unique_rgb)].astype(np.float32)
        else:
            probs = min_dist_sq / total
            chosen = int(rng.choice(n, p=probs))
            centroids[c_idx] = pixels[chosen]
        dist_sq = np.sum((pixels - centroids[c_idx]) ** 2, axis=1)
        min_dist_sq = np.minimum(min_dist_sq, dist_sq)

    labels = np.zeros(n, dtype=np.int32)
    for _ in range(max_iter):
        # Chunked distance computation keeps peak memory small.
        dists = np.sum((pixels[:, None, :] - centroids[None, :, :]) ** 2, axis=2)
        new_labels = np.argmin(dists, axis=1).astype(np.int32)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        new_centroids = centroids.copy()
        for c_idx in range(effective_k):
            members = pixels[labels == c_idx]
            if len(members) > 0:
                new_centroids[c_idx] = members.mean(axis=0)
        shift = float(np.max(np.linalg.norm(new_centroids - centroids, axis=1)))
        centroids = new_centroids
        if shift < 0.5:
            break

    return centroids, labels


def _contrast_text_color(rgb: tuple[int, int, int]) -> tuple[int, int, int, int]:
    lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    return (17, 17, 17, 255) if lum >= 145 else (250, 250, 250, 255)


class ColorExtractTool(Tool):
    name: ClassVar[str] = "color-extract"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Extract dominant colors with k-means clustering, returning hex codes, percentages, and a swatch PNG."
    )
    inputs: ClassVar[dict[str, str]] = {"image": "image/*"}
    license: ClassVar[str] = "MIT-CMU AND BSD-3-Clause AND Bitstream-Vera"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "k": {"type": "integer", "minimum": 1, "maximum": 16, "default": 5},
            "max_samples": {"type": "integer", "minimum": 100, "maximum": 200000, "default": 20000},
            "max_iter": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
            "seed": {"type": "integer", "default": 42},
            "ignore_transparent": {"type": "boolean", "default": True},
            "swatch_width": {"type": "integer", "minimum": 120, "maximum": 4096, "default": 600},
            "swatch_height": {"type": "integer", "minimum": 40, "maximum": 1024, "default": 140},
            "labels": {"type": "boolean", "default": True},
        },
    }

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _check_input_file(inputs, "image", errors)
        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
            raise ToolInputError(errors)

        _reject_unknown_params(params, set(self.params_schema["properties"]), errors)

        bounds = {
            "k": (1, 16),
            "max_samples": (100, 200000),
            "max_iter": (1, 100),
            "swatch_width": (120, 4096),
            "swatch_height": (40, 1024),
        }
        for name, (lo, hi) in bounds.items():
            if name in params and (not _is_int(params[name]) or not lo <= params[name] <= hi):
                errors.append({"path": f"params.{name}", "message": f"must be integer in {lo}..{hi}"})
        if "seed" in params and not _is_int(params["seed"]):
            errors.append({"path": "params.seed", "message": "must be an integer"})
        for bname in ("ignore_transparent", "labels"):
            if bname in params and not isinstance(params[bname], bool):
                errors.append({"path": f"params.{bname}", "message": "must be a boolean"})

        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        img = _open_image(Path(inputs["image"]), "inputs.image")
        k = int(params.get("k", 5))
        max_samples = int(params.get("max_samples", 20000))
        max_iter = int(params.get("max_iter", 25))
        seed = int(params.get("seed", 42))
        ignore_transparent = bool(params.get("ignore_transparent", True))
        swatch_w = int(params.get("swatch_width", 600))
        swatch_h = int(params.get("swatch_height", 140))
        draw_labels = bool(params.get("labels", True))

        arr = np.asarray(img, dtype=np.uint8)
        flat = arr.reshape(-1, 4)
        if ignore_transparent:
            opaque = flat[flat[:, 3] >= 128]
            rgb_all = opaque[:, :3] if len(opaque) > 0 else flat[:, :3]
        else:
            rgb_all = flat[:, :3]

        total_pixels = int(len(rgb_all))
        if total_pixels > max_samples:
            rng = np.random.default_rng(seed)
            sample_idx = rng.choice(total_pixels, size=max_samples, replace=False)
            sample = rgb_all[sample_idx].astype(np.float32)
        else:
            sample = rgb_all.astype(np.float32)

        centroids, _ = _kmeans_rgb(sample, k=k, max_iter=max_iter, seed=seed)

        # Assign all opaque pixels to nearest centroid in chunks for accurate percentages.
        counts = np.zeros(len(centroids), dtype=np.int64)
        chunk_size = 50000
        for start in range(0, total_pixels, chunk_size):
            chunk = rgb_all[start : start + chunk_size].astype(np.float32)
            dists = np.sum((chunk[:, None, :] - centroids[None, :, :]) ** 2, axis=2)
            nearest = np.argmin(dists, axis=1)
            counts += np.bincount(nearest, minlength=len(centroids))

        order = np.argsort(-counts)
        palette: list[dict[str, Any]] = []
        for idx in order:
            cnt = int(counts[idx])
            if cnt == 0:
                continue
            r, g, b = (int(np.clip(round(float(v)), 0, 255)) for v in centroids[idx])
            pct = round((cnt / total_pixels) * 100.0, 2)
            palette.append(
                {
                    "hex": f"#{r:02x}{g:02x}{b:02x}",
                    "rgb": [r, g, b],
                    "percentage": pct,
                    "count": cnt,
                }
            )

        # Render swatch PNG: proportional strip at bottom + equal labeled tiles above.
        swatch = Image.new("RGBA", (swatch_w, swatch_h), (24, 24, 27, 255))
        draw = ImageDraw.Draw(swatch)
        strip_h = max(10, swatch_h // 7)
        tile_h = swatch_h - strip_h
        n_colors = max(1, len(palette))
        font_size = max(8, min(20, int(swatch_w / (n_colors * 7.5)), int(tile_h * 0.34)))
        font = _load_bundled_font(font_size)

        for i, entry in enumerate(palette):
            x0 = round(i * swatch_w / n_colors)
            x1 = round((i + 1) * swatch_w / n_colors)
            rgb_tuple = (entry["rgb"][0], entry["rgb"][1], entry["rgb"][2])
            draw.rectangle([x0, 0, x1, tile_h], fill=(*rgb_tuple, 255))
            if draw_labels and (x1 - x0) >= 48 and tile_h >= 30:
                fg = _contrast_text_color(rgb_tuple)
                label_top = entry["hex"].upper()
                label_bot = f"{entry['percentage']:.1f}%"
                cx = (x0 + x1) / 2
                cy = tile_h / 2
                draw.text((cx, cy - font_size * 0.65), label_top, font=font, fill=fg, anchor="mm")
                draw.text((cx, cy + font_size * 0.65), label_bot, font=font, fill=fg, anchor="mm")

        cursor = 0.0
        for i, entry in enumerate(palette):
            span = (entry["count"] / total_pixels) * swatch_w
            x0 = round(cursor)
            x1 = swatch_w if i == len(palette) - 1 else round(cursor + span)
            rgb_tuple = (entry["rgb"][0], entry["rgb"][1], entry["rgb"][2])
            draw.rectangle([x0, tile_h, x1, swatch_h], fill=(*rgb_tuple, 255))
            cursor += span

        out_path = _save_image(swatch, out_dir, "palette_swatch", "png")
        return ToolOutput(
            files=[out_path],
            data={
                "k": len(palette),
                "total_pixels": total_pixels,
                "palette": palette,
            },
        )


def _connected_components(mask: np.ndarray, min_area: int) -> list[dict[str, Any]]:
    """Find 4-connected components in a boolean 2D mask without scipy/cv2."""
    h, w = mask.shape
    visited = np.zeros((h, w), dtype=bool)
    ys, xs = np.nonzero(mask)
    components: list[dict[str, Any]] = []

    for sy, sx in zip(ys.tolist(), xs.tolist(), strict=True):
        if visited[sy, sx]:
            continue
        queue: deque[tuple[int, int]] = deque([(sy, sx)])
        visited[sy, sx] = True
        area = 0
        sum_x = 0
        sum_y = 0
        min_x = max_x = sx
        min_y = max_y = sy
        while queue:
            cy, cx = queue.popleft()
            area += 1
            sum_x += cx
            sum_y += cy
            if cx < min_x:
                min_x = cx
            if cx > max_x:
                max_x = cx
            if cy < min_y:
                min_y = cy
            if cy > max_y:
                max_y = cy
            if cy > 0 and mask[cy - 1, cx] and not visited[cy - 1, cx]:
                visited[cy - 1, cx] = True
                queue.append((cy - 1, cx))
            if cy + 1 < h and mask[cy + 1, cx] and not visited[cy + 1, cx]:
                visited[cy + 1, cx] = True
                queue.append((cy + 1, cx))
            if cx > 0 and mask[cy, cx - 1] and not visited[cy, cx - 1]:
                visited[cy, cx - 1] = True
                queue.append((cy, cx - 1))
            if cx + 1 < w and mask[cy, cx + 1] and not visited[cy, cx + 1]:
                visited[cy, cx + 1] = True
                queue.append((cy, cx + 1))

        if area >= min_area:
            components.append(
                {
                    "cx": sum_x / area,
                    "cy": sum_y / area,
                    "min_x": min_x,
                    "min_y": min_y,
                    "max_x": max_x,
                    "max_y": max_y,
                    "area": area,
                }
            )
    components.sort(key=lambda c: c["area"], reverse=True)
    return components


def _box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax0, ay0, aw, ah = a
    bx0, by0, bw, bh = b
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax0 + aw, bx0 + bw)
    iy1 = min(ay0 + ah, by0 + bh)
    iw = max(0, ix1 - ix0)
    ih = max(0, iy1 - iy0)
    inter = iw * ih
    if inter == 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _template_similarity_map(image_rgb: np.ndarray, tpl_rgb: np.ndarray) -> np.ndarray:
    """Compute exact similarity map in [0, 1] using FFT cross-correlation + summed-area-table SSD."""
    img_h, img_w, _ = image_rgb.shape
    tpl_h, tpl_w, _ = tpl_rgb.shape
    out_h = img_h - tpl_h + 1
    out_w = img_w - tpl_w + 1

    img_f = image_rgb.astype(np.float64)
    tpl_f = tpl_rgb.astype(np.float64)

    # Compute exact SSD across all 3 RGB channels via FFT:
    # sum((I - T)^2) = sum(I^2) - 2*sum(I*T) + sum(T^2)
    fft_h = 1 << (img_h + tpl_h - 2).bit_length()
    fft_w = 1 << (img_w + tpl_w - 2).bit_length()

    cross = np.zeros((out_h, out_w), dtype=np.float64)
    for ch in range(3):
        f_img = np.fft.rfft2(img_f[:, :, ch], s=(fft_h, fft_w))
        f_tpl = np.fft.rfft2(tpl_f[::-1, ::-1, ch], s=(fft_h, fft_w))
        conv = np.fft.irfft2(f_img * f_tpl, s=(fft_h, fft_w))
        cross += conv[tpl_h - 1 : tpl_h - 1 + out_h, tpl_w - 1 : tpl_w - 1 + out_w]

    img_sq = np.sum(img_f * img_f, axis=2)
    integral = np.pad(img_sq, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    win_sq = (
        integral[tpl_h:, tpl_w:] - integral[:-tpl_h, tpl_w:] - integral[tpl_h:, :-tpl_w] + integral[:-tpl_h, :-tpl_w]
    )
    tpl_sq = float(np.sum(tpl_f * tpl_f))

    ssd = np.maximum(0.0, win_sq - 2.0 * cross + tpl_sq)
    max_ssd = float(tpl_h * tpl_w * 3 * (255.0**2))
    rmse_sim = np.clip(1.0 - np.sqrt(ssd / max_ssd), 0.0, 1.0)

    # For textured templates, multiply by zero-mean normalized cross-correlation (ZNCC)
    # so wrong textures at a similar brightness never score high.
    n_elems = float(tpl_h * tpl_w * 3)
    tpl_mean = float(np.mean(tpl_f))
    tpl_var = float(np.mean((tpl_f - tpl_mean) ** 2))
    if tpl_var <= 1.0:
        return rmse_sim

    img_sum_rgb = np.sum(img_f, axis=2)
    sum_int = np.pad(img_sum_rgb, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    win_sum = sum_int[tpl_h:, tpl_w:] - sum_int[:-tpl_h, tpl_w:] - sum_int[tpl_h:, :-tpl_w] + sum_int[:-tpl_h, :-tpl_w]
    win_mean = win_sum / n_elems
    win_var = np.maximum(0.0, (win_sq / n_elems) - (win_mean * win_mean))
    denom = np.sqrt(win_var * tpl_var) * n_elems
    numer = cross - (win_sum * tpl_mean)
    zncc = np.where(denom > 1e-9, numer / denom, 0.0)
    zncc = np.clip(zncc, 0.0, 1.0)
    return np.clip(rmse_sim * zncc, 0.0, 1.0)


class CoordinateFindTool(Tool):
    name: ClassVar[str] = "coordinate-find"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Locate pixel and normalized percent coordinates of a target color or template patch; returns JSON."
    )
    inputs: ClassVar[dict[str, str]] = {"image": "image/*", "template": "image/*"}
    license: ClassVar[str] = "MIT-CMU AND BSD-3-Clause"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "mode": {
                "type": "string",
                "enum": ["color", "template"],
                "description": "Search mode: 'color' matches RGB within tolerance; 'template' matches a patch image.",
            },
            "color": {"type": "string", "description": "Target color (hex or CSS name) for color mode."},
            "tolerance": {
                "type": "number",
                "minimum": 0,
                "maximum": 442,
                "default": 15.0,
                "description": "Max Euclidean RGB distance in color mode.",
            },
            "cluster": {
                "type": "boolean",
                "default": True,
                "description": "Group connected matching regions instead of collapsing into one bounding box.",
            },
            "min_area": {"type": "integer", "minimum": 1, "default": 1},
            "threshold": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.9,
                "description": "Minimum template similarity score in [0, 1] for template mode.",
            },
            "nms_iou": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.3},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
            "annotate": {
                "type": "boolean",
                "default": False,
                "description": "When true, also write an annotated PNG with boxes and crosshairs.",
            },
        },
    }

    def _infer_mode(self, inputs: dict[str, Path], params: dict[str, Any]) -> str:
        if "mode" in params:
            return str(params["mode"])
        if "template" in inputs and "color" not in params:
            return "template"
        return "color"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _check_input_file(inputs, "image", errors)
        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
            raise ToolInputError(errors)

        _reject_unknown_params(params, set(self.params_schema["properties"]), errors)

        mode = self._infer_mode(inputs, params)
        if mode not in ("color", "template"):
            errors.append({"path": "params.mode", "message": "must be 'color' or 'template'"})

        if mode == "color":
            if "color" not in params:
                errors.append({"path": "params.color", "message": "color is required when mode='color'"})
            else:
                try:
                    _parse_color(params["color"])
                except ValueError as exc:
                    errors.append({"path": "params.color", "message": str(exc)})
            tol = params.get("tolerance", 15.0)
            if not _is_number(tol) or not 0.0 <= float(tol) <= 442.0:
                errors.append({"path": "params.tolerance", "message": "must be number in 0..442"})
            min_area = params.get("min_area", 1)
            if not _is_int(min_area) or min_area < 1:
                errors.append({"path": "params.min_area", "message": "must be integer >= 1"})
            if "cluster" in params and not isinstance(params["cluster"], bool):
                errors.append({"path": "params.cluster", "message": "must be a boolean"})
        elif mode == "template":
            _check_input_file(inputs, "template", errors)
            thresh = params.get("threshold", 0.9)
            if not _is_number(thresh) or not 0.0 <= float(thresh) <= 1.0:
                errors.append({"path": "params.threshold", "message": "must be number in 0..1"})
            nms_iou = params.get("nms_iou", 0.3)
            if not _is_number(nms_iou) or not 0.0 <= float(nms_iou) <= 1.0:
                errors.append({"path": "params.nms_iou", "message": "must be number in 0..1"})

        max_matches = params.get("max_matches", 10)
        if not _is_int(max_matches) or not 1 <= max_matches <= 100:
            errors.append({"path": "params.max_matches", "message": "must be integer in 1..100"})
        if "annotate" in params and not isinstance(params["annotate"], bool):
            errors.append({"path": "params.annotate", "message": "must be a boolean"})

        if errors:
            raise ToolInputError(errors)

    def _format_match(
        self,
        cx: float,
        cy: float,
        bx: int,
        by: int,
        bw: int,
        bh: int,
        img_w: int,
        img_h: int,
        score: float,
        area: int,
    ) -> dict[str, Any]:
        return {
            "x": round(cx, 2),
            "y": round(cy, 2),
            "x_pct": round((cx / img_w) * 100.0, 4),
            "y_pct": round((cy / img_h) * 100.0, 4),
            "bbox": {"x": bx, "y": by, "width": bw, "height": bh},
            "bbox_pct": {
                "x": round((bx / img_w) * 100.0, 4),
                "y": round((by / img_h) * 100.0, 4),
                "width": round((bw / img_w) * 100.0, 4),
                "height": round((bh / img_h) * 100.0, 4),
            },
            "area": area,
            "score": round(score, 6),
        }

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        mode = self._infer_mode(inputs, params)
        img = _open_image(Path(inputs["image"]), "inputs.image")
        img_w, img_h = img.size
        img_rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
        max_matches = int(params.get("max_matches", 10))
        annotate = bool(params.get("annotate", False))

        matches: list[dict[str, Any]] = []
        if mode == "color":
            target_rgba = _parse_color(params["color"])
            target_rgb = np.array(target_rgba[:3], dtype=np.float32)
            tol = float(params.get("tolerance", 15.0))
            min_area = int(params.get("min_area", 1))
            cluster = bool(params.get("cluster", True))

            dist = np.linalg.norm(img_rgb.astype(np.float32) - target_rgb[None, None, :], axis=2)
            mask = dist <= tol
            if cluster:
                comps = _connected_components(mask, min_area=min_area)[:max_matches]
                for comp in comps:
                    bx = int(comp["min_x"])
                    by = int(comp["min_y"])
                    bw = int(comp["max_x"] - comp["min_x"] + 1)
                    bh = int(comp["max_y"] - comp["min_y"] + 1)
                    region_mask = mask[by : by + bh, bx : bx + bw]
                    mean_dist = float(dist[by : by + bh, bx : bx + bw][region_mask].mean())
                    score = max(0.0, 1.0 - mean_dist / 441.67295593)
                    matches.append(
                        self._format_match(
                            cx=float(comp["cx"]),
                            cy=float(comp["cy"]),
                            bx=bx,
                            by=by,
                            bw=bw,
                            bh=bh,
                            img_w=img_w,
                            img_h=img_h,
                            score=score,
                            area=int(comp["area"]),
                        )
                    )
            else:
                ys, xs = np.nonzero(mask)
                area = int(len(xs))
                if area >= min_area:
                    bx, by = int(xs.min()), int(ys.min())
                    bw, bh = int(xs.max() - bx + 1), int(ys.max() - by + 1)
                    mean_dist = float(dist[mask].mean())
                    score = max(0.0, 1.0 - mean_dist / 441.67295593)
                    matches.append(
                        self._format_match(
                            cx=float(xs.mean()),
                            cy=float(ys.mean()),
                            bx=bx,
                            by=by,
                            bw=bw,
                            bh=bh,
                            img_w=img_w,
                            img_h=img_h,
                            score=score,
                            area=area,
                        )
                    )
        else:
            tpl = _open_image(Path(inputs["template"]), "inputs.template")
            tpl_w, tpl_h = tpl.size
            if tpl_w > img_w or tpl_h > img_h:
                raise ToolInputError(
                    [{"path": "inputs.template", "message": "template dimensions cannot exceed source image"}]
                )
            tpl_rgb = np.asarray(tpl.convert("RGB"), dtype=np.uint8)
            threshold = float(params.get("threshold", 0.9))
            nms_iou = float(params.get("nms_iou", 0.3))

            sim = _template_similarity_map(img_rgb, tpl_rgb)
            cand_ys, cand_xs = np.nonzero(sim >= threshold)
            if len(cand_xs) > 0:
                scores = sim[cand_ys, cand_xs]
                order = np.argsort(-scores)
                kept_boxes: list[tuple[int, int, int, int]] = []
                for idx in order:
                    bx = int(cand_xs[idx])
                    by = int(cand_ys[idx])
                    box = (bx, by, tpl_w, tpl_h)
                    if any(_box_iou(box, prev) > nms_iou for prev in kept_boxes):
                        continue
                    kept_boxes.append(box)
                    matches.append(
                        self._format_match(
                            cx=bx + (tpl_w - 1) / 2.0,
                            cy=by + (tpl_h - 1) / 2.0,
                            bx=bx,
                            by=by,
                            bw=tpl_w,
                            bh=tpl_h,
                            img_w=img_w,
                            img_h=img_h,
                            score=float(scores[idx]),
                            area=tpl_w * tpl_h,
                        )
                    )
                    if len(matches) >= max_matches:
                        break

        files: list[Path] = []
        if annotate:
            overlay = img.copy()
            draw = ImageDraw.Draw(overlay)
            for match in matches:
                b = match["bbox"]
                draw.rectangle([b["x"], b["y"], b["x"] + b["width"] - 1, b["y"] + b["height"] - 1], outline="#ff2d55")
                cx_i, cy_i = round(match["x"]), round(match["y"])
                draw.line([(cx_i - 6, cy_i), (cx_i + 6, cy_i)], fill="#00ff88", width=2)
                draw.line([(cx_i, cy_i - 6), (cx_i, cy_i + 6)], fill="#00ff88", width=2)
            files.append(_save_image(overlay, out_dir, "coordinate_find_annotated", "png"))

        return ToolOutput(
            files=files,
            data={
                "mode": mode,
                "image_size": [img_w, img_h],
                "match_count": len(matches),
                "best": matches[0] if matches else None,
                "matches": matches,
            },
        )


def _bubble_tail_base(
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
    tx: float,
    ty: float,
    tail_width: float,
    radius: float,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Compute two tail base points attached cleanly along the bubble edge facing (tx, ty)."""
    cx = (bx0 + bx1) / 2.0
    cy = (by0 + by1) / 2.0
    dx = tx - cx
    dy = ty - cy
    half_w = max(1.0, (bx1 - bx0) / 2.0)
    half_h = max(1.0, (by1 - by0) / 2.0)
    half_tail = max(3.0, tail_width / 2.0)

    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        dy = 1.0

    # Determine which side of the rectangle the ray from center to (tx, ty) exits.
    scale_x = abs(dx) / half_w if abs(dx) > 1e-9 else 0.0
    scale_y = abs(dy) / half_h if abs(dy) > 1e-9 else 0.0
    inset = min(radius * 0.6 + half_tail, max(half_w, half_h) - 1.0)

    if scale_y >= scale_x:
        # Top or bottom edge.
        edge_y = by1 if dy >= 0 else by0
        t = half_h / abs(dy) if abs(dy) > 1e-9 else 1.0
        hit_x = cx + dx * t
        lo_x = min(cx, bx0 + inset)
        hi_x = max(cx, bx1 - inset)
        anchor_x = max(lo_x, min(hi_x, hit_x))
        base_half = min(half_tail, max(2.0, (bx1 - bx0) / 4.0))
        return ((anchor_x - base_half, edge_y), (anchor_x + base_half, edge_y))

    # Left or right edge.
    edge_x = bx1 if dx >= 0 else bx0
    t = half_w / abs(dx) if abs(dx) > 1e-9 else 1.0
    hit_y = cy + dy * t
    lo_y = min(cy, by0 + inset)
    hi_y = max(cy, by1 - inset)
    anchor_y = max(lo_y, min(hi_y, hit_y))
    base_half = min(half_tail, max(2.0, (by1 - by0) / 4.0))
    return ((edge_x, anchor_y - base_half), (edge_x, anchor_y + base_half))


class SpeechBubbleTool(Tool):
    name: ClassVar[str] = "speech-bubble"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Draw a speech or thought bubble with tail pointing at (x, y) and auto-wrapped text using the bundled font."
    )
    inputs: ClassVar[dict[str, str]] = {"image": "image/*"}
    license: ClassVar[str] = "MIT-CMU AND BSD-3-Clause AND Bitstream-Vera"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["text", "x", "y"],
        "properties": {
            "text": {"type": "string", "minLength": 1, "maxLength": 2000},
            "x": {"type": "number", "description": "Tail target X (pixels or percent based on coords)."},
            "y": {"type": "number", "description": "Tail target Y (pixels or percent based on coords)."},
            "coords": {"type": "string", "enum": ["px", "pct"], "default": "px"},
            "bubble_x": {"type": "number", "description": "Optional bubble center X."},
            "bubble_y": {"type": "number", "description": "Optional bubble center Y."},
            "max_width": {"type": "integer", "minimum": 60, "maximum": MAX_CANVAS_DIM},
            "font_size": {"type": "integer", "minimum": 8, "maximum": 256, "default": 28},
            "padding": {"type": "integer", "minimum": 4, "maximum": 128, "default": 18},
            "radius": {"type": "integer", "minimum": 0, "maximum": 128, "default": 20},
            "fill_color": {"type": "string", "default": "#ffffff"},
            "stroke_color": {"type": "string", "default": "#111111"},
            "stroke_width": {"type": "integer", "minimum": 0, "maximum": 32, "default": 3},
            "text_color": {"type": "string", "default": "#111111"},
            "tail_width": {"type": "integer", "minimum": 6, "maximum": 120, "default": 26},
            "style": {"type": "string", "enum": ["speech", "thought"], "default": "speech"},
            "canvas_width": {"type": "integer", "minimum": 64, "maximum": MAX_CANVAS_DIM},
            "canvas_height": {"type": "integer", "minimum": 64, "maximum": MAX_CANVAS_DIM},
            "format": {"type": "string", "enum": list(OUTPUT_FORMATS), "default": "png"},
        },
    }

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
            raise ToolInputError(errors)

        _reject_unknown_params(params, set(self.params_schema["properties"]), errors)

        has_image = "image" in inputs and inputs["image"] is not None
        if has_image:
            _check_input_file(inputs, "image", errors)
        else:
            cw = params.get("canvas_width")
            ch = params.get("canvas_height")
            if cw is None or ch is None:
                errors.append(
                    {
                        "path": "inputs.image",
                        "message": "provide either inputs.image or both canvas_width and canvas_height",
                    }
                )
            for name, val in (("canvas_width", cw), ("canvas_height", ch)):
                if val is not None and (not _is_int(val) or not 64 <= val <= MAX_CANVAS_DIM):
                    errors.append({"path": f"params.{name}", "message": f"must be integer in 64..{MAX_CANVAS_DIM}"})

        text = params.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            errors.append({"path": "params.text", "message": "must be a non-empty string up to 2000 characters"})

        coords = params.get("coords", "px")
        if coords not in ("px", "pct"):
            errors.append({"path": "params.coords", "message": "must be 'px' or 'pct'"})

        for coord in ("x", "y"):
            val = params.get(coord)
            if not _is_number(val):
                errors.append({"path": f"params.{coord}", "message": "must be a finite number"})
            elif coords == "pct" and not 0.0 <= float(val) <= 100.0:
                errors.append({"path": f"params.{coord}", "message": "percent coordinate must be in 0..100"})

        for opt_coord in ("bubble_x", "bubble_y"):
            if opt_coord in params and not _is_number(params[opt_coord]):
                errors.append({"path": f"params.{opt_coord}", "message": "must be a finite number"})

        int_bounds = {
            "max_width": (60, MAX_CANVAS_DIM),
            "font_size": (8, 256),
            "padding": (4, 128),
            "radius": (0, 128),
            "stroke_width": (0, 32),
            "tail_width": (6, 120),
        }
        for name, (lo, hi) in int_bounds.items():
            if name in params and (not _is_int(params[name]) or not lo <= params[name] <= hi):
                errors.append({"path": f"params.{name}", "message": f"must be integer in {lo}..{hi}"})

        for color_name in ("fill_color", "stroke_color", "text_color"):
            if color_name in params:
                try:
                    _parse_color(params[color_name])
                except ValueError as exc:
                    errors.append({"path": f"params.{color_name}", "message": str(exc)})

        style = params.get("style", "speech")
        if style not in ("speech", "thought"):
            errors.append({"path": "params.style", "message": "must be 'speech' or 'thought'"})

        fmt = params.get("format", "png")
        if fmt not in OUTPUT_FORMATS:
            errors.append({"path": "params.format", "message": f"must be one of: {', '.join(OUTPUT_FORMATS)}"})

        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        if "image" in inputs and inputs["image"] is not None:
            base = _open_image(Path(inputs["image"]), "inputs.image")
        else:
            base = Image.new("RGBA", (int(params["canvas_width"]), int(params["canvas_height"])), (0, 0, 0, 0))

        img_w, img_h = base.size
        coords = str(params.get("coords", "px"))
        tx = float(params["x"]) * (img_w / 100.0) if coords == "pct" else float(params["x"])
        ty = float(params["y"]) * (img_h / 100.0) if coords == "pct" else float(params["y"])

        font_size = int(params.get("font_size", 28))
        padding = int(params.get("padding", 18))
        radius = int(params.get("radius", 20))
        stroke_width = int(params.get("stroke_width", 3))
        tail_width = int(params.get("tail_width", 26))
        style = str(params.get("style", "speech"))
        fmt = str(params.get("format", "png"))

        fill_rgba = _parse_color(params.get("fill_color", "#ffffff"))
        stroke_rgba = _parse_color(params.get("stroke_color", "#111111"))
        text_rgba = _parse_color(params.get("text_color", "#111111"))

        default_max_w = max(60, min(int(img_w * 0.65), 600))
        max_width = int(params.get("max_width", default_max_w))
        max_text_w = max(20, max_width - 2 * padding)

        font = _load_bundled_font(font_size)
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        lines = _wrap_text(str(params["text"]), font, max_text_w, probe)

        line_h = max(font_size + 4, int(round(font_size * 1.25)))
        text_w = max((math.ceil(probe.textlength(line, font=font)) for line in lines), default=font_size)
        text_h = line_h * len(lines)
        bubble_w = max(padding * 2 + text_w, radius * 2 + 8)
        bubble_h = max(padding * 2 + text_h, radius * 2 + 8)

        margin = max(8, stroke_width + 4)
        tail_gap = max(24.0, min(60.0, img_h * 0.08))

        if "bubble_x" in params:
            bcx = float(params["bubble_x"]) * (img_w / 100.0) if coords == "pct" else float(params["bubble_x"])
        else:
            bcx = max(margin + bubble_w / 2.0, min(img_w - margin - bubble_w / 2.0, tx))

        if "bubble_y" in params:
            bcy = float(params["bubble_y"]) * (img_h / 100.0) if coords == "pct" else float(params["bubble_y"])
        else:
            above_y = ty - tail_gap - bubble_h / 2.0
            below_y = ty + tail_gap + bubble_h / 2.0
            if above_y - bubble_h / 2.0 >= margin:
                bcy = above_y
            elif below_y + bubble_h / 2.0 <= img_h - margin:
                bcy = below_y
            else:
                bcy = max(margin + bubble_h / 2.0, min(img_h - margin - bubble_h / 2.0, above_y))

        bx0 = round(bcx - bubble_w / 2.0)
        by0 = round(bcy - bubble_h / 2.0)
        bx1 = bx0 + bubble_w
        by1 = by0 + bubble_h
        clamped_radius = min(radius, bubble_w // 2, bubble_h // 2)

        overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        if style == "speech":
            p1, p2 = _bubble_tail_base(bx0, by0, bx1, by1, tx, ty, tail_width, clamped_radius)
            # Draw combined silhouette in stroke color, then paint interior fill so the tail has no seam.
            if stroke_width > 0:
                draw.rounded_rectangle(
                    [bx0, by0, bx1, by1],
                    radius=clamped_radius,
                    fill=fill_rgba,
                    outline=stroke_rgba,
                    width=stroke_width,
                )
                draw.polygon([p1, p2, (tx, ty)], fill=fill_rgba)
                draw.line([p1, (tx, ty), p2], fill=stroke_rgba, width=stroke_width, joint="curve")
                # Cover the bubble outline along the tail base seamlessly with fill color.
                inset_box = [
                    bx0 + stroke_width,
                    by0 + stroke_width,
                    bx1 - stroke_width,
                    by1 - stroke_width,
                ]
                if inset_box[2] > inset_box[0] and inset_box[3] > inset_box[1]:
                    draw.rounded_rectangle(
                        inset_box,
                        radius=max(0, clamped_radius - stroke_width),
                        fill=fill_rgba,
                    )
                # Re-fill inner tail triangle slightly pulled toward center so base blends cleanly.
                mid_x = (p1[0] + p2[0]) / 2.0
                mid_y = (p1[1] + p2[1]) / 2.0
                cx = (bx0 + bx1) / 2.0
                cy = (by0 + by1) / 2.0
                vx, vy = cx - mid_x, cy - mid_y
                vlen = math.hypot(vx, vy) or 1.0
                shift = stroke_width * 1.2
                q1 = (p1[0] + vx / vlen * shift, p1[1] + vy / vlen * shift)
                q2 = (p2[0] + vx / vlen * shift, p2[1] + vy / vlen * shift)
                draw.polygon([q1, q2, (tx, ty)], fill=fill_rgba)
                draw.line([p1, (tx, ty), p2], fill=stroke_rgba, width=stroke_width, joint="curve")
            else:
                draw.rounded_rectangle([bx0, by0, bx1, by1], radius=clamped_radius, fill=fill_rgba)
                draw.polygon([p1, p2, (tx, ty)], fill=fill_rgba)
        else:
            # Thought bubble: rounded cloud body + 3 diminishing circles toward target (tx, ty).
            draw.rounded_rectangle(
                [bx0, by0, bx1, by1],
                radius=clamped_radius,
                fill=fill_rgba,
                outline=stroke_rgba if stroke_width > 0 else None,
                width=stroke_width,
            )
            p1, p2 = _bubble_tail_base(bx0, by0, bx1, by1, tx, ty, tail_width, clamped_radius)
            start_x = (p1[0] + p2[0]) / 2.0
            start_y = (p1[1] + p2[1]) / 2.0
            for frac, rad in ((0.28, max(5, tail_width * 0.36)), (0.58, max(4, tail_width * 0.24)), (0.86, 4.0)):
                dot_x = start_x + (tx - start_x) * frac
                dot_y = start_y + (ty - start_y) * frac
                draw.ellipse(
                    [dot_x - rad, dot_y - rad, dot_x + rad, dot_y + rad],
                    fill=fill_rgba,
                    outline=stroke_rgba if stroke_width > 0 else None,
                    width=max(1, stroke_width - 1) if stroke_width > 0 else 0,
                )

        # Render wrapped lines centered vertically & horizontally inside bubble.
        start_text_y = by0 + (bubble_h - text_h) / 2.0 + line_h / 2.0
        center_x = (bx0 + bx1) / 2.0
        for idx, line in enumerate(lines):
            draw.text(
                (center_x, start_text_y + idx * line_h),
                line,
                font=font,
                fill=text_rgba,
                anchor="mm",
            )

        out_img = Image.alpha_composite(base, overlay)
        out_path = _save_image(out_img, out_dir, "speech_bubble", fmt)
        return ToolOutput(
            files=[out_path],
            data={
                "target": [round(tx, 2), round(ty, 2)],
                "bubble_box": [bx0, by0, bx1, by1],
                "lines": lines,
                "font": BUNDLED_FONT_PATH.name,
                "font_size": font_size,
                "style": style,
                "output_size": [img_w, img_h],
                "format": fmt,
            },
        )


def _resolve_board_inputs(inputs: dict[str, Any]) -> list[Path]:
    """Accept multiple keyed image inputs, a list of paths under 'images', or a directory of images."""
    if not inputs:
        return []
    if "images" in inputs:
        val = inputs["images"]
        if isinstance(val, (list, tuple)):
            return [Path(p) for p in val]
        p = Path(val)
        if p.is_dir():
            return sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS)
        return [p]
    paths: list[Path] = []
    for val in inputs.values():
        if isinstance(val, (list, tuple)):
            paths.extend(Path(p) for p in val)
        else:
            p = Path(val)
            if p.is_dir():
                paths.extend(sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS))
            else:
                paths.append(p)
    return paths


def _apply_rounded_corners(img: Image.Image, radius: int) -> Image.Image:
    if radius <= 0:
        return img
    rgba = img.convert("RGBA")
    mask = Image.new("L", rgba.size, 0)
    draw = ImageDraw.Draw(mask)
    r = min(radius, rgba.width // 2, rgba.height // 2)
    draw.rounded_rectangle([0, 0, rgba.width - 1, rgba.height - 1], radius=r, fill=255)
    existing_alpha = rgba.getchannel("A")
    combined = Image.fromarray(np.minimum(np.asarray(existing_alpha), np.asarray(mask)), mode="L")
    rgba.putalpha(combined)
    return rgba


class ImageBoardTool(Tool):
    name: ClassVar[str] = "image-board"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Compose N images into a grid moodboard with configurable columns, gutters, padding, and captions."
    )
    inputs: ClassVar[dict[str, str]] = {"images": "image/*"}
    license: ClassVar[str] = "MIT-CMU AND BSD-3-Clause AND Bitstream-Vera"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "columns": {"type": "integer", "minimum": 1, "maximum": 20},
            "tile_width": {"type": "integer", "minimum": 32, "maximum": 4096, "default": 400},
            "tile_height": {"type": "integer", "minimum": 32, "maximum": 4096, "default": 400},
            "gutter": {"type": "integer", "minimum": 0, "maximum": 256, "default": 16},
            "padding": {"type": "integer", "minimum": 0, "maximum": 256, "default": 24},
            "background": {"type": "string", "default": "#18181b"},
            "tile_background": {"type": "string", "default": "#27272a"},
            "fit": {"type": "string", "enum": ["cover", "contain"], "default": "cover"},
            "captions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional per-image captions matching input order.",
            },
            "title": {"type": "string", "maxLength": 200, "description": "Optional header title for the board."},
            "caption_color": {"type": "string", "default": "#f4f4f5"},
            "font_size": {"type": "integer", "minimum": 8, "maximum": 128, "default": 20},
            "radius": {"type": "integer", "minimum": 0, "maximum": 128, "default": 0},
            "format": {"type": "string", "enum": list(OUTPUT_FORMATS), "default": "png"},
        },
    }

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        paths = _resolve_board_inputs(inputs)
        if not paths:
            errors.append({"path": "inputs.images", "message": "at least one input image is required"})
        else:
            for idx, p in enumerate(paths):
                if not p.is_file():
                    errors.append({"path": f"inputs.images[{idx}]", "message": f"file not found: {p}"})

        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
            raise ToolInputError(errors)

        _reject_unknown_params(params, set(self.params_schema["properties"]), errors)

        int_bounds = {
            "columns": (1, 20),
            "tile_width": (32, 4096),
            "tile_height": (32, 4096),
            "gutter": (0, 256),
            "padding": (0, 256),
            "font_size": (8, 128),
            "radius": (0, 128),
        }
        for name, (lo, hi) in int_bounds.items():
            if name in params and (not _is_int(params[name]) or not lo <= params[name] <= hi):
                errors.append({"path": f"params.{name}", "message": f"must be integer in {lo}..{hi}"})

        fit = params.get("fit", "cover")
        if fit not in ("cover", "contain"):
            errors.append({"path": "params.fit", "message": "must be 'cover' or 'contain'"})

        for cname in ("background", "tile_background", "caption_color"):
            if cname in params:
                try:
                    _parse_color(params[cname])
                except ValueError as exc:
                    errors.append({"path": f"params.{cname}", "message": str(exc)})

        if "captions" in params:
            captions = params["captions"]
            if not isinstance(captions, list) or not all(isinstance(c, str) for c in captions):
                errors.append({"path": "params.captions", "message": "must be a list of strings"})

        if "title" in params:
            title = params["title"]
            if not isinstance(title, str) or len(title) > 200:
                errors.append({"path": "params.title", "message": "must be a string up to 200 characters"})

        fmt = params.get("format", "png")
        if fmt not in OUTPUT_FORMATS:
            errors.append({"path": "params.format", "message": f"must be one of: {', '.join(OUTPUT_FORMATS)}"})

        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        paths = _resolve_board_inputs(inputs)
        n = len(paths)

        tile_w = int(params.get("tile_width", 400))
        tile_h = int(params.get("tile_height", 400))
        gutter = int(params.get("gutter", 16))
        padding = int(params.get("padding", 24))
        fit = str(params.get("fit", "cover"))
        radius = int(params.get("radius", 0))
        font_size = int(params.get("font_size", 20))
        fmt = str(params.get("format", "png"))

        bg_rgba = _parse_color(params.get("background", "#18181b"))
        tile_bg_rgba = _parse_color(params.get("tile_background", "#27272a"))
        caption_rgba = _parse_color(params.get("caption_color", "#f4f4f5"))

        cols = int(params["columns"]) if "columns" in params else min(4, math.ceil(math.sqrt(n)))
        cols = min(cols, n)
        rows = math.ceil(n / cols)

        raw_captions = list(params.get("captions", []))
        resolved_captions = [raw_captions[i].strip() if i < len(raw_captions) else "" for i in range(n)]
        title = str(params.get("title", "")).strip()

        font = _load_bundled_font(font_size)
        title_font = _load_bundled_font(int(round(font_size * 1.4)))
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))

        caption_gap = max(6, font_size // 3)
        caption_line_h = max(font_size + 4, int(round(font_size * 1.25)))
        wrapped_captions = [_wrap_text(c, font, max(20, tile_w - 8), probe) if c else [] for c in resolved_captions]

        row_caption_heights: list[int] = []
        for r in range(rows):
            row_slice = wrapped_captions[r * cols : (r + 1) * cols]
            max_lines = max((len(lines) for lines in row_slice), default=0)
            row_caption_heights.append(caption_gap + max_lines * caption_line_h if max_lines > 0 else 0)

        board_w = padding * 2 + cols * tile_w + max(0, cols - 1) * gutter
        title_lines = _wrap_text(title, title_font, max(40, board_w - 2 * padding), probe) if title else []
        title_line_h = max(int(round(font_size * 1.4)) + 6, int(round(font_size * 1.75)))
        title_block_h = (len(title_lines) * title_line_h + gutter) if title_lines else 0

        grid_h = sum(tile_h + ch for ch in row_caption_heights) + max(0, rows - 1) * gutter
        board_h = padding * 2 + title_block_h + grid_h

        if board_w > MAX_CANVAS_DIM or board_h > MAX_CANVAS_DIM:
            raise ToolInputError(
                [
                    {
                        "path": "params",
                        "message": (f"computed board size {board_w}x{board_h} exceeds max dimension {MAX_CANVAS_DIM}"),
                    }
                ]
            )

        board = Image.new("RGBA", (board_w, board_h), bg_rgba)
        draw = ImageDraw.Draw(board)

        y_cursor = padding
        if title_lines:
            for line in title_lines:
                draw.text((padding, y_cursor), line, font=title_font, fill=caption_rgba)
                y_cursor += title_line_h
            y_cursor += gutter

        for r in range(rows):
            for c in range(cols):
                idx = r * cols + c
                if idx >= n:
                    break
                src = _open_image(paths[idx], f"inputs.images[{idx}]")
                if fit == "cover":
                    tile = ImageOps.fit(src, (tile_w, tile_h), method=Image.Resampling.LANCZOS)
                else:
                    tile = Image.new("RGBA", (tile_w, tile_h), tile_bg_rgba)
                    contained = ImageOps.contain(src, (tile_w, tile_h), method=Image.Resampling.LANCZOS)
                    ox = (tile_w - contained.width) // 2
                    oy = (tile_h - contained.height) // 2
                    tile.alpha_composite(contained, (ox, oy))
                if radius > 0:
                    tile = _apply_rounded_corners(tile, radius)

                x0 = padding + c * (tile_w + gutter)
                board.alpha_composite(tile, (x0, y_cursor))

                cap_lines = wrapped_captions[idx]
                if cap_lines:
                    cap_y = y_cursor + tile_h + caption_gap
                    for line_idx, line in enumerate(cap_lines):
                        draw.text(
                            (x0 + tile_w / 2.0, cap_y + line_idx * caption_line_h),
                            line,
                            font=font,
                            fill=caption_rgba,
                            anchor="ma",
                        )
            y_cursor += tile_h + row_caption_heights[r] + gutter

        out_path = _save_image(board, out_dir, "image_board", fmt, jpeg_bg=bg_rgba)
        return ToolOutput(
            files=[out_path],
            data={
                "count": n,
                "columns": cols,
                "rows": rows,
                "tile_size": [tile_w, tile_h],
                "gutter": gutter,
                "padding": padding,
                "output_size": [board_w, board_h],
                "captions": resolved_captions,
                "title": title or None,
                "format": fmt,
            },
        )
