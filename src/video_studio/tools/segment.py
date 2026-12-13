"""Segmentation & background-removal media tools.

Tools implemented:
- ``bg-remove-image``: Single-image background removal to transparent PNG/WebP or solid color.
- ``bg-remove-product``: E-commerce product cutout with tight crop, optional drop/contact shadow,
  square framing, and white/transparent/custom background.
- ``bg-remove-video``: Per-frame video matting with motion-adaptive temporal smoothing; outputs
  ProRes 4444 (``.mov``), WebM VP9 alpha (``.webm``), or H.264 composite on a solid color or
  background image.
- ``video-mask``: Promptable object segmentation & tracking across video frames via SAM 2
  (click points and/or bounding-box prompts); outputs a mask video and per-frame tracking JSON.
- ``text-behind-subject``: Renders a text and/or graphic layer sandwiched between the original
  background and the segmented foreground subject for both images and videos.

Backends:
- Hosted (default): ``fal`` (fal.ai queue API via ``FalClient``) and ``replicate`` (Replicate
  Predictions API via ``ReplicateClient``), chosen from server config or the ``backend`` param.
- Local (optional extra ``segment``): ``rembg`` (MIT) with commercially licensed ONNX weights only
  (BiRefNet MIT, U2-Net Apache-2.0) and optional local ``sam2`` (Apache-2.0).

Model license policy:
- Only commercially licensed model weights are permitted (BiRefNet MIT, SAM 2 Apache-2.0,
  U2-Net Apache-2.0). Non-commercial weights (e.g. BRIA RMBG-2.0) are explicitly refused.
"""

from __future__ import annotations

import base64
import importlib
import importlib.util
import json
import math
import mimetypes
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from video_studio.config import Settings, get_settings
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError
from video_studio.providers.fal import MAX_IMAGE_BYTES, MAX_VIDEO_BYTES, FalClient
from video_studio.providers.replicate import ReplicateClient, output_urls
from video_studio.render import RenderError
from video_studio.render import _ffmpeg as render_ffmpeg
from video_studio.render import probe as render_probe
from video_studio.tools.base import Tool, ToolInputError, ToolOutput

FFMPEG_TIMEOUT_S = 600

# Verified commercially licensed models only (checked on upstream model cards).
# BiRefNet (ZhengPeng7/BiRefNet): MIT License (code + weights).
# U2-Net (xuebinqin/U-2-Net): Apache-2.0 License; rembg wrapper (danielgatis/rembg): MIT License.
# SAM 2 (facebook/sam2): Apache-2.0 License (code + checkpoints).
COMMERCIAL_MATTING_MODELS: dict[str, dict[str, str]] = {
    "birefnet-general": {
        "spdx": "MIT",
        "fal_endpoint": "fal-ai/birefnet/v2",
        "fal_model": "General Use (Heavy)",
        "replicate_model": "men1scus/birefnet",
        "rembg_model": "birefnet-general",
    },
    "birefnet-general-lite": {
        "spdx": "MIT",
        "fal_endpoint": "fal-ai/birefnet/v2",
        "fal_model": "General Use (Light)",
        "replicate_model": "men1scus/birefnet",
        "rembg_model": "birefnet-general-lite",
    },
    "birefnet-portrait": {
        "spdx": "MIT",
        "fal_endpoint": "fal-ai/birefnet/v2",
        "fal_model": "Portrait",
        "replicate_model": "men1scus/birefnet",
        "rembg_model": "birefnet-portrait",
    },
    "u2net": {
        "spdx": "Apache-2.0",
        "fal_endpoint": "fal-ai/birefnet/v2",
        "fal_model": "General Use (Light)",
        "replicate_model": "men1scus/birefnet",
        "rembg_model": "u2net",
    },
    "u2netp": {
        "spdx": "Apache-2.0",
        "fal_endpoint": "fal-ai/birefnet/v2",
        "fal_model": "General Use (Light)",
        "replicate_model": "men1scus/birefnet",
        "rembg_model": "u2netp",
    },
}

FAL_SAM2_VIDEO_ENDPOINT = "fal-ai/sam2/video"
REPLICATE_SAM2_VIDEO_MODEL = "meta/sam-2-video"
SAM2_LICENSE = "Apache-2.0"

FORBIDDEN_NONCOMMERCIAL_PATTERNS = (
    "bria",
    "rmbg",
    "depth-anything-v2-base",
    "depth-anything-v2-large",
    "openpose",
    "insightface",
    "xtts",
)

HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"})

_SYSTEM_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


# ---------------------------------------------------------------------------
# Provider factories (indirection lets tests stub HTTP cleanly)
# ---------------------------------------------------------------------------


def _current_settings() -> Settings:
    return get_settings()


def _fal_client(api_key: str) -> FalClient:
    return FalClient(api_key)


def _replicate_client(api_token: str, timeout_s: float = 300.0) -> ReplicateClient:
    return ReplicateClient(api_token, timeout_s=timeout_s)


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _resolve_backend(backend: str, *, need_sam2: bool = False) -> tuple[str | None, str]:
    """Select an available backend ("fal", "replicate", or "local") or explain why none is ready."""
    settings = _current_settings()
    fal_ready = bool(settings.fal_api_key.strip())
    rep_ready = bool(settings.replicate_api_token.strip())
    local_mod = "sam2" if need_sam2 else "rembg"
    local_ready = _has_module(local_mod)

    if backend == "fal":
        return ("fal", "") if fal_ready else (None, "fal backend requires VS_FAL_API_KEY")
    if backend == "replicate":
        return ("replicate", "") if rep_ready else (None, "replicate backend requires VS_REPLICATE_API_TOKEN")
    if backend == "local":
        if local_ready:
            return "local", ""
        if need_sam2:
            return None, "local SAM 2 backend requires the optional `sam2` package (Apache-2.0)"
        return None, "local segmentation backend requires the optional extra: uv sync --extra segment"

    # backend == "auto": prefer hosted provider configured in settings, then other hosted key, then local.
    if settings.media_provider == "fal" and fal_ready:
        return "fal", ""
    if rep_ready:
        return "replicate", ""
    if fal_ready:
        return "fal", ""
    if local_ready:
        return "local", ""
    return (
        None,
        "no segmentation backend available: set VS_FAL_API_KEY or VS_REPLICATE_API_TOKEN, "
        f"or install the optional local `{local_mod}` backend",
    )


def _check_ffmpeg() -> tuple[bool, str]:
    missing: list[str] = []
    try:
        render_ffmpeg()
    except RenderError:
        missing.append("ffmpeg")
    if shutil.which("ffprobe") is None:
        missing.append("ffprobe")
    if missing:
        return False, f"missing required media binaries: {', '.join(missing)}"
    return True, ""


# ---------------------------------------------------------------------------
# Schema & input validation helpers
# ---------------------------------------------------------------------------


def _validate_value(value: Any, schema: dict[str, Any], path: str, errors: list[dict[str, str]]) -> None:
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if value is None:
            if "null" not in types:
                errors.append({"path": path, "message": f"must not be null (expected {expected})"})
            return
        type_ok = False
        for t in types:
            if t == "string" and isinstance(value, str):
                type_ok = True
            elif t == "boolean" and isinstance(value, bool):
                type_ok = True
            elif t == "integer" and isinstance(value, int) and not isinstance(value, bool):
                type_ok = True
            elif t == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                type_ok = True
            elif t == "array" and isinstance(value, list):
                type_ok = True
            elif t == "object" and isinstance(value, dict):
                type_ok = True
        if not type_ok:
            errors.append({"path": path, "message": f"expected type {expected}, got {type(value).__name__}"})
            return

    if value is None:
        return

    if "enum" in schema and value not in schema["enum"]:
        errors.append({"path": path, "message": f"must be one of {schema['enum']}"})

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append({"path": path, "message": f"length must be >= {schema['minLength']}"})
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append({"path": path, "message": f"length must be <= {schema['maxLength']}"})
        if "pattern" in schema and not re.match(schema["pattern"], value):
            errors.append({"path": path, "message": f"does not match pattern {schema['pattern']}"})

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isnan(value) or math.isinf(value):
            errors.append({"path": path, "message": "must be a finite number"})
            return
        if "minimum" in schema and value < schema["minimum"]:
            errors.append({"path": path, "message": f"must be >= {schema['minimum']}"})
        if "maximum" in schema and value > schema["maximum"]:
            errors.append({"path": path, "message": f"must be <= {schema['maximum']}"})

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append({"path": path, "message": f"must contain at least {schema['minItems']} item(s)"})
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append({"path": path, "message": f"must contain at most {schema['maxItems']} item(s)"})
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                _validate_value(item, item_schema, f"{path}[{idx}]", errors)

    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errors.append({"path": f"{path}.{req}", "message": "is required"})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append({"path": f"{path}.{key}", "message": "unknown parameter"})
        for key, prop_schema in props.items():
            if key in value:
                _validate_value(value[key], prop_schema, f"{path}.{key}", errors)


def _validate_params(params: dict[str, Any], schema: dict[str, Any]) -> list[dict[str, str]]:
    if not isinstance(params, dict):
        return [{"path": "params", "message": "params must be a JSON object"}]
    errors: list[dict[str, str]] = []
    _validate_value(params, schema, "params", errors)
    model = params.get("model")
    if isinstance(model, str):
        low = model.lower()
        if any(pat in low for pat in FORBIDDEN_NONCOMMERCIAL_PATTERNS):
            errors.append(
                {
                    "path": "params.model",
                    "message": f"model {model!r} uses non-commercial weights and is forbidden",
                }
            )
    return errors


def _require_file_input(
    inputs: dict[str, Path], key: str, errors: list[dict[str, str]], *, optional: bool = False
) -> Path | None:
    if key not in inputs or inputs[key] is None:
        if not optional:
            errors.append({"path": f"inputs.{key}", "message": f"missing required input {key!r}"})
        return None
    path = Path(inputs[key])
    if not path.is_file():
        errors.append({"path": f"inputs.{key}", "message": f"file does not exist: {path}"})
        return None
    return path


def _parse_hex_rgba(color: str) -> tuple[int, int, int, int]:
    if not HEX_COLOR_RE.match(color):
        raise ToolInputError([{"path": "color", "message": f"invalid hex color: {color!r}"}])
    hex_part = color[1:]
    r = int(hex_part[0:2], 16)
    g = int(hex_part[2:4], 16)
    b = int(hex_part[4:6], 16)
    a = int(hex_part[6:8], 16) if len(hex_part) == 8 else 255
    return (r, g, b, a)


def _file_to_data_uri(path: Path, default_mime: str) -> str:
    mime, _ = mimetypes.guess_type(path.name)
    content_type = mime or default_mime
    raw = path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{content_type};base64,{b64}"


# ---------------------------------------------------------------------------
# FFmpeg / FFprobe helpers
# ---------------------------------------------------------------------------


def _run_cmd(cmd: list[str], timeout_s: int = FFMPEG_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    try:
        proc = run_bounded(cmd, timeout=timeout_s, text=True)
    except OutputLimitExceeded as exc:
        raise RuntimeError(f"command output exceeded limit: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd[:6])}...\n{proc.stderr.strip()}")
    return proc


def _parse_rate(rate_str: str | None) -> float:
    if not rate_str or rate_str == "0/0":
        return 30.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f > 0 else 30.0
    return float(rate_str)


def _probe_video(path: Path) -> dict[str, Any]:
    info = render_probe(path)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError(f"no video stream found in {path}")
    fps = _parse_rate(video.get("avg_frame_rate") or video.get("r_frame_rate"))
    duration_raw = video.get("duration") or info.get("format", {}).get("duration") or "0"
    return {
        "width": int(video["width"]),
        "height": int(video["height"]),
        "fps": fps,
        "duration_s": float(duration_raw),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "pix_fmt": video.get("pix_fmt", ""),
    }


def _extract_video_frames(video_path: Path, frames_dir: Path, *, max_frames: int = 1800) -> list[Path]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(frames_dir / "frame_%06d.png")
    _run_cmd(
        [
            render_ffmpeg(),
            "-y",
            "-v",
            "error",
            "-i",
            str(video_path),
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(max_frames),
            pattern,
        ]
    )
    frames = sorted(frames_dir.glob("frame_*.png"))
    if not frames:
        raise RuntimeError(f"ffmpeg extracted 0 frames from {video_path}")
    return frames


def _encode_frames_to_video(
    frames_dir: Path,
    out_path: Path,
    *,
    fps: float,
    output_mode: str,
    audio_source: Path | None = None,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        render_ffmpeg(),
        "-y",
        "-v",
        "error",
        "-framerate",
        f"{fps:.6f}",
        "-i",
        str(frames_dir / "frame_%06d.png"),
    ]
    if audio_source is not None:
        cmd.extend(["-i", str(audio_source), "-map", "0:v:0", "-map", "1:a:0?"])
    else:
        cmd.extend(["-map", "0:v:0"])

    if output_mode == "prores4444":
        cmd.extend(["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"])
        if audio_source is not None:
            cmd.extend(["-c:a", "pcm_s16le", "-shortest"])
    elif output_mode == "webm_alpha":
        cmd.extend(
            [
                "-c:v",
                "libvpx-vp9",
                "-pix_fmt",
                "yuva420p",
                "-auto-alt-ref",
                "0",
                "-b:v",
                "0",
                "-crf",
                "30",
            ]
        )
        if audio_source is not None:
            cmd.extend(["-c:a", "libopus", "-shortest"])
    else:
        # H.264 MP4 (composite_color, composite_image, text_behind, or mask)
        cmd.extend(
            [
                "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
            ]
        )
        if audio_source is not None:
            cmd.extend(["-c:a", "aac", "-shortest"])

    cmd.append(str(out_path))
    _run_cmd(cmd)
    return out_path


# ---------------------------------------------------------------------------
# Segmentation backend execution (fal / replicate / local rembg / SAM 2)
# ---------------------------------------------------------------------------


def _segment_image_rgba(
    image_path: Path,
    *,
    backend: str,
    model: str,
    work_dir: Path,
) -> tuple[Image.Image, str, str]:
    """Run image background removal and return ``(rgba_image, resolved_backend, model_license)``."""
    resolved, reason = _resolve_backend(backend, need_sam2=False)
    if resolved is None:
        raise ProviderError(reason, retryable=False)

    meta = COMMERCIAL_MATTING_MODELS[model]
    with Image.open(image_path) as src:
        orig_size = src.size

    if resolved == "fal":
        settings = _current_settings()
        payload = {
            "image_url": _file_to_data_uri(image_path, "image/png"),
            "model": meta["fal_model"],
            "output_format": "png",
            "refine_foreground": True,
        }
        with _fal_client(settings.fal_api_key) as client:
            result = client.run(meta["fal_endpoint"], payload)
            img_obj = result.get("image") if isinstance(result, dict) else None
            if not isinstance(img_obj, dict):
                imgs = result.get("images") if isinstance(result, dict) else None
                img_obj = imgs[0] if isinstance(imgs, list) and imgs else None
            url = img_obj.get("url") if isinstance(img_obj, dict) else None
            if not isinstance(url, str):
                raise ProviderError("fal segmentation response missing image url", retryable=False)
            dest = work_dir / f"fal_cutout_{image_path.stem}.png"
            client.download(url, dest, MAX_IMAGE_BYTES)
        with Image.open(dest) as cut:
            rgba = cut.convert("RGBA")

    elif resolved == "replicate":
        settings = _current_settings()
        payload = {"image": _file_to_data_uri(image_path, "image/png")}
        with _replicate_client(settings.replicate_api_token, timeout_s=settings.replicate_timeout_s) as client:
            output = client.run(meta["replicate_model"], payload)
            urls = output_urls(output)
            if not urls:
                raise ProviderError("Replicate segmentation response missing image url", retryable=False)
            dest = work_dir / f"replicate_cutout_{image_path.stem}.png"
            client.download(urls[0], dest, MAX_IMAGE_BYTES)
        with Image.open(dest) as cut:
            rgba = cut.convert("RGBA")

    else:
        # Optional local backend via rembg (MIT) with verified commercial weights only.
        try:
            rembg_mod = importlib.import_module("rembg")
        except ImportError as exc:
            raise ProviderError(
                "local segmentation backend requires `rembg` (install with `uv sync --extra segment`)",
                retryable=False,
            ) from exc
        session = rembg_mod.new_session(meta["rembg_model"])
        with Image.open(image_path) as src:
            out_img = rembg_mod.remove(src.convert("RGBA"), session=session)
        rgba = out_img.convert("RGBA")

    if rgba.size != orig_size:
        rgba = rgba.resize(orig_size, Image.Resampling.LANCZOS)
    return rgba, resolved, meta["spdx"]


def _refine_alpha(
    rgba: Image.Image,
    *,
    alpha_threshold: int | None = None,
    feather_px: float = 0.0,
) -> Image.Image:
    r, g, b, a = rgba.split()
    if alpha_threshold is not None:
        arr = np.asarray(a, dtype=np.uint8)
        arr = np.where(arr >= alpha_threshold, 255, 0).astype(np.uint8)
        a = Image.fromarray(arr, mode="L")
    if feather_px > 0.0:
        a = a.filter(ImageFilter.GaussianBlur(radius=feather_px))
    return Image.merge("RGBA", (r, g, b, a))


def _alpha_stats(rgba: Image.Image) -> tuple[float, list[int] | None]:
    alpha = np.asarray(rgba.getchannel("A"), dtype=np.uint8)
    mask = alpha > 10
    fg_ratio = float(mask.mean())
    if not mask.any():
        return fg_ratio, None
    ys, xs = np.where(mask)
    return fg_ratio, [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]


def _smooth_alpha_sequence(
    rgb_frames: list[np.ndarray],
    alpha_frames: list[np.ndarray],
    strength: float,
) -> list[np.ndarray]:
    """Motion-adaptive bidirectional EMA across consecutive alpha mattes to suppress flicker."""
    n = len(alpha_frames)
    if strength <= 0.0 or n <= 1:
        return [a.copy() for a in alpha_frames]

    fwd = [alpha_frames[0].astype(np.float32, copy=True)]
    for t in range(1, n):
        diff = np.mean(np.abs(rgb_frames[t] - rgb_frames[t - 1]), axis=2)
        w = strength * np.exp(-diff * 10.0)
        fwd.append((1.0 - w) * alpha_frames[t] + w * fwd[t - 1])

    bwd: list[np.ndarray | None] = [None] * n
    bwd[n - 1] = alpha_frames[n - 1].astype(np.float32, copy=True)
    for t in range(n - 2, -1, -1):
        diff = np.mean(np.abs(rgb_frames[t] - rgb_frames[t + 1]), axis=2)
        w = strength * np.exp(-diff * 10.0)
        nxt = bwd[t + 1]
        assert nxt is not None
        bwd[t] = (1.0 - w) * alpha_frames[t] + w * nxt

    out: list[np.ndarray] = []
    for t in range(n):
        b_arr = bwd[t]
        assert b_arr is not None
        out.append(np.clip(0.5 * (fwd[t] + b_arr), 0.0, 1.0))
    return out


def _matte_video_frames(
    frame_paths: list[Path],
    *,
    backend: str,
    model: str,
    temporal_smoothing: float,
    feather_px: float,
    work_dir: Path,
) -> tuple[list[Image.Image], list[Image.Image], str, str]:
    """Extract per-frame RGBA cutouts and temporally smooth their alpha mattes.

    Returns ``(source_rgb_images, smoothed_rgba_cutouts, resolved_backend, model_license)``.
    """
    src_images: list[Image.Image] = []
    rgb_arrays: list[np.ndarray] = []
    alpha_arrays: list[np.ndarray] = []
    cutout_rgbs: list[Image.Image] = []
    resolved_backend = backend
    model_license = COMMERCIAL_MATTING_MODELS[model]["spdx"]

    for fp in frame_paths:
        with Image.open(fp) as src_im:
            src_rgb = src_im.convert("RGB")
        src_images.append(src_rgb)
        rgb_arrays.append(np.asarray(src_rgb, dtype=np.float32) / 255.0)

        cutout, resolved_backend, model_license = _segment_image_rgba(
            fp, backend=backend, model=model, work_dir=work_dir
        )
        cutout_rgbs.append(cutout.convert("RGB"))
        alpha_arrays.append(np.asarray(cutout.getchannel("A"), dtype=np.float32) / 255.0)

    smoothed_alphas = _smooth_alpha_sequence(rgb_arrays, alpha_arrays, temporal_smoothing)
    cutouts: list[Image.Image] = []
    for rgb_im, alpha_arr in zip(cutout_rgbs, smoothed_alphas, strict=True):
        alpha_u8 = np.clip(np.round(alpha_arr * 255.0), 0, 255).astype(np.uint8)
        alpha_im = Image.fromarray(alpha_u8, mode="L")
        if feather_px > 0.0:
            alpha_im = alpha_im.filter(ImageFilter.GaussianBlur(radius=feather_px))
        rgba = rgb_im.copy()
        rgba.putalpha(alpha_im)
        cutouts.append(rgba)

    return src_images, cutouts, resolved_backend, model_license


def _save_image_format(image: Image.Image, out_dir: Path, stem: str, fmt: str) -> Path:
    ext = "jpg" if fmt == "jpg" else fmt
    dest = out_dir / f"{stem}.{ext}"
    if fmt == "jpg":
        image.convert("RGB").save(dest, format="JPEG", quality=95)
    elif fmt == "webp":
        image.save(dest, format="WEBP", quality=92)
    else:
        image.save(dest, format="PNG")
    return dest


# ---------------------------------------------------------------------------
# Tool 1: bg-remove-image
# ---------------------------------------------------------------------------


class BgRemoveImageTool(Tool):
    name: ClassVar[str] = "bg-remove-image"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = "Remove the background from an image, outputting a transparent cutout or solid composite."
    inputs: ClassVar[dict[str, str]] = {"image": "image/*"}
    license: ClassVar[str] = "MIT OR Apache-2.0"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "backend": {"type": "string", "enum": ["auto", "fal", "replicate", "local"], "default": "auto"},
            "model": {
                "type": "string",
                "enum": list(COMMERCIAL_MATTING_MODELS),
                "default": "birefnet-general-lite",
            },
            "output_format": {"type": "string", "enum": ["png", "webp", "jpg"], "default": "png"},
            "background_color": {
                "type": "string",
                "pattern": r"^(transparent|#([0-9a-fA-F]{6}|[0-9a-fA-F]{8}))$",
                "default": "transparent",
            },
            "feather_px": {"type": "number", "minimum": 0.0, "maximum": 20.0, "default": 0.0},
            "alpha_threshold": {"type": ["integer", "null"], "minimum": 0, "maximum": 255, "default": None},
            "return_mask": {"type": "boolean", "default": False},
        },
    }

    def available(self) -> tuple[bool, str]:
        resolved, reason = _resolve_backend("auto", need_sam2=False)
        return (True, "") if resolved is not None else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors = _validate_params(params, self.params_schema)
        _require_file_input(inputs, "image", errors)
        if params.get("output_format") == "jpg" and params.get("background_color") == "transparent":
            errors.append(
                {
                    "path": "params.background_color",
                    "message": "jpg output does not support transparent background; set a hex color or use png/webp",
                }
            )
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        image_path = Path(inputs["image"])
        backend = params.get("backend", "auto")
        model = params.get("model", "birefnet-general-lite")
        output_format = params.get("output_format", "png")
        bg_color = params.get("background_color")
        if bg_color is None:
            bg_color = "#ffffff" if output_format == "jpg" else "transparent"
        feather_px = float(params.get("feather_px", 0.0))
        alpha_threshold = params.get("alpha_threshold")
        return_mask = bool(params.get("return_mask", False))

        with tempfile.TemporaryDirectory(prefix="vs-seg-") as tmp:
            rgba, resolved, model_license = _segment_image_rgba(
                image_path, backend=backend, model=model, work_dir=Path(tmp)
            )
        rgba = _refine_alpha(rgba, alpha_threshold=alpha_threshold, feather_px=feather_px)
        fg_ratio, bbox = _alpha_stats(rgba)

        final_img = rgba
        if bg_color != "transparent":
            bg = Image.new("RGBA", rgba.size, _parse_hex_rgba(bg_color))
            final_img = Image.alpha_composite(bg, rgba)

        out_path = _save_image_format(final_img, out_dir, "cutout", output_format)
        files = [out_path]
        if return_mask:
            mask_path = out_dir / "mask.png"
            rgba.getchannel("A").save(mask_path, format="PNG")
            files.append(mask_path)

        return ToolOutput(
            files=files,
            data={
                "backend": resolved,
                "model": model,
                "license": model_license,
                "width": final_img.width,
                "height": final_img.height,
                "output_format": output_format,
                "background_color": bg_color,
                "foreground_ratio": round(fg_ratio, 4),
                "bbox": bbox,
            },
        )


# ---------------------------------------------------------------------------
# Tool 2: bg-remove-product
# ---------------------------------------------------------------------------


class BgRemoveProductTool(Tool):
    name: ClassVar[str] = "bg-remove-product"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Cut out a product with tight crop, optional drop/contact shadow, and white or transparent background."
    )
    inputs: ClassVar[dict[str, str]] = {"image": "image/*"}
    license: ClassVar[str] = "MIT OR Apache-2.0"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "backend": {"type": "string", "enum": ["auto", "fal", "replicate", "local"], "default": "auto"},
            "model": {
                "type": "string",
                "enum": list(COMMERCIAL_MATTING_MODELS),
                "default": "birefnet-general",
            },
            "background": {"type": "string", "enum": ["white", "transparent", "color"], "default": "white"},
            "background_color": {
                "type": "string",
                "pattern": r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$",
                "default": "#ffffff",
            },
            "tight_crop": {"type": "boolean", "default": True},
            "padding_px": {"type": "integer", "minimum": 0, "maximum": 500, "default": 24},
            "padding_ratio": {"type": ["number", "null"], "minimum": 0.0, "maximum": 0.5, "default": None},
            "square": {"type": "boolean", "default": False},
            "canvas_size": {"type": ["integer", "null"], "minimum": 64, "maximum": 4096, "default": None},
            "shadow": {"type": "string", "enum": ["none", "drop", "contact"], "default": "none"},
            "shadow_opacity": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.35},
            "shadow_blur_px": {"type": "number", "minimum": 0.0, "maximum": 100.0, "default": 12.0},
            "shadow_offset_y": {"type": "integer", "minimum": -100, "maximum": 200, "default": 10},
            "output_format": {"type": "string", "enum": ["png", "webp", "jpg"], "default": "png"},
        },
    }

    def available(self) -> tuple[bool, str]:
        resolved, reason = _resolve_backend("auto", need_sam2=False)
        return (True, "") if resolved is not None else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors = _validate_params(params, self.params_schema)
        _require_file_input(inputs, "image", errors)
        if params.get("output_format") == "jpg" and params.get("background") == "transparent":
            errors.append(
                {
                    "path": "params.output_format",
                    "message": "jpg output cannot have a transparent background; use png/webp or white/color",
                }
            )
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        image_path = Path(inputs["image"])
        backend = params.get("backend", "auto")
        model = params.get("model", "birefnet-general")
        background = params.get("background", "white")
        bg_color = params.get("background_color", "#ffffff")
        tight_crop = bool(params.get("tight_crop", True))
        padding_px = int(params.get("padding_px", 24))
        padding_ratio = params.get("padding_ratio")
        square = bool(params.get("square", False))
        canvas_size = params.get("canvas_size")
        shadow = params.get("shadow", "none")
        shadow_opacity = float(params.get("shadow_opacity", 0.35))
        shadow_blur_px = float(params.get("shadow_blur_px", 12.0))
        shadow_offset_y = int(params.get("shadow_offset_y", 10))
        output_format = params.get("output_format", "png")

        with tempfile.TemporaryDirectory(prefix="vs-seg-prod-") as tmp:
            rgba, resolved, model_license = _segment_image_rgba(
                image_path, backend=backend, model=model, work_dir=Path(tmp)
            )

        _fg_ratio, bbox = _alpha_stats(rgba)
        subject = rgba.crop(tuple(bbox)) if (tight_crop and bbox is not None) else rgba
        sw, sh = subject.size

        pad = int(round(max(sw, sh) * float(padding_ratio))) if padding_ratio is not None else padding_px
        extra_bottom = max(0, shadow_offset_y) + int(math.ceil(shadow_blur_px)) if shadow != "none" else 0
        pad_top = pad
        pad_sides = pad
        pad_bottom = max(pad, extra_bottom)

        if canvas_size is not None:
            target_side = int(canvas_size)
            inner_w = max(1, target_side - 2 * pad_sides)
            inner_h = max(1, target_side - pad_top - pad_bottom)
            scale = min(inner_w / max(1, sw), inner_h / max(1, sh))
            new_w = max(1, int(round(sw * scale)))
            new_h = max(1, int(round(sh * scale)))
            subject = subject.resize((new_w, new_h), Image.Resampling.LANCZOS)
            cw, ch = target_side, target_side
        else:
            cw = sw + 2 * pad_sides
            ch = sh + pad_top + pad_bottom
            if square:
                side = max(cw, ch)
                cw = ch = side

        paste_x = (cw - subject.width) // 2
        paste_y = (ch - subject.height - (extra_bottom // 2 if shadow != "none" else 0)) // 2
        paste_y = max(0, min(paste_y, ch - subject.height))

        if background == "transparent":
            canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        elif background == "white":
            canvas = Image.new("RGBA", (cw, ch), (255, 255, 255, 255))
        else:
            canvas = Image.new("RGBA", (cw, ch), _parse_hex_rgba(bg_color))

        if shadow == "drop":
            shadow_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            alpha_arr = np.asarray(subject.getchannel("A"), dtype=np.float32) * shadow_opacity
            sil_alpha = Image.fromarray(np.clip(np.round(alpha_arr), 0, 255).astype(np.uint8), mode="L")
            silhouette = Image.new("RGBA", subject.size, (0, 0, 0, 255))
            silhouette.putalpha(sil_alpha)
            shadow_layer.paste(silhouette, (paste_x, paste_y + shadow_offset_y))
            if shadow_blur_px > 0:
                shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=shadow_blur_px))
            canvas = Image.alpha_composite(canvas, shadow_layer)
        elif shadow == "contact":
            shadow_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            draw = ImageDraw.Draw(shadow_layer)
            ew = max(4, int(round(subject.width * 0.78)))
            eh = max(4, int(round(max(6, subject.height * 0.12))))
            ex0 = paste_x + (subject.width - ew) // 2
            ey_center = min(ch - eh // 2 - 1, paste_y + subject.height + max(0, shadow_offset_y // 3))
            ey0 = max(0, ey_center - eh // 2)
            ey1 = min(ch - 1, ey0 + eh)
            alpha_val = int(round(255 * shadow_opacity))
            draw.ellipse([ex0, ey0, ex0 + ew, ey1], fill=(0, 0, 0, alpha_val))
            if shadow_blur_px > 0:
                shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=shadow_blur_px))
            canvas = Image.alpha_composite(canvas, shadow_layer)

        fg_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        fg_layer.paste(subject, (paste_x, paste_y))
        final_img = Image.alpha_composite(canvas, fg_layer)

        out_path = _save_image_format(final_img, out_dir, "product", output_format)
        return ToolOutput(
            files=[out_path],
            data={
                "backend": resolved,
                "model": model,
                "license": model_license,
                "width": final_img.width,
                "height": final_img.height,
                "crop_bbox": bbox,
                "background": background,
                "shadow": shadow,
                "output_format": output_format,
            },
        )


# ---------------------------------------------------------------------------
# Tool 3: bg-remove-video
# ---------------------------------------------------------------------------


class BgRemoveVideoTool(Tool):
    name: ClassVar[str] = "bg-remove-video"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = (
        "Remove video background via per-frame matting with temporal smoothing; export ProRes 4444/WebM alpha "
        "or composite onto a color or image."
    )
    inputs: ClassVar[dict[str, str]] = {"video": "video/*", "background_image": "image/*"}
    license: ClassVar[str] = "MIT OR Apache-2.0"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "backend": {"type": "string", "enum": ["auto", "fal", "replicate", "local"], "default": "auto"},
            "model": {
                "type": "string",
                "enum": list(COMMERCIAL_MATTING_MODELS),
                "default": "birefnet-general-lite",
            },
            "output_mode": {
                "type": "string",
                "enum": ["prores4444", "webm_alpha", "composite_color", "composite_image"],
                "default": "webm_alpha",
            },
            "background_color": {
                "type": "string",
                "pattern": r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$",
                "default": "#00ff00",
            },
            "temporal_smoothing": {"type": "number", "minimum": 0.0, "maximum": 0.95, "default": 0.35},
            "feather_px": {"type": "number", "minimum": 0.0, "maximum": 15.0, "default": 0.0},
            "fps": {"type": ["number", "null"], "minimum": 1.0, "maximum": 120.0, "default": None},
            "keep_audio": {"type": "boolean", "default": True},
            "max_frames": {"type": "integer", "minimum": 1, "maximum": 36000, "default": 1800},
        },
    }

    def available(self) -> tuple[bool, str]:
        ff_ok, ff_reason = _check_ffmpeg()
        if not ff_ok:
            return False, ff_reason
        resolved, reason = _resolve_backend("auto", need_sam2=False)
        return (True, "") if resolved is not None else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors = _validate_params(params, self.params_schema)
        _require_file_input(inputs, "video", errors)
        output_mode = params.get("output_mode", "webm_alpha")
        if output_mode == "composite_image":
            _require_file_input(inputs, "background_image", errors, optional=False)
        elif "background_image" in inputs and inputs["background_image"] is not None:
            _require_file_input(inputs, "background_image", errors, optional=True)
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        video_path = Path(inputs["video"])
        backend = params.get("backend", "auto")
        model = params.get("model", "birefnet-general-lite")
        output_mode = params.get("output_mode", "webm_alpha")
        bg_color = params.get("background_color", "#00ff00")
        temporal_smoothing = float(params.get("temporal_smoothing", 0.35))
        feather_px = float(params.get("feather_px", 0.0))
        keep_audio = bool(params.get("keep_audio", True))
        max_frames = int(params.get("max_frames", 1800))

        probe = _probe_video(video_path)
        fps = float(params["fps"]) if params.get("fps") is not None else float(probe["fps"])
        width, height = int(probe["width"]), int(probe["height"])

        bg_canvas: Image.Image | None = None
        if output_mode == "composite_color":
            bg_canvas = Image.new("RGBA", (width, height), _parse_hex_rgba(bg_color))
        elif output_mode == "composite_image":
            with Image.open(Path(inputs["background_image"])) as bg_src:
                bg_canvas = ImageOps.fit(bg_src.convert("RGBA"), (width, height), method=Image.Resampling.LANCZOS)

        with tempfile.TemporaryDirectory(prefix="vs-seg-vid-") as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            out_frames_dir = tmp_path / "out_frames"
            out_frames_dir.mkdir(parents=True, exist_ok=True)

            frame_paths = _extract_video_frames(video_path, raw_dir, max_frames=max_frames)
            _src_images, cutouts, resolved, model_license = _matte_video_frames(
                frame_paths,
                backend=backend,
                model=model,
                temporal_smoothing=temporal_smoothing,
                feather_px=feather_px,
                work_dir=tmp_path / "work",
            )

            for idx, cutout in enumerate(cutouts, start=1):
                frame_img = Image.alpha_composite(bg_canvas, cutout).convert("RGB") if bg_canvas is not None else cutout
                frame_img.save(out_frames_dir / f"frame_{idx:06d}.png", format="PNG")

            ext = {"prores4444": "mov", "webm_alpha": "webm"}.get(output_mode, "mp4")
            out_path = out_dir / f"cutout.{ext}"
            audio_src = video_path if (keep_audio and probe["has_audio"]) else None
            _encode_frames_to_video(out_frames_dir, out_path, fps=fps, output_mode=output_mode, audio_source=audio_src)

        return ToolOutput(
            files=[out_path],
            data={
                "backend": resolved,
                "model": model,
                "license": model_license,
                "output_mode": output_mode,
                "frames": len(cutouts),
                "fps": round(fps, 3),
                "width": width,
                "height": height,
                "temporal_smoothing": temporal_smoothing,
                "has_audio": bool(keep_audio and probe["has_audio"]),
            },
        )


# ---------------------------------------------------------------------------
# Tool 4: video-mask (SAM 2)
# ---------------------------------------------------------------------------


def _normalize_prompts(
    points: list[dict[str, Any]],
    boxes: list[dict[str, Any]],
    *,
    width: int,
    height: int,
    normalized: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    px_points: list[dict[str, Any]] = []
    for p in points:
        x = int(round(float(p["x"]) * width)) if normalized else int(round(float(p["x"])))
        y = int(round(float(p["y"]) * height)) if normalized else int(round(float(p["y"])))
        px_points.append(
            {
                "x": max(0, min(width - 1, x)),
                "y": max(0, min(height - 1, y)),
                "label": int(p.get("label", 1)),
                "frame_index": int(p.get("frame_index", 0)),
                "object_id": int(p.get("object_id", 1)),
            }
        )
    px_boxes: list[dict[str, Any]] = []
    for b in boxes:
        x0 = int(round(float(b["x_min"]) * width)) if normalized else int(round(float(b["x_min"])))
        y0 = int(round(float(b["y_min"]) * height)) if normalized else int(round(float(b["y_min"])))
        x1 = int(round(float(b["x_max"]) * width)) if normalized else int(round(float(b["x_max"])))
        y1 = int(round(float(b["y_max"]) * height)) if normalized else int(round(float(b["y_max"])))
        px_boxes.append(
            {
                "x_min": max(0, min(width - 1, x0)),
                "y_min": max(0, min(height - 1, y0)),
                "x_max": max(1, min(width, x1)),
                "y_max": max(1, min(height, y1)),
                "frame_index": int(b.get("frame_index", 0)),
                "object_id": int(b.get("object_id", 1)),
            }
        )
    return px_points, px_boxes


def _run_sam2_local(
    video_path: Path,
    points: list[dict[str, Any]],
    boxes: list[dict[str, Any]],
    *,
    fps: float,
    work_dir: Path,
) -> Path:
    try:
        sam2_build = importlib.import_module("sam2.build_sam")
    except ImportError as exc:
        raise ProviderError(
            "local SAM 2 backend requires the optional `sam2` package (Apache-2.0)",
            retryable=False,
        ) from exc

    frames_dir = work_dir / "sam2_frames"
    frame_paths = _extract_video_frames(video_path, frames_dir)
    predictor = sam2_build.build_sam2_video_predictor("sam2_hiera_s.yaml", None)
    state = predictor.init_state(video_path=str(frames_dir))

    for pt in points:
        predictor.add_new_points_or_box(
            inference_state=state,
            frame_idx=pt["frame_index"],
            obj_id=pt["object_id"],
            points=np.array([[pt["x"], pt["y"]]], dtype=np.float32),
            labels=np.array([pt["label"]], dtype=np.int32),
        )
    for box in boxes:
        predictor.add_new_points_or_box(
            inference_state=state,
            frame_idx=box["frame_index"],
            obj_id=box["object_id"],
            box=np.array([box["x_min"], box["y_min"], box["x_max"], box["y_max"]], dtype=np.float32),
        )

    mask_frames_dir = work_dir / "sam2_masks"
    mask_frames_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(frame_paths[0]) as first:
        w, h = first.size

    for frame_idx, _obj_ids, mask_logits in predictor.propagate_in_video(state):
        combined = np.zeros((h, w), dtype=np.uint8)
        for logit in mask_logits:
            arr = logit.detach().cpu().numpy() if hasattr(logit, "detach") else np.asarray(logit)
            arr = np.squeeze(arr)
            combined = np.maximum(combined, np.where(arr > 0, 255, 0).astype(np.uint8))
        Image.fromarray(combined, mode="L").convert("RGB").save(
            mask_frames_dir / f"frame_{frame_idx + 1:06d}.png", format="PNG"
        )

    raw_mask_vid = work_dir / "local_sam2_mask.mp4"
    return _encode_frames_to_video(mask_frames_dir, raw_mask_vid, fps=fps, output_mode="composite_color")


class VideoMaskTool(Tool):
    name: ClassVar[str] = "video-mask"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = (
        "Segment and track an object across video frames from click points or box prompts via SAM 2; "
        "outputs a mask video and per-frame JSON."
    )
    inputs: ClassVar[dict[str, str]] = {"video": "video/*"}
    license: ClassVar[str] = SAM2_LICENSE
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "backend": {"type": "string", "enum": ["auto", "fal", "replicate", "local"], "default": "auto"},
            "points": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["x", "y"],
                    "properties": {
                        "x": {"type": "number", "minimum": 0.0},
                        "y": {"type": "number", "minimum": 0.0},
                        "label": {"type": "integer", "enum": [0, 1], "default": 1},
                        "frame_index": {"type": "integer", "minimum": 0, "default": 0},
                        "object_id": {"type": "integer", "minimum": 1, "default": 1},
                    },
                },
            },
            "boxes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["x_min", "y_min", "x_max", "y_max"],
                    "properties": {
                        "x_min": {"type": "number", "minimum": 0.0},
                        "y_min": {"type": "number", "minimum": 0.0},
                        "x_max": {"type": "number", "minimum": 0.0},
                        "y_max": {"type": "number", "minimum": 0.0},
                        "frame_index": {"type": "integer", "minimum": 0, "default": 0},
                        "object_id": {"type": "integer", "minimum": 1, "default": 1},
                    },
                },
            },
            "normalized_coords": {"type": "boolean", "default": False},
            "threshold": {"type": "integer", "minimum": 1, "maximum": 254, "default": 127},
            "invert": {"type": "boolean", "default": False},
            "apply_mask": {"type": "boolean", "default": False},
            "mask_format": {"type": "string", "enum": ["mp4", "webm"], "default": "mp4"},
        },
    }

    def available(self) -> tuple[bool, str]:
        ff_ok, ff_reason = _check_ffmpeg()
        if not ff_ok:
            return False, ff_reason
        resolved, reason = _resolve_backend("auto", need_sam2=True)
        return (True, "") if resolved is not None else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors = _validate_params(params, self.params_schema)
        _require_file_input(inputs, "video", errors)
        points = params.get("points") or []
        boxes = params.get("boxes") or []
        normalized = bool(params.get("normalized_coords", False))
        if not points and not boxes:
            errors.append({"path": "params.points", "message": "provide at least one point or box prompt"})
        if isinstance(points, list) and normalized:
            for idx, pt in enumerate(points):
                if isinstance(pt, dict):
                    for k in ("x", "y"):
                        if isinstance(pt.get(k), (int, float)) and pt[k] > 1.0:
                            errors.append(
                                {"path": f"params.points[{idx}].{k}", "message": "must be <= 1.0 when normalized"}
                            )
        if isinstance(boxes, list):
            for idx, box in enumerate(boxes):
                if not isinstance(box, dict):
                    continue
                if (
                    isinstance(box.get("x_min"), (int, float))
                    and isinstance(box.get("x_max"), (int, float))
                    and box["x_max"] <= box["x_min"]
                ):
                    errors.append({"path": f"params.boxes[{idx}].x_max", "message": "must be > x_min"})
                if (
                    isinstance(box.get("y_min"), (int, float))
                    and isinstance(box.get("y_max"), (int, float))
                    and box["y_max"] <= box["y_min"]
                ):
                    errors.append({"path": f"params.boxes[{idx}].y_max", "message": "must be > y_min"})
                if normalized:
                    for k in ("x_min", "y_min", "x_max", "y_max"):
                        if isinstance(box.get(k), (int, float)) and box[k] > 1.0:
                            errors.append(
                                {"path": f"params.boxes[{idx}].{k}", "message": "must be <= 1.0 when normalized"}
                            )
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        video_path = Path(inputs["video"])
        backend = params.get("backend", "auto")
        resolved, reason = _resolve_backend(backend, need_sam2=True)
        if resolved is None:
            raise ProviderError(reason, retryable=False)

        probe = _probe_video(video_path)
        width, height, fps = int(probe["width"]), int(probe["height"]), float(probe["fps"])
        normalized = bool(params.get("normalized_coords", False))
        threshold = int(params.get("threshold", 127))
        invert = bool(params.get("invert", False))
        apply_mask = bool(params.get("apply_mask", False))
        mask_format = params.get("mask_format", "mp4")

        px_points, px_boxes = _normalize_prompts(
            params.get("points") or [],
            params.get("boxes") or [],
            width=width,
            height=height,
            normalized=normalized,
        )

        with tempfile.TemporaryDirectory(prefix="vs-sam2-") as tmp:
            tmp_path = Path(tmp)
            if resolved == "fal":
                settings = _current_settings()
                payload: dict[str, Any] = {
                    "video_url": _file_to_data_uri(video_path, "video/mp4"),
                    "apply_mask": apply_mask,
                }
                if px_points:
                    payload["prompts"] = [
                        {"x": p["x"], "y": p["y"], "label": p["label"], "frame_index": p["frame_index"]}
                        for p in px_points
                    ]
                if px_boxes:
                    payload["box_prompts"] = [
                        {
                            "x_min": b["x_min"],
                            "y_min": b["y_min"],
                            "x_max": b["x_max"],
                            "y_max": b["y_max"],
                            "frame_index": b["frame_index"],
                        }
                        for b in px_boxes
                    ]
                with _fal_client(settings.fal_api_key) as client:
                    result = client.run(FAL_SAM2_VIDEO_ENDPOINT, payload)
                    vid_obj = result.get("video") if isinstance(result, dict) else None
                    url = vid_obj.get("url") if isinstance(vid_obj, dict) else None
                    if not isinstance(url, str):
                        raise ProviderError("fal SAM 2 response missing video url", retryable=False)
                    raw_mask_path = tmp_path / "fal_sam2_mask.mp4"
                    client.download(url, raw_mask_path, MAX_VIDEO_BYTES)
                model_id = FAL_SAM2_VIDEO_ENDPOINT

            elif resolved == "replicate":
                settings = _current_settings()
                click_pts = list(px_points)
                if not click_pts and px_boxes:
                    # Replicate meta/sam-2-video accepts click prompts; derive center foreground clicks from boxes.
                    for box in px_boxes:
                        click_pts.append(
                            {
                                "x": (box["x_min"] + box["x_max"]) // 2,
                                "y": (box["y_min"] + box["y_max"]) // 2,
                                "label": 1,
                                "frame_index": box["frame_index"],
                                "object_id": box["object_id"],
                            }
                        )
                payload = {
                    "input_video": _file_to_data_uri(video_path, "video/mp4"),
                    "click_coordinates": ",".join(f"[{p['x']},{p['y']}]" for p in click_pts),
                    "click_labels": ",".join(str(p["label"]) for p in click_pts),
                    "click_frames": ",".join(str(p["frame_index"]) for p in click_pts),
                    "click_object_ids": ",".join(str(p["object_id"]) for p in click_pts),
                    "mask_type": "highlighted" if apply_mask else "binary",
                    "output_video": True,
                }
                if px_boxes:
                    payload["box_prompts"] = px_boxes
                with _replicate_client(settings.replicate_api_token, timeout_s=settings.replicate_timeout_s) as client:
                    output = client.run(REPLICATE_SAM2_VIDEO_MODEL, payload)
                    urls = output_urls(output)
                    if not urls:
                        raise ProviderError("Replicate SAM 2 response missing video url", retryable=False)
                    raw_mask_path = tmp_path / "replicate_sam2_mask.mp4"
                    client.download(urls[0], raw_mask_path, MAX_VIDEO_BYTES)
                model_id = REPLICATE_SAM2_VIDEO_MODEL

            else:
                raw_mask_path = _run_sam2_local(video_path, px_points, px_boxes, fps=fps, work_dir=tmp_path)
                model_id = "facebook/sam2"

            # Decode mask frames to compute per-frame tracking metadata and apply inversion / container conversion.
            mask_frames = _extract_video_frames(raw_mask_path, tmp_path / "mask_frames")
            processed_dir = tmp_path / "processed_masks"
            processed_dir.mkdir(parents=True, exist_ok=True)
            frame_records: list[dict[str, Any]] = []

            for idx, mfp in enumerate(mask_frames):
                with Image.open(mfp) as m_im:
                    gray = np.asarray(m_im.convert("L"), dtype=np.uint8)
                binary = gray >= threshold
                if invert:
                    binary = ~binary
                area_px = int(binary.sum())
                total_px = int(binary.size)
                coverage = round(area_px / max(1, total_px), 6)
                if area_px > 0:
                    ys, xs = np.where(binary)
                    bbox: list[int] | None = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
                    centroid: list[float] | None = [round(float(xs.mean()), 2), round(float(ys.mean()), 2)]
                else:
                    bbox = None
                    centroid = None

                frame_records.append(
                    {
                        "frame_index": idx,
                        "timestamp_s": round(idx / max(fps, 1e-6), 4),
                        "area_px": area_px,
                        "coverage_ratio": coverage,
                        "bbox": bbox,
                        "centroid": centroid,
                    }
                )
                if invert or not apply_mask:
                    out_arr = np.where(binary, 255, 0).astype(np.uint8)
                    Image.fromarray(out_arr, mode="L").convert("RGB").save(
                        processed_dir / f"frame_{idx + 1:06d}.png", format="PNG"
                    )
                else:
                    shutil.copy2(mfp, processed_dir / f"frame_{idx + 1:06d}.png")

            mask_video_path = out_dir / f"mask.{mask_format}"
            encode_mode = "webm_alpha" if mask_format == "webm" else "composite_color"
            _encode_frames_to_video(processed_dir, mask_video_path, fps=fps, output_mode=encode_mode)

        metadata = {
            "backend": resolved,
            "model": model_id,
            "license": SAM2_LICENSE,
            "video": {
                "width": width,
                "height": height,
                "fps": round(fps, 3),
                "frame_count": len(frame_records),
            },
            "prompts": {"points": px_points, "boxes": px_boxes},
            "inverted": invert,
            "threshold": threshold,
            "frames": frame_records,
        }
        masks_json_path = out_dir / "masks.json"
        masks_json_path.write_text(json.dumps(metadata, indent=2) + "\n")
        return ToolOutput(files=[mask_video_path, masks_json_path], data=metadata)


# ---------------------------------------------------------------------------
# Tool 5: text-behind-subject
# ---------------------------------------------------------------------------


def _load_font(font_path: str | None, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if font_path:
        return ImageFont.truetype(font_path, size=size)
    for candidate in _SYSTEM_FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _draw_text_with_spacing(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    anchor_x: int,
    anchor_y: int,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    stroke_fill: tuple[int, int, int, int] | None,
    stroke_width: int,
    letter_spacing: int,
) -> None:
    lines = text.splitlines() or [text]
    line_metrics: list[tuple[str, int, int]] = []
    for line in lines:
        if letter_spacing == 0:
            box = draw.textbbox((0, 0), line, font=font, stroke_width=stroke_width)
            lw, lh = box[2] - box[0], max(1, box[3] - box[1])
        else:
            lw = 0
            lh = 1
            for idx, ch in enumerate(line):
                box = draw.textbbox((0, 0), ch, font=font, stroke_width=stroke_width)
                lw += (box[2] - box[0]) + (letter_spacing if idx + 1 < len(line) else 0)
                lh = max(lh, box[3] - box[1])
        line_metrics.append((line, lw, lh))

    line_gap = max(4, int(round(max(m[2] for m in line_metrics) * 0.2)))
    total_h = sum(m[2] for m in line_metrics) + line_gap * (len(line_metrics) - 1)
    y = anchor_y - total_h // 2

    for line, lw, lh in line_metrics:
        x = anchor_x - lw // 2
        if letter_spacing == 0:
            draw.text(
                (x, y),
                line,
                font=font,
                fill=fill,
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
        else:
            cursor = x
            for ch in line:
                draw.text(
                    (cursor, y),
                    ch,
                    font=font,
                    fill=fill,
                    stroke_width=stroke_width,
                    stroke_fill=stroke_fill,
                )
                box = draw.textbbox((0, 0), ch, font=font, stroke_width=stroke_width)
                cursor += (box[2] - box[0]) + letter_spacing
        y += lh + line_gap


def _build_middle_layer(
    size: tuple[int, int],
    *,
    text: str | None,
    graphic_path: Path | None,
    params: dict[str, Any],
) -> Image.Image:
    width, height = size
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    position = params.get("position", "center")
    if position == "top":
        anchor_x, anchor_y = width // 2, int(round(height * 0.22))
    elif position == "bottom":
        anchor_x, anchor_y = width // 2, int(round(height * 0.78))
    elif position == "custom":
        anchor_x = int(round(float(params.get("x", 0.5)) * width))
        anchor_y = int(round(float(params.get("y", 0.4)) * height))
    else:
        anchor_x, anchor_y = width // 2, int(round(height * 0.45))

    opacity = float(params.get("opacity", 0.95))

    if graphic_path is not None:
        graphic_scale = float(params.get("graphic_scale", 0.6))
        with Image.open(graphic_path) as g_src:
            graphic = g_src.convert("RGBA")
        max_w = max(1, int(round(width * graphic_scale)))
        max_h = max(1, int(round(height * graphic_scale)))
        graphic.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
        if opacity < 1.0:
            g_alpha = np.asarray(graphic.getchannel("A"), dtype=np.float32) * opacity
            graphic.putalpha(Image.fromarray(np.clip(np.round(g_alpha), 0, 255).astype(np.uint8), mode="L"))
        gx = anchor_x - graphic.width // 2
        gy = anchor_y - graphic.height // 2
        g_canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        g_canvas.paste(graphic, (gx, gy))
        layer = Image.alpha_composite(layer, g_canvas)

    if text:
        font_size = int(params.get("font_size") or max(18, int(round(min(width, height) * 0.16))))
        font = _load_font(params.get("font_path"), font_size)
        r, g, b, a = _parse_hex_rgba(params.get("color", "#ffffff"))
        fill = (r, g, b, int(round(a * opacity)))
        stroke_color = params.get("stroke_color")
        stroke_width = int(params.get("stroke_width", 0))
        stroke_fill = None
        if stroke_color and stroke_width > 0:
            sr, sg, sb, sa = _parse_hex_rgba(stroke_color)
            stroke_fill = (sr, sg, sb, int(round(sa * opacity)))
        letter_spacing = int(params.get("letter_spacing", 0))

        if params.get("shadow", True):
            shadow_canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            s_draw = ImageDraw.Draw(shadow_canvas)
            offset = max(2, font_size // 20)
            _draw_text_with_spacing(
                s_draw,
                text,
                anchor_x=anchor_x + offset,
                anchor_y=anchor_y + offset,
                font=font,
                fill=(0, 0, 0, int(round(140 * opacity))),
                stroke_fill=None,
                stroke_width=stroke_width,
                letter_spacing=letter_spacing,
            )
            shadow_canvas = shadow_canvas.filter(ImageFilter.GaussianBlur(radius=max(1.0, font_size / 24.0)))
            layer = Image.alpha_composite(layer, shadow_canvas)

        text_canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        t_draw = ImageDraw.Draw(text_canvas)
        _draw_text_with_spacing(
            t_draw,
            text,
            anchor_x=anchor_x,
            anchor_y=anchor_y,
            font=font,
            fill=fill,
            stroke_fill=stroke_fill,
            stroke_width=stroke_width,
            letter_spacing=letter_spacing,
        )
        layer = Image.alpha_composite(layer, text_canvas)

    return layer


def _detect_media_input(inputs: dict[str, Path]) -> tuple[Path | None, str | None, str | None]:
    """Locate the primary image/video input from keys ``media``, ``image``, or ``video``."""
    for key in ("media", "image", "video"):
        if key in inputs and inputs[key] is not None:
            path = Path(inputs[key])
            if key in ("image", "video"):
                return path, key, key
            suffix = path.suffix.lower()
            if suffix in IMAGE_EXTENSIONS:
                return path, "image", key
            if suffix in VIDEO_EXTENSIONS:
                return path, "video", key
            # Fallback: try PIL first, else treat as video.
            try:
                with Image.open(path):
                    return path, "image", key
            except OSError:
                return path, "video", key
    return None, None, None


class TextBehindSubjectTool(Tool):
    name: ClassVar[str] = "text-behind-subject"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = (
        "Render a text and/or graphic layer behind the segmented foreground subject for an image or video."
    )
    inputs: ClassVar[dict[str, str]] = {"media": "image/*,video/*", "graphic": "image/*"}
    license: ClassVar[str] = "MIT OR Apache-2.0"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "text": {"type": ["string", "null"], "minLength": 1, "maxLength": 500, "default": None},
            "backend": {"type": "string", "enum": ["auto", "fal", "replicate", "local"], "default": "auto"},
            "model": {
                "type": "string",
                "enum": list(COMMERCIAL_MATTING_MODELS),
                "default": "birefnet-general-lite",
            },
            "font_size": {"type": ["integer", "null"], "minimum": 8, "maximum": 600, "default": None},
            "font_path": {"type": ["string", "null"], "default": None},
            "color": {
                "type": "string",
                "pattern": r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$",
                "default": "#ffffff",
            },
            "opacity": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.95},
            "stroke_color": {
                "type": ["string", "null"],
                "pattern": r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$",
                "default": None,
            },
            "stroke_width": {"type": "integer", "minimum": 0, "maximum": 30, "default": 0},
            "position": {"type": "string", "enum": ["center", "top", "bottom", "custom"], "default": "center"},
            "x": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5},
            "y": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.45},
            "letter_spacing": {"type": "integer", "minimum": -10, "maximum": 50, "default": 0},
            "shadow": {"type": "boolean", "default": True},
            "graphic_scale": {"type": "number", "minimum": 0.05, "maximum": 1.0, "default": 0.6},
            "temporal_smoothing": {"type": "number", "minimum": 0.0, "maximum": 0.95, "default": 0.35},
            "feather_px": {"type": "number", "minimum": 0.0, "maximum": 15.0, "default": 0.0},
            "keep_audio": {"type": "boolean", "default": True},
            "max_frames": {"type": "integer", "minimum": 1, "maximum": 36000, "default": 1800},
            "output_format": {"type": "string", "enum": ["auto", "png", "webp", "jpg", "mp4"], "default": "auto"},
        },
    }

    def available(self) -> tuple[bool, str]:
        resolved, reason = _resolve_backend("auto", need_sam2=False)
        return (True, "") if resolved is not None else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors = _validate_params(params, self.params_schema)
        media_path, media_kind, media_key = _detect_media_input(inputs)
        if media_path is None:
            errors.append(
                {"path": "inputs.media", "message": "missing required media input ('media', 'image', or 'video')"}
            )
        elif not media_path.is_file():
            errors.append({"path": f"inputs.{media_key}", "message": f"file does not exist: {media_path}"})

        graphic_path = _require_file_input(inputs, "graphic", errors, optional=True)
        text = params.get("text")
        if not text and graphic_path is None:
            errors.append(
                {"path": "params.text", "message": "provide either non-empty `text` or a `graphic` input image"}
            )

        font_path = params.get("font_path")
        if font_path and not Path(font_path).is_file():
            errors.append({"path": "params.font_path", "message": f"font file does not exist: {font_path}"})

        output_format = params.get("output_format", "auto")
        if media_kind == "image" and output_format == "mp4":
            errors.append({"path": "params.output_format", "message": "cannot use mp4 output_format for image input"})
        if media_kind == "video" and output_format in ("png", "webp", "jpg"):
            errors.append(
                {
                    "path": "params.output_format",
                    "message": f"cannot use {output_format} output_format for video input",
                }
            )
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        out_dir.mkdir(parents=True, exist_ok=True)
        media_path, media_kind, _key = _detect_media_input(inputs)
        assert media_path is not None and media_kind is not None
        graphic_path = Path(inputs["graphic"]) if inputs.get("graphic") is not None else None
        text = params.get("text")
        backend = params.get("backend", "auto")
        model = params.get("model", "birefnet-general-lite")
        feather_px = float(params.get("feather_px", 0.0))
        output_format = params.get("output_format", "auto")

        if media_kind == "image":
            with Image.open(media_path) as bg_src:
                bg_rgba = bg_src.convert("RGBA")
            with tempfile.TemporaryDirectory(prefix="vs-tbs-img-") as tmp:
                fg_rgba, resolved, model_license = _segment_image_rgba(
                    media_path, backend=backend, model=model, work_dir=Path(tmp)
                )
            if feather_px > 0.0:
                fg_rgba = _refine_alpha(fg_rgba, feather_px=feather_px)
            middle = _build_middle_layer(bg_rgba.size, text=text, graphic_path=graphic_path, params=params)
            composited = Image.alpha_composite(Image.alpha_composite(bg_rgba, middle), fg_rgba)
            fmt = "png" if output_format == "auto" else output_format
            out_path = _save_image_format(composited, out_dir, "text_behind", fmt)
            return ToolOutput(
                files=[out_path],
                data={
                    "media_kind": "image",
                    "backend": resolved,
                    "model": model,
                    "license": model_license,
                    "width": composited.width,
                    "height": composited.height,
                    "text": text,
                    "has_graphic": graphic_path is not None,
                    "output_format": fmt,
                },
            )

        # Video mode: per-frame matting + temporal smoothing + 3-layer sandwich composite.
        ff_ok, ff_reason = _check_ffmpeg()
        if not ff_ok:
            raise RuntimeError(ff_reason)

        probe = _probe_video(media_path)
        width, height, fps = int(probe["width"]), int(probe["height"]), float(probe["fps"])
        temporal_smoothing = float(params.get("temporal_smoothing", 0.35))
        keep_audio = bool(params.get("keep_audio", True))
        max_frames = int(params.get("max_frames", 1800))

        middle = _build_middle_layer((width, height), text=text, graphic_path=graphic_path, params=params)

        with tempfile.TemporaryDirectory(prefix="vs-tbs-vid-") as tmp:
            tmp_path = Path(tmp)
            frame_paths = _extract_video_frames(media_path, tmp_path / "raw", max_frames=max_frames)
            src_images, cutouts, resolved, model_license = _matte_video_frames(
                frame_paths,
                backend=backend,
                model=model,
                temporal_smoothing=temporal_smoothing,
                feather_px=feather_px,
                work_dir=tmp_path / "work",
            )
            out_frames_dir = tmp_path / "out_frames"
            out_frames_dir.mkdir(parents=True, exist_ok=True)
            for idx, (bg_rgb, fg_rgba) in enumerate(zip(src_images, cutouts, strict=True), start=1):
                sandwiched = Image.alpha_composite(
                    Image.alpha_composite(bg_rgb.convert("RGBA"), middle),
                    fg_rgba,
                ).convert("RGB")
                sandwiched.save(out_frames_dir / f"frame_{idx:06d}.png", format="PNG")

            out_path = out_dir / "text_behind.mp4"
            audio_src = media_path if (keep_audio and probe["has_audio"]) else None
            _encode_frames_to_video(
                out_frames_dir, out_path, fps=fps, output_mode="composite_color", audio_source=audio_src
            )

        return ToolOutput(
            files=[out_path],
            data={
                "media_kind": "video",
                "backend": resolved,
                "model": model,
                "license": model_license,
                "width": width,
                "height": height,
                "frames": len(cutouts),
                "fps": round(fps, 3),
                "text": text,
                "has_graphic": graphic_path is not None,
                "temporal_smoothing": temporal_smoothing,
                "has_audio": bool(keep_audio and probe["has_audio"]),
                "output_format": "mp4",
            },
        )
