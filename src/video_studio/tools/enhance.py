"""Enhancement media tools: video upscale, frame interpolation, depth map, pose map, and noise removal.

Default execution uses the repository's hosted providers (Replicate / fal.ai) for GPU-heavy models
(Real-ESRGAN, RIFE, Depth Anything V2 Small / MiDaS) and CPU paths where feasible (MediaPipe Pose,
FFmpeg arnndn/RNNoise, FFmpeg afftdn via studio.audio_fx, FFmpeg minterpolate).

Commercial-license policy:
- Real-ESRGAN: BSD-3-Clause
- RIFE / Practical-RIFE: MIT
- Depth Anything V2 Small ONLY: Apache-2.0 (Base/Large are CC-BY-NC-4.0 and explicitly rejected)
- MiDaS (Intel ISL): MIT
- MediaPipe Pose: Apache-2.0 (OpenPose is non-commercial and never used)
- RNNoise (via FFmpeg arnndn): BSD-3-Clause
- DeepFilterNet: MIT / Apache-2.0
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import math
import mimetypes
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

import httpx
import numpy as np
from PIL import Image, ImageDraw

from video_studio.config import get_settings
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError
from video_studio.providers.fal import MAX_IMAGE_BYTES, MAX_VIDEO_BYTES, FalClient
from video_studio.providers.replicate import ReplicateClient, output_urls
from video_studio.render import RenderError
from video_studio.render import _ffmpeg as render_ffmpeg
from video_studio.render import probe as render_probe
from video_studio.studio import audio_fx
from video_studio.tools.base import Tool, ToolInputError, ToolOutput

log = logging.getLogger(__name__)

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
DEFAULT_TIMEOUT_S = 600.0
PROBE_TIMEOUT_S = 60.0
MAX_INLINE_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_AUDIO_BYTES = 100 * 1024 * 1024

# Default commercially-licensed hosted model identifiers (overridable via VS_TOOL_* env vars).
DEFAULT_UPSCALE_REPLICATE_MODEL = "lucataco/real-esrgan-video"
DEFAULT_UPSCALE_FAL_MODEL = "fal-ai/video-upscaler"
DEFAULT_INTERPOLATE_REPLICATE_MODEL = "zsxkib/rife"
DEFAULT_INTERPOLATE_FAL_MODEL = "fal-ai/rife-video-interpolation"
DEFAULT_DEPTH_REPLICATE_MODEL = "chenxwh/depth-anything-v2"
DEFAULT_DEPTH_FAL_MODEL = "fal-ai/imageutils/depth"
DEFAULT_POSE_REPLICATE_MODEL = "jagilley/mediapipe-pose"
DEFAULT_POSE_FAL_MODEL = "fal-ai/mediapipe-pose"
DEFAULT_DENOISE_REPLICATE_MODEL = "cjwbw/deepfilternet"
DEFAULT_DENOISE_FAL_MODEL = "fal-ai/deepfilternet"

# Allowed depth models and their verified commercial licenses.
DEPTH_MODEL_LICENSES: dict[str, str] = {
    "depth-anything-v2-small": "Apache-2.0 (Depth Anything V2 Small)",
    "midas-v21-small": "MIT (Intel ISL MiDaS)",
    "midas-dpt-hybrid": "MIT (Intel ISL MiDaS)",
}

# Explicitly disallowed non-commercial model identifiers (rejected with a clear message).
FORBIDDEN_DEPTH_MODELS = frozenset(
    {
        "depth-anything-v2-base",
        "depth-anything-v2-large",
        "depth-anything-v2-giant",
        "base",
        "large",
        "giant",
    }
)

# Canonical MediaPipe Pose 33 landmarks (Apache-2.0).
MEDIAPIPE_LANDMARK_NAMES: tuple[str, ...] = (
    "nose",
    "left_eye_inner",
    "left_eye",
    "left_eye_outer",
    "right_eye_inner",
    "right_eye",
    "right_eye_outer",
    "left_ear",
    "right_ear",
    "mouth_left",
    "mouth_right",
    "left_shoulder",
    "right_shoulder",
    "left_elbow",
    "right_elbow",
    "left_wrist",
    "right_wrist",
    "left_pinky",
    "right_pinky",
    "left_index",
    "right_index",
    "left_thumb",
    "right_thumb",
    "left_hip",
    "right_hip",
    "left_knee",
    "right_knee",
    "left_ankle",
    "right_ankle",
    "left_heel",
    "right_heel",
    "left_foot_index",
    "right_foot_index",
)

# MediaPipe Pose skeleton connections: (start_idx, end_idx, rgb_color).
MEDIAPIPE_POSE_CONNECTIONS: tuple[tuple[int, int, tuple[int, int, int]], ...] = (
    # Face
    (0, 1, (220, 220, 255)),
    (1, 2, (220, 220, 255)),
    (2, 3, (220, 220, 255)),
    (3, 7, (220, 220, 255)),
    (0, 4, (220, 220, 255)),
    (4, 5, (220, 220, 255)),
    (5, 6, (220, 220, 255)),
    (6, 8, (220, 220, 255)),
    (9, 10, (220, 220, 255)),
    # Torso
    (11, 12, (255, 220, 60)),
    (11, 23, (255, 220, 60)),
    (12, 24, (255, 220, 60)),
    (23, 24, (255, 220, 60)),
    # Left arm
    (11, 13, (60, 220, 120)),
    (13, 15, (60, 220, 120)),
    (15, 17, (60, 220, 120)),
    (15, 19, (60, 220, 120)),
    (15, 21, (60, 220, 120)),
    (17, 19, (60, 220, 120)),
    # Right arm
    (12, 14, (60, 160, 255)),
    (14, 16, (60, 160, 255)),
    (16, 18, (60, 160, 255)),
    (16, 20, (60, 160, 255)),
    (16, 22, (60, 160, 255)),
    (18, 20, (60, 160, 255)),
    # Left leg
    (23, 25, (255, 120, 80)),
    (25, 27, (255, 120, 80)),
    (27, 29, (255, 120, 80)),
    (27, 31, (255, 120, 80)),
    (29, 31, (255, 120, 80)),
    # Right leg
    (24, 26, (220, 90, 255)),
    (26, 28, (220, 90, 255)),
    (28, 30, (220, 90, 255)),
    (28, 32, (220, 90, 255)),
    (30, 32, (220, 90, 255)),
)

# Perceptually uniform colormap anchor stops (RGB 0..255) interpolated to 256-entry LUTs.
_COLORMAP_STOPS: dict[str, tuple[tuple[int, int, int], ...]] = {
    "inferno": (
        (0, 0, 4),
        (40, 11, 84),
        (101, 21, 110),
        (159, 42, 99),
        (212, 72, 66),
        (245, 125, 21),
        (250, 193, 39),
        (252, 255, 164),
    ),
    "viridis": (
        (68, 1, 84),
        (72, 40, 120),
        (62, 74, 137),
        (49, 104, 142),
        (38, 130, 142),
        (31, 158, 137),
        (53, 183, 121),
        (109, 205, 89),
        (180, 222, 44),
        (253, 231, 37),
    ),
    "plasma": (
        (13, 8, 135),
        (75, 3, 161),
        (125, 3, 168),
        (168, 34, 150),
        (203, 70, 121),
        (229, 107, 93),
        (248, 148, 65),
        (253, 195, 40),
        (240, 249, 33),
    ),
    "magma": (
        (0, 0, 4),
        (28, 16, 68),
        (79, 18, 123),
        (129, 37, 129),
        (181, 54, 122),
        (229, 80, 100),
        (251, 135, 97),
        (254, 194, 135),
        (252, 253, 191),
    ),
    "turbo": (
        (48, 18, 59),
        (70, 107, 227),
        (40, 188, 235),
        (50, 242, 152),
        (164, 252, 60),
        (238, 207, 58),
        (251, 126, 33),
        (208, 47, 5),
        (122, 4, 3),
    ),
}

_LUT_CACHE: dict[str, np.ndarray] = {}


def _colormap_lut(name: str) -> np.ndarray:
    """Return a (256, 3) uint8 lookup table for `name`."""
    if name in _LUT_CACHE:
        return _LUT_CACHE[name]
    stops = np.array(_COLORMAP_STOPS[name], dtype=np.float32)
    src_x = np.linspace(0.0, 255.0, len(stops))
    dst_x = np.arange(256, dtype=np.float32)
    lut = np.stack([np.interp(dst_x, src_x, stops[:, ch]) for ch in range(3)], axis=-1)
    arr = np.clip(np.round(lut), 0, 255).astype(np.uint8)
    _LUT_CACHE[name] = arr
    return arr


def _colorize_depth_image(img: Image.Image, *, colormap: str, invert: bool) -> Image.Image:
    """Normalize a depth image to grayscale or a perceptually uniform RGB colormap."""
    gray = np.asarray(img.convert("L"), dtype=np.uint8)
    if invert:
        gray = 255 - gray
    if colormap == "grayscale":
        return Image.fromarray(gray, mode="L")
    lut = _colormap_lut(colormap)
    return Image.fromarray(lut[gray], mode="RGB")


def _draw_pose_skeleton(
    img: Image.Image,
    landmarks: list[dict[str, Any]],
    *,
    background: str = "original",
    min_visibility: float = 0.3,
) -> Image.Image:
    """Draw MediaPipe Pose skeleton connections and joints on the source image or a black canvas."""
    rgb = img.convert("RGB")
    canvas = Image.new("RGB", rgb.size, (0, 0, 0)) if background == "black" else rgb.copy()
    if not landmarks:
        return canvas
    draw = ImageDraw.Draw(canvas)
    w, h = canvas.size
    by_idx = {int(lm["index"]): lm for lm in landmarks if "index" in lm}
    line_w = max(2, int(round(min(w, h) / 160)))
    radius = max(3, int(round(min(w, h) / 110)))

    def _point(lm: dict[str, Any]) -> tuple[float, float] | None:
        vis = float(lm.get("visibility", 1.0))
        if vis < min_visibility:
            return None
        x = float(lm["x"]) * w
        y = float(lm["y"]) * h
        return x, y

    for a_idx, b_idx, color in MEDIAPIPE_POSE_CONNECTIONS:
        a = by_idx.get(a_idx)
        b = by_idx.get(b_idx)
        if a is None or b is None:
            continue
        pa, pb = _point(a), _point(b)
        if pa is not None and pb is not None:
            draw.line([pa, pb], fill=color, width=line_w)

    for lm in landmarks:
        pt = _point(lm)
        if pt is None:
            continue
        x, y = pt
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(255, 255, 255), outline=(20, 20, 20))
    return canvas


# --- media probing & subprocess helpers -------------------------------------------------------------------------


@dataclass(frozen=True)
class VideoMeta:
    width: int
    height: int
    fps: float
    duration_s: float
    has_audio: bool


def _run_subprocess(cmd: list[str], *, timeout: float = DEFAULT_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    try:
        proc = run_bounded(cmd, timeout=timeout, text=True)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{cmd[0]} timed out after {timeout:g}s") from exc
    except OutputLimitExceeded as exc:
        raise RuntimeError(f"{cmd[0]} output exceeded limit: {exc}") from exc
    except FileNotFoundError as exc:
        raise RuntimeError(f"{cmd[0]} is not installed") from exc
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-6:])
        raise RuntimeError(f"{cmd[0]} failed ({proc.returncode}): {tail}")
    return proc


def _ffmpeg(args: list[str], *, timeout: float = DEFAULT_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    try:
        exe = render_ffmpeg()
    except RenderError as exc:
        raise RuntimeError(str(exc)) from exc
    return _run_subprocess([exe, "-hide_banner", "-nostats", "-y", *args], timeout=timeout)


def _ffprobe_info(path: Path) -> dict[str, Any]:
    try:
        data = render_probe(path)
    except (RenderError, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ToolInputError([{"path": "inputs", "message": f"cannot read media metadata for {path.name}"}]) from exc
    if not isinstance(data, dict):
        raise ToolInputError([{"path": "inputs", "message": f"invalid media metadata for {path.name}"}])
    return data


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str:
        return 0.0
    if "/" in rate_str:
        num, _, den = rate_str.partition("/")
        try:
            n, d = float(num), float(den)
            return n / d if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


def _probe_video(path: Path, *, input_path: str = "inputs.video") -> VideoMeta:
    info = _ffprobe_info(path)
    streams = info.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        raise ToolInputError([{"path": input_path, "message": f"{path.name} has no video stream"}])
    width = int(vstream.get("width") or 0)
    height = int(vstream.get("height") or 0)
    fps = _parse_fps(vstream.get("avg_frame_rate")) or _parse_fps(vstream.get("r_frame_rate")) or 30.0
    fmt = info.get("format") or {}
    duration_raw = vstream.get("duration") or fmt.get("duration") or "0"
    try:
        duration_s = max(0.0, float(duration_raw))
    except (TypeError, ValueError):
        duration_s = 0.0
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return VideoMeta(width=width, height=height, fps=fps, duration_s=duration_s, has_audio=has_audio)


def _is_image_file(path: Path) -> bool:
    try:
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


def _detect_visual_kind(path: Path, *, input_path: str = "inputs.media") -> str:
    """Return 'image' or 'video' after verifying the file is readable."""
    if _is_image_file(path):
        return "image"
    try:
        _probe_video(path, input_path=input_path)
        return "video"
    except (ToolInputError, RuntimeError) as exc:
        raise ToolInputError(
            [{"path": input_path, "message": f"{path.name} is neither a readable image nor video"}]
        ) from exc


def _ffmpeg_has_filter(filter_name: str) -> bool:
    if shutil.which(FFMPEG) is None:
        return False
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and f" {filter_name} " in proc.stdout


def _atempo_chain(speed_factor: float) -> str:
    """Build a valid FFmpeg atempo filter chain for any positive speed_factor (each stage in [0.5, 2.0])."""
    stages: list[str] = []
    remaining = speed_factor
    while remaining < 0.5:
        stages.append("atempo=0.5")
        remaining /= 0.5
    while remaining > 2.0:
        stages.append("atempo=2.0")
        remaining /= 2.0
    stages.append(f"atempo={remaining:.6g}")
    return ",".join(stages)


# --- input & JSON-Schema validation helpers ---------------------------------------------------------------------


def _resolve_input(inputs: dict[str, Path], key: str, aliases: tuple[str, ...] = ()) -> Path:
    if not isinstance(inputs, dict):
        raise ToolInputError([{"path": "inputs", "message": "inputs must be a mapping"}])
    raw: Any = None
    found_key = key
    if key in inputs and inputs[key] is not None:
        raw = inputs[key]
    else:
        for alias in aliases:
            if alias in inputs and inputs[alias] is not None:
                raw = inputs[alias]
                found_key = alias
                break
    if raw is None:
        raise ToolInputError([{"path": f"inputs.{key}", "message": f"missing required input '{key}'"}])
    path = Path(raw)
    if not path.is_file():
        raise ToolInputError([{"path": f"inputs.{found_key}", "message": f"file not found: {path}"}])
    if path.stat().st_size == 0:
        raise ToolInputError([{"path": f"inputs.{found_key}", "message": f"file is empty: {path.name}"}])
    return path


def _validate_params_against_schema(params: dict[str, Any], schema: dict[str, Any]) -> list[dict[str, str]]:
    """Lightweight JSON Schema validator for tool params (no extra runtime dependency)."""
    if not isinstance(params, dict):
        return [{"path": "params", "message": "params must be a JSON object"}]
    errors: list[dict[str, str]] = []
    props = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        for k in sorted(set(params) - set(props)):
            errors.append({"path": f"params.{k}", "message": f"unknown parameter '{k}'"})
    for req in schema.get("required") or []:
        if req not in params:
            errors.append({"path": f"params.{req}", "message": f"missing required parameter '{req}'"})
    for k, val in params.items():
        if k not in props:
            continue
        spec = props[k]
        p = f"params.{k}"
        expected_type = spec.get("type")
        if expected_type == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                errors.append({"path": p, "message": "must be an integer"})
                continue
        elif expected_type == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                errors.append({"path": p, "message": "must be a finite number"})
                continue
        elif expected_type == "boolean":
            if not isinstance(val, bool):
                errors.append({"path": p, "message": "must be a boolean"})
                continue
        elif expected_type == "string":
            if not isinstance(val, str):
                errors.append({"path": p, "message": "must be a string"})
                continue
        if "enum" in spec and val not in spec["enum"]:
            allowed = ", ".join(repr(x) for x in spec["enum"])
            errors.append({"path": p, "message": f"must be one of: {allowed}"})
        if "minimum" in spec and isinstance(val, (int, float)) and not isinstance(val, bool) and val < spec["minimum"]:
            errors.append({"path": p, "message": f"must be >= {spec['minimum']}"})
        if "maximum" in spec and isinstance(val, (int, float)) and not isinstance(val, bool) and val > spec["maximum"]:
            errors.append({"path": p, "message": f"must be <= {spec['maximum']}"})
    return errors


# --- hosted provider helpers (Replicate / fal.ai) ---------------------------------------------------------------


def _encode_data_uri(path: Path, default_mime: str) -> str:
    size = path.stat().st_size
    if size > MAX_INLINE_UPLOAD_BYTES:
        raise RuntimeError(
            f"input {path.name} ({size} bytes) exceeds inline upload limit ({MAX_INLINE_UPLOAD_BYTES} bytes)"
        )
    mime, _ = mimetypes.guess_type(path.name)
    mime = mime or default_mime
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _extract_fal_url(result: Any, keys: tuple[str, ...] = ("video", "image", "audio", "depth", "output")) -> str | None:
    if isinstance(result, str):
        return result
    if not isinstance(result, dict):
        return None
    if isinstance(result.get("url"), str):
        return result["url"]
    for key in keys:
        val = result.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, dict) and isinstance(val.get("url"), str):
            return val["url"]
    for plural in ("images", "videos", "outputs", "files"):
        items = result.get(plural)
        if isinstance(items, list) and items:
            first = items[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict) and isinstance(first.get("url"), str):
                return first["url"]
    return None


def _hosted_keys() -> tuple[str, str, str]:
    settings = get_settings()
    return settings.replicate_api_token.strip(), settings.fal_api_key.strip(), settings.media_provider


def _pick_backend(
    requested: str,
    *,
    prefer_local: bool,
    local_ok: bool,
    local_reason: str,
) -> str:
    rep_token, fal_key, media_provider = _hosted_keys()
    if requested == "replicate":
        if not rep_token:
            raise RuntimeError("Replicate backend requested but VS_REPLICATE_API_TOKEN is not set")
        return "replicate"
    if requested == "fal":
        if not fal_key:
            raise RuntimeError("fal.ai backend requested but VS_FAL_API_KEY is not set")
        return "fal"
    if requested == "local":
        if not local_ok:
            raise RuntimeError(local_reason)
        return "local"
    # requested == "auto"
    if prefer_local and local_ok:
        return "local"
    if media_provider == "fal" and fal_key:
        return "fal"
    if rep_token:
        return "replicate"
    if fal_key:
        return "fal"
    if local_ok:
        return "local"
    raise RuntimeError(f"no backend available: set VS_REPLICATE_API_TOKEN or VS_FAL_API_KEY, or {local_reason}")


def _availability_report(*, prefer_local: bool, local_ok: bool, local_reason: str) -> tuple[bool, str]:
    rep_token, fal_key, _ = _hosted_keys()
    if (prefer_local and local_ok) or rep_token or fal_key or local_ok:
        return True, ""
    return False, f"set VS_REPLICATE_API_TOKEN or VS_FAL_API_KEY, or {local_reason}"


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _replicate_client(http_client: httpx.Client | None = None) -> ReplicateClient:
    settings = get_settings()
    return ReplicateClient(
        settings.replicate_api_token.strip(),
        client=http_client,
        timeout_s=settings.replicate_timeout_s,
    )


def _fal_client(http_client: httpx.Client | None = None) -> FalClient:
    settings = get_settings()
    return FalClient(
        settings.fal_api_key.strip(),
        client=http_client,
        timeout_s=settings.replicate_timeout_s,
    )


# --- Tool 1: video-upscale --------------------------------------------------------------------------------------


class VideoUpscaleTool(Tool):
    """Upscale a video (2x or 4x) with Real-ESRGAN (BSD-3-Clause) via hosted provider or local binary."""

    name: ClassVar[str] = "video-upscale"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = "Upscale video resolution (2x/4x) using Real-ESRGAN (BSD-3-Clause) hosted or local."
    inputs: ClassVar[dict[str, str]] = {"video": "video/*"}
    license: ClassVar[str] = "BSD-3-Clause (Real-ESRGAN)"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "scale": {
                "type": "integer",
                "enum": [2, 4],
                "default": 2,
                "description": "Upscale factor (2 or 4).",
            },
            "model": {
                "type": "string",
                "enum": ["realesrgan-x4plus", "realesrgan-x2plus", "realesrgan-anime", "realesr-general-x4v3"],
                "default": "realesrgan-x4plus",
                "description": "Real-ESRGAN model variant (all BSD-3-Clause).",
            },
            "face_enhance": {
                "type": "boolean",
                "default": False,
                "description": "Enable optional face restoration when supported by the backend.",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "replicate", "fal", "local"],
                "default": "auto",
                "description": "Execution backend: auto selects hosted Replicate/fal.ai, else local Real-ESRGAN.",
            },
        },
    }

    def __init__(self, *, http_client: httpx.Client | None = None) -> None:
        self._http_client = http_client

    def _local_available(self) -> tuple[bool, str]:
        if shutil.which("realesrgan-ncnn-vulkan") and shutil.which(FFMPEG):
            return True, ""
        return False, "install realesrgan-ncnn-vulkan + ffmpeg for local Real-ESRGAN upscaling"

    def available(self) -> tuple[bool, str]:
        local_ok, local_reason = self._local_available()
        return _availability_report(prefer_local=False, local_ok=local_ok, local_reason=local_reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        src = _resolve_input(inputs, "video", aliases=("media",))
        errors = _validate_params_against_schema(params, self.params_schema)
        if errors:
            raise ToolInputError(errors)
        _probe_video(src, input_path="inputs.video")

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        src = _resolve_input(inputs, "video", aliases=("media",))
        meta = _probe_video(src, input_path="inputs.video")
        scale = int(params.get("scale", 2))
        model = str(params.get("model", "realesrgan-x4plus"))
        face_enhance = bool(params.get("face_enhance", False))
        requested_backend = str(params.get("backend", "auto"))

        local_ok, local_reason = self._local_available()
        backend = _pick_backend(requested_backend, prefer_local=False, local_ok=local_ok, local_reason=local_reason)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{src.stem}_upscaled_{scale}x.mp4"

        if backend == "replicate":
            rep_model = os.environ.get("VS_TOOL_UPSCALE_REPLICATE_MODEL", DEFAULT_UPSCALE_REPLICATE_MODEL)
            with _replicate_client(self._http_client) as client:
                output = client.run(
                    rep_model,
                    {
                        "video_path": _encode_data_uri(src, "video/mp4"),
                        "scale": scale,
                        "model_name": model,
                        "face_enhance": face_enhance,
                    },
                )
                urls = output_urls(output)
                if not urls:
                    raise ProviderError("Replicate video-upscale returned no output URL", retryable=False)
                client.download(urls[0], out_path, MAX_VIDEO_BYTES)
        elif backend == "fal":
            fal_model = os.environ.get("VS_TOOL_UPSCALE_FAL_MODEL", DEFAULT_UPSCALE_FAL_MODEL)
            with _fal_client(self._http_client) as client:
                result = client.run(
                    fal_model,
                    {
                        "video_url": _encode_data_uri(src, "video/mp4"),
                        "scale": scale,
                    },
                )
                url = _extract_fal_url(result, ("video", "output"))
                if not url:
                    raise ProviderError("fal.ai video-upscale returned no video URL", retryable=False)
                client.download(url, out_path, MAX_VIDEO_BYTES)
        else:
            self._run_local_ncnn(src, out_path, meta=meta, scale=scale, model=model)

        out_meta = _probe_video(out_path, input_path="output.video")
        return ToolOutput(
            files=[out_path],
            data={
                "backend": backend,
                "model": model,
                "scale": scale,
                "face_enhance": face_enhance,
                "license": self.license,
                "input_resolution": [meta.width, meta.height],
                "output_resolution": [out_meta.width, out_meta.height],
            },
        )

    def _run_local_ncnn(self, src: Path, dst: Path, *, meta: VideoMeta, scale: int, model: str) -> None:
        ncnn_model = {
            "realesrgan-x4plus": "realesrgan-x4plus",
            "realesrgan-x2plus": "realesr-animevideov3",
            "realesrgan-anime": "realesrgan-x4plus-anime",
            "realesr-general-x4v3": "realesr-general-x4v3",
        }.get(model, "realesrgan-x4plus")
        with tempfile.TemporaryDirectory(prefix="vs-upscale-") as tmpname:
            tmp = Path(tmpname)
            in_frames = tmp / "in"
            out_frames = tmp / "out"
            in_frames.mkdir()
            out_frames.mkdir()
            _ffmpeg(["-i", str(src), "-qscale:v", "1", str(in_frames / "frame_%06d.png")])
            _run_subprocess(
                [
                    "realesrgan-ncnn-vulkan",
                    "-i",
                    str(in_frames),
                    "-o",
                    str(out_frames),
                    "-n",
                    ncnn_model,
                    "-s",
                    str(scale),
                    "-f",
                    "png",
                ]
            )
            cmd = ["-framerate", f"{meta.fps:.6g}", "-i", str(out_frames / "frame_%06d.png")]
            if meta.has_audio:
                cmd += ["-i", str(src), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy"]
            else:
                cmd += ["-map", "0:v:0", "-an"]
            cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
            _ffmpeg(cmd)


# --- Tool 2: frame-interpolate ----------------------------------------------------------------------------------


class FrameInterpolateTool(Tool):
    """Interpolate video frames (2x/4x, target FPS, or slow-motion) with RIFE (MIT) or local FFmpeg fallback."""

    name: ClassVar[str] = "frame-interpolate"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = (
        "Interpolate video frames (2x/4x, target FPS, or slow-motion) with RIFE (MIT) or local CPU."
    )
    inputs: ClassVar[dict[str, str]] = {"video": "video/*"}
    license: ClassVar[str] = "MIT (RIFE / Practical-RIFE)"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "multiplier": {
                "type": "integer",
                "enum": [2, 4],
                "description": "Frame-rate multiplier (2 or 4). Mutually exclusive with target_fps.",
            },
            "target_fps": {
                "type": "number",
                "minimum": 1.0,
                "maximum": 240.0,
                "description": "Explicit target output FPS. Mutually exclusive with multiplier.",
            },
            "slow_motion": {
                "type": "number",
                "minimum": 1.0,
                "maximum": 8.0,
                "default": 1.0,
                "description": "Slow-motion stretch factor (1.0 = original speed, 2.0 = half speed).",
            },
            "keep_audio": {
                "type": "boolean",
                "default": True,
                "description": "Keep audio track (time-stretched when slow_motion > 1.0); false strips audio.",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "replicate", "fal", "local"],
                "default": "auto",
                "description": "Execution backend: auto selects hosted Replicate/fal.ai RIFE, else local CPU.",
            },
        },
    }

    def __init__(self, *, http_client: httpx.Client | None = None) -> None:
        self._http_client = http_client

    def _local_available(self) -> tuple[bool, str]:
        if shutil.which(FFMPEG) is not None:
            return True, ""
        return False, "install ffmpeg (or rife-ncnn-vulkan) for local frame interpolation"

    def available(self) -> tuple[bool, str]:
        local_ok, local_reason = self._local_available()
        return _availability_report(prefer_local=False, local_ok=local_ok, local_reason=local_reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        src = _resolve_input(inputs, "video", aliases=("media",))
        errors = _validate_params_against_schema(params, self.params_schema)
        if isinstance(params, dict) and "multiplier" in params and "target_fps" in params:
            errors.append({"path": "params.target_fps", "message": "specify either multiplier or target_fps, not both"})
        if errors:
            raise ToolInputError(errors)
        _probe_video(src, input_path="inputs.video")

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        src = _resolve_input(inputs, "video", aliases=("media",))
        meta = _probe_video(src, input_path="inputs.video")
        slow_motion = float(params.get("slow_motion", 1.0))
        keep_audio = bool(params.get("keep_audio", True))
        requested_backend = str(params.get("backend", "auto"))

        if "target_fps" in params:
            target_fps = float(params["target_fps"])
            multiplier = max(2, min(4, int(round(target_fps / max(meta.fps, 1.0)))))
        else:
            multiplier = int(params.get("multiplier", 2))
            target_fps = round(meta.fps * multiplier, 3)

        local_ok, local_reason = self._local_available()
        backend = _pick_backend(requested_backend, prefer_local=False, local_ok=local_ok, local_reason=local_reason)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{src.stem}_interp.mp4"

        used_engine = "rife"
        if backend == "replicate":
            rep_model = os.environ.get("VS_TOOL_INTERPOLATE_REPLICATE_MODEL", DEFAULT_INTERPOLATE_REPLICATE_MODEL)
            with _replicate_client(self._http_client) as client:
                output = client.run(
                    rep_model,
                    {
                        "video": _encode_data_uri(src, "video/mp4"),
                        "fps": int(round(target_fps)),
                        "multiplier": multiplier,
                        "slow_motion": slow_motion,
                        "keep_audio": keep_audio,
                    },
                )
                urls = output_urls(output)
                if not urls:
                    raise ProviderError("Replicate frame-interpolate returned no output URL", retryable=False)
                client.download(urls[0], out_path, MAX_VIDEO_BYTES)
        elif backend == "fal":
            fal_model = os.environ.get("VS_TOOL_INTERPOLATE_FAL_MODEL", DEFAULT_INTERPOLATE_FAL_MODEL)
            with _fal_client(self._http_client) as client:
                result = client.run(
                    fal_model,
                    {
                        "video_url": _encode_data_uri(src, "video/mp4"),
                        "num_frames": multiplier,
                        "target_fps": target_fps,
                        "slow_motion": slow_motion,
                    },
                )
                url = _extract_fal_url(result, ("video", "output"))
                if not url:
                    raise ProviderError("fal.ai frame-interpolate returned no video URL", retryable=False)
                client.download(url, out_path, MAX_VIDEO_BYTES)
        else:
            used_engine = self._run_local(
                src,
                out_path,
                meta=meta,
                target_fps=target_fps,
                slow_motion=slow_motion,
                keep_audio=keep_audio,
            )

        out_meta = _probe_video(out_path, input_path="output.video")
        return ToolOutput(
            files=[out_path],
            data={
                "backend": backend,
                "engine": used_engine,
                "license": self.license if used_engine == "rife" else "LGPL-2.1-or-later (FFmpeg minterpolate)",
                "input_fps": round(meta.fps, 3),
                "output_fps": round(out_meta.fps, 3),
                "input_duration_s": round(meta.duration_s, 3),
                "output_duration_s": round(out_meta.duration_s, 3),
                "slow_motion": slow_motion,
                "keep_audio": keep_audio,
            },
        )

    def _run_local(
        self,
        src: Path,
        dst: Path,
        *,
        meta: VideoMeta,
        target_fps: float,
        slow_motion: float,
        keep_audio: bool,
    ) -> str:
        # Use FFmpeg motion-compensated interpolation (minterpolate) on CPU.
        if slow_motion > 1.0:
            interp_fps = min(240.0, target_fps * slow_motion)
            vf = (
                f"minterpolate=fps={interp_fps:.6g}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1,"
                f"setpts={slow_motion:.6g}*PTS,fps={target_fps:.6g}"
            )
        else:
            vf = f"minterpolate=fps={target_fps:.6g}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"

        cmd = ["-i", str(src), "-vf", vf, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        if keep_audio and meta.has_audio:
            if slow_motion > 1.0:
                cmd += ["-af", _atempo_chain(1.0 / slow_motion), "-c:a", "aac", "-b:a", "192k"]
            else:
                cmd += ["-c:a", "copy"]
        else:
            cmd += ["-an"]
        cmd.append(str(dst))
        _ffmpeg(cmd)
        return "ffmpeg-minterpolate"


# --- Tool 3: depth-map ------------------------------------------------------------------------------------------


class DepthMapTool(Tool):
    """Estimate monocular depth maps for images or videos using Depth Anything V2 Small (Apache-2.0) or MiDaS (MIT)."""

    name: ClassVar[str] = "depth-map"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Generate grayscale or colormapped depth maps for images and videos using Depth Anything V2 Small "
        "(Apache-2.0) or MiDaS (MIT)."
    )
    inputs: ClassVar[dict[str, str]] = {"media": "image/*,video/*"}
    license: ClassVar[str] = "Apache-2.0 (Depth Anything V2 Small) / MIT (MiDaS)"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "model": {
                "type": "string",
                "enum": ["depth-anything-v2-small", "midas-v21-small", "midas-dpt-hybrid"],
                "default": "depth-anything-v2-small",
                "description": (
                    "Commercially licensed depth model ONLY: depth-anything-v2-small (Apache-2.0), "
                    "midas-v21-small (MIT), or midas-dpt-hybrid (MIT). Depth Anything V2 Base/Large are forbidden."
                ),
            },
            "colormap": {
                "type": "string",
                "enum": ["grayscale", "inferno", "viridis", "plasma", "magma", "turbo"],
                "default": "grayscale",
                "description": "Depth visualization palette.",
            },
            "invert": {
                "type": "boolean",
                "default": False,
                "description": "Invert near/far depth shading.",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "replicate", "fal", "local"],
                "default": "auto",
                "description": (
                    "Execution backend: auto selects hosted Replicate/fal.ai, else local transformers/torch."
                ),
            },
        },
    }

    def __init__(self, *, http_client: httpx.Client | None = None) -> None:
        self._http_client = http_client

    def _local_available(self) -> tuple[bool, str]:
        if _module_available("torch") and _module_available("transformers"):
            return True, ""
        return False, "install torch and transformers for local Depth Anything V2 Small / MiDaS inference"

    def available(self) -> tuple[bool, str]:
        local_ok, local_reason = self._local_available()
        return _availability_report(prefer_local=False, local_ok=local_ok, local_reason=local_reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        src = _resolve_input(inputs, "media", aliases=("image", "video"))
        if isinstance(params, dict):
            raw_model = params.get("model")
            if isinstance(raw_model, str) and raw_model.lower() in FORBIDDEN_DEPTH_MODELS:
                raise ToolInputError(
                    [
                        {
                            "path": "params.model",
                            "message": (
                                f"model '{raw_model}' is non-commercial (CC-BY-NC-4.0) and forbidden; "
                                "use 'depth-anything-v2-small' (Apache-2.0) or MiDaS (MIT)"
                            ),
                        }
                    ]
                )
        errors = _validate_params_against_schema(params, self.params_schema)
        if errors:
            raise ToolInputError(errors)
        _detect_visual_kind(src, input_path="inputs.media")

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        src = _resolve_input(inputs, "media", aliases=("image", "video"))
        media_kind = _detect_visual_kind(src, input_path="inputs.media")
        model = str(params.get("model", "depth-anything-v2-small"))
        colormap = str(params.get("colormap", "grayscale"))
        invert = bool(params.get("invert", False))
        requested_backend = str(params.get("backend", "auto"))

        local_ok, local_reason = self._local_available()
        backend = _pick_backend(requested_backend, prefer_local=False, local_ok=local_ok, local_reason=local_reason)
        out_dir.mkdir(parents=True, exist_ok=True)

        if media_kind == "image":
            out_path = out_dir / f"{src.stem}_depth.png"
            raw_img = self._infer_depth_image(src, backend=backend, model=model)
            final_img = _colorize_depth_image(raw_img, colormap=colormap, invert=invert)
            final_img.save(out_path, format="PNG")
            width, height = final_img.size
            frames_processed = 1
        else:
            out_path = out_dir / f"{src.stem}_depth.mp4"
            width, height, frames_processed = self._infer_depth_video(
                src, out_path, backend=backend, model=model, colormap=colormap, invert=invert
            )

        return ToolOutput(
            files=[out_path],
            data={
                "media_kind": media_kind,
                "backend": backend,
                "model": model,
                "license": DEPTH_MODEL_LICENSES[model],
                "colormap": colormap,
                "invert": invert,
                "resolution": [width, height],
                "frames_processed": frames_processed,
            },
        )

    def _infer_depth_image(self, src: Path, *, backend: str, model: str) -> Image.Image:
        if backend == "replicate":
            rep_model = os.environ.get("VS_TOOL_DEPTH_REPLICATE_MODEL", DEFAULT_DEPTH_REPLICATE_MODEL)
            with _replicate_client(self._http_client) as client:
                payload: dict[str, Any] = {
                    "image": _encode_data_uri(src, "image/png"),
                    "model_size": "Small",  # Strictly pin Small (Apache-2.0); never Base/Large.
                    "model": model,
                }
                output = client.run(rep_model, payload)
                urls = output_urls(output)
                if not urls:
                    raise ProviderError("Replicate depth-map returned no output URL", retryable=False)
                with tempfile.TemporaryDirectory(prefix="vs-depth-") as tmpname:
                    raw_path = Path(tmpname) / "depth.png"
                    client.download(urls[0], raw_path, MAX_IMAGE_BYTES)
                    with Image.open(raw_path) as img:
                        return img.convert("L").copy()
        if backend == "fal":
            fal_model = os.environ.get("VS_TOOL_DEPTH_FAL_MODEL", DEFAULT_DEPTH_FAL_MODEL)
            with _fal_client(self._http_client) as client:
                result = client.run(
                    fal_model,
                    {
                        "image_url": _encode_data_uri(src, "image/png"),
                        "model": model,
                        "model_size": "Small",
                    },
                )
                url = _extract_fal_url(result, ("image", "depth", "output"))
                if not url:
                    raise ProviderError("fal.ai depth-map returned no image URL", retryable=False)
                with tempfile.TemporaryDirectory(prefix="vs-depth-") as tmpname:
                    raw_path = Path(tmpname) / "depth.png"
                    client.download(url, raw_path, MAX_IMAGE_BYTES)
                    with Image.open(raw_path) as img:
                        return img.convert("L").copy()
        return self._infer_depth_image_local(src, model=model)

    def _infer_depth_image_local(self, src: Path, *, model: str) -> Image.Image:
        from transformers import pipeline  # type: ignore[import-not-found]

        hf_repo = {
            "depth-anything-v2-small": "depth-anything/Depth-Anything-V2-Small-hf",
            "midas-v21-small": "Intel/dpt-swinv2-tiny-256",
            "midas-dpt-hybrid": "Intel/dpt-hybrid-midas",
        }[model]
        pipe = pipeline(task="depth-estimation", model=hf_repo)
        with Image.open(src) as img:
            result = pipe(img.convert("RGB"))
        depth_img = result["depth"]
        return depth_img.convert("L").copy()

    def _infer_depth_video(
        self,
        src: Path,
        dst: Path,
        *,
        backend: str,
        model: str,
        colormap: str,
        invert: bool,
    ) -> tuple[int, int, int]:
        meta = _probe_video(src, input_path="inputs.media")
        with tempfile.TemporaryDirectory(prefix="vs-depth-vid-") as tmpname:
            tmp = Path(tmpname)
            in_dir = tmp / "in"
            out_dir = tmp / "out"
            in_dir.mkdir()
            out_dir.mkdir()
            _ffmpeg(["-i", str(src), str(in_dir / "frame_%06d.png")])
            frames = sorted(in_dir.glob("frame_*.png"))
            if not frames:
                raise RuntimeError(f"no video frames decoded from {src.name}")
            width, height = meta.width, meta.height
            for frame_path in frames:
                raw_depth = self._infer_depth_image(frame_path, backend=backend, model=model)
                colored = _colorize_depth_image(raw_depth, colormap=colormap, invert=invert).convert("RGB")
                width, height = colored.size
                colored.save(out_dir / frame_path.name, format="PNG")
            _ffmpeg(
                [
                    "-framerate",
                    f"{meta.fps:.6g}",
                    "-i",
                    str(out_dir / "frame_%06d.png"),
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-an",
                    str(dst),
                ]
            )
            return width, height, len(frames)


# --- Tool 4: pose-map -------------------------------------------------------------------------------------------


class PoseMapTool(Tool):
    """Detect body pose with MediaPipe Pose (Apache-2.0) on images or videos: skeleton overlay + keypoints JSON."""

    name: ClassVar[str] = "pose-map"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Detect body pose landmarks and render skeleton overlay plus keypoints JSON using MediaPipe Pose (Apache-2.0)."
    )
    inputs: ClassVar[dict[str, str]] = {"media": "image/*,video/*"}
    license: ClassVar[str] = "Apache-2.0 (MediaPipe Pose)"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "background": {
                "type": "string",
                "enum": ["original", "black"],
                "default": "original",
                "description": "Overlay skeleton onto the original media or onto a black canvas.",
            },
            "model_complexity": {
                "type": "integer",
                "enum": [0, 1, 2],
                "default": 1,
                "description": "MediaPipe Pose model complexity (0=Lite, 1=Full, 2=Heavy; all Apache-2.0).",
            },
            "min_detection_confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.5,
                "description": "Minimum pose detection confidence threshold.",
            },
            "min_tracking_confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.5,
                "description": "Minimum pose tracking confidence threshold (videos).",
            },
            "draw_skeleton": {
                "type": "boolean",
                "default": True,
                "description": "Render skeleton overlay image/video alongside the keypoints JSON.",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "local", "replicate", "fal"],
                "default": "auto",
                "description": "Execution backend: auto prefers local MediaPipe CPU when installed, else hosted.",
            },
        },
    }

    def __init__(self, *, http_client: httpx.Client | None = None) -> None:
        self._http_client = http_client

    def _local_available(self) -> tuple[bool, str]:
        if _module_available("mediapipe"):
            return True, ""
        return False, "install mediapipe (Apache-2.0) for local CPU pose estimation"

    def available(self) -> tuple[bool, str]:
        local_ok, local_reason = self._local_available()
        return _availability_report(prefer_local=True, local_ok=local_ok, local_reason=local_reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        src = _resolve_input(inputs, "media", aliases=("image", "video"))
        errors = _validate_params_against_schema(params, self.params_schema)
        if errors:
            raise ToolInputError(errors)
        _detect_visual_kind(src, input_path="inputs.media")

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        src = _resolve_input(inputs, "media", aliases=("image", "video"))
        media_kind = _detect_visual_kind(src, input_path="inputs.media")
        background = str(params.get("background", "original"))
        complexity = int(params.get("model_complexity", 1))
        min_det = float(params.get("min_detection_confidence", 0.5))
        min_trk = float(params.get("min_tracking_confidence", 0.5))
        draw_skeleton = bool(params.get("draw_skeleton", True))
        requested_backend = str(params.get("backend", "auto"))

        local_ok, local_reason = self._local_available()
        backend = _pick_backend(requested_backend, prefer_local=True, local_ok=local_ok, local_reason=local_reason)
        out_dir.mkdir(parents=True, exist_ok=True)
        keypoints_path = out_dir / f"{src.stem}_pose.json"
        overlay_path: Path | None = None

        if media_kind == "image":
            with Image.open(src) as img:
                rgb = img.convert("RGB")
                width, height = rgb.size
            landmarks = self._detect_image_landmarks(
                src,
                backend=backend,
                complexity=complexity,
                min_det=min_det,
                min_trk=min_trk,
            )
            frame_records = [
                {
                    "frame_index": 0,
                    "timestamp_ms": 0,
                    "detected": bool(landmarks),
                    "landmarks": landmarks,
                }
            ]
            if draw_skeleton:
                overlay_path = out_dir / f"{src.stem}_pose.png"
                with Image.open(src) as img:
                    rendered = _draw_pose_skeleton(img, landmarks, background=background)
                    rendered.save(overlay_path, format="PNG")
            fps: float | None = None
        else:
            meta = _probe_video(src, input_path="inputs.media")
            width, height, fps = meta.width, meta.height, meta.fps
            overlay_path = (out_dir / f"{src.stem}_pose.mp4") if draw_skeleton else None
            frame_records = self._process_video(
                src,
                overlay_path,
                meta=meta,
                backend=backend,
                background=background,
                complexity=complexity,
                min_det=min_det,
                min_trk=min_trk,
            )

        payload = {
            "media_kind": media_kind,
            "model": "mediapipe-pose",
            "license": self.license,
            "backend": backend,
            "width": width,
            "height": height,
            "fps": round(fps, 3) if fps is not None else None,
            "landmark_names": list(MEDIAPIPE_LANDMARK_NAMES),
            "frames": frame_records,
        }
        keypoints_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        files = [overlay_path, keypoints_path] if overlay_path is not None else [keypoints_path]
        frames_detected = sum(1 for f in frame_records if f["detected"])
        return ToolOutput(
            files=files,
            data={
                "media_kind": media_kind,
                "backend": backend,
                "model": "mediapipe-pose",
                "license": self.license,
                "background": background,
                "frames_processed": len(frame_records),
                "frames_detected": frames_detected,
                "keypoints_file": keypoints_path.name,
                "overlay_file": overlay_path.name if overlay_path is not None else None,
            },
        )

    def _detect_image_landmarks(
        self,
        src: Path,
        *,
        backend: str,
        complexity: int,
        min_det: float,
        min_trk: float,
    ) -> list[dict[str, Any]]:
        if backend == "local":
            return self._detect_local_mediapipe(src, complexity=complexity, min_det=min_det, min_trk=min_trk)
        if backend == "replicate":
            rep_model = os.environ.get("VS_TOOL_POSE_REPLICATE_MODEL", DEFAULT_POSE_REPLICATE_MODEL)
            with _replicate_client(self._http_client) as client:
                output = client.run(
                    rep_model,
                    {
                        "image": _encode_data_uri(src, "image/png"),
                        "model_complexity": complexity,
                        "min_detection_confidence": min_det,
                    },
                )
            return self._parse_hosted_landmarks(output)
        fal_model = os.environ.get("VS_TOOL_POSE_FAL_MODEL", DEFAULT_POSE_FAL_MODEL)
        with _fal_client(self._http_client) as client:
            result = client.run(
                fal_model,
                {
                    "image_url": _encode_data_uri(src, "image/png"),
                    "model_complexity": complexity,
                    "min_detection_confidence": min_det,
                },
            )
        return self._parse_hosted_landmarks(result)

    def _detect_local_mediapipe(
        self, src: Path, *, complexity: int, min_det: float, min_trk: float
    ) -> list[dict[str, Any]]:
        import mediapipe as mp  # type: ignore[import-not-found]

        with Image.open(src) as img:
            arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
        with mp.solutions.pose.Pose(
            static_image_mode=True,
            model_complexity=complexity,
            min_detection_confidence=min_det,
            min_tracking_confidence=min_trk,
        ) as pose:
            res = pose.process(arr)
        if not res.pose_landmarks:
            return []
        landmarks: list[dict[str, Any]] = []
        for idx, lm in enumerate(res.pose_landmarks.landmark):
            name = MEDIAPIPE_LANDMARK_NAMES[idx] if idx < len(MEDIAPIPE_LANDMARK_NAMES) else f"landmark_{idx}"
            landmarks.append(
                {
                    "index": idx,
                    "name": name,
                    "x": round(float(lm.x), 6),
                    "y": round(float(lm.y), 6),
                    "z": round(float(lm.z), 6),
                    "visibility": round(float(getattr(lm, "visibility", 1.0)), 6),
                }
            )
        return landmarks

    def _parse_hosted_landmarks(self, output: Any) -> list[dict[str, Any]]:
        raw: Any = output
        if isinstance(output, dict):
            raw = output.get("landmarks") or output.get("keypoints") or output.get("pose_landmarks") or []
        if not isinstance(raw, list):
            return []
        landmarks: list[dict[str, Any]] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            lm_idx = int(item.get("index", idx))
            default_name = (
                MEDIAPIPE_LANDMARK_NAMES[lm_idx]
                if 0 <= lm_idx < len(MEDIAPIPE_LANDMARK_NAMES)
                else f"landmark_{lm_idx}"
            )
            landmarks.append(
                {
                    "index": lm_idx,
                    "name": str(item.get("name") or default_name),
                    "x": round(float(item.get("x", 0.0)), 6),
                    "y": round(float(item.get("y", 0.0)), 6),
                    "z": round(float(item.get("z", 0.0)), 6),
                    "visibility": round(float(item.get("visibility", item.get("score", 1.0))), 6),
                }
            )
        return landmarks

    def _process_video(
        self,
        src: Path,
        overlay_path: Path | None,
        *,
        meta: VideoMeta,
        backend: str,
        background: str,
        complexity: int,
        min_det: float,
        min_trk: float,
    ) -> list[dict[str, Any]]:
        with tempfile.TemporaryDirectory(prefix="vs-pose-vid-") as tmpname:
            tmp = Path(tmpname)
            in_dir = tmp / "in"
            out_dir = tmp / "out"
            in_dir.mkdir()
            out_dir.mkdir()
            _ffmpeg(["-i", str(src), str(in_dir / "frame_%06d.png")])
            frames = sorted(in_dir.glob("frame_*.png"))
            if not frames:
                raise RuntimeError(f"no video frames decoded from {src.name}")

            records: list[dict[str, Any]] = []
            for idx, frame_path in enumerate(frames):
                landmarks = self._detect_image_landmarks(
                    frame_path,
                    backend=backend,
                    complexity=complexity,
                    min_det=min_det,
                    min_trk=min_trk,
                )
                ts_ms = round(idx * 1000.0 / max(meta.fps, 1.0))
                records.append(
                    {
                        "frame_index": idx,
                        "timestamp_ms": ts_ms,
                        "detected": bool(landmarks),
                        "landmarks": landmarks,
                    }
                )
                if overlay_path is not None:
                    with Image.open(frame_path) as img:
                        rendered = _draw_pose_skeleton(img, landmarks, background=background)
                        rendered.save(out_dir / frame_path.name, format="PNG")

            if overlay_path is not None:
                _ffmpeg(
                    [
                        "-framerate",
                        f"{meta.fps:.6g}",
                        "-i",
                        str(out_dir / "frame_%06d.png"),
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-movflags",
                        "+faststart",
                        "-an",
                        str(overlay_path),
                    ]
                )
            return records


# --- Tool 5: noise-remove ---------------------------------------------------------------------------------------


class NoiseRemoveTool(Tool):
    """Remove background noise from an audio file or a video's audio track (RNNoise / DeepFilterNet / audio_fx)."""

    name: ClassVar[str] = "noise-remove"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Denoise audio files or video audio tracks with RNNoise (BSD-3 via ffmpeg arnndn), "
        "DeepFilterNet (MIT/Apache-2.0), or studio.audio_fx / ffmpeg afftdn."
    )
    inputs: ClassVar[dict[str, str]] = {"media": "audio/*,video/*"}
    license: ClassVar[str] = "BSD-3-Clause (RNNoise) / MIT OR Apache-2.0 (DeepFilterNet)"
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "engine": {
                "type": "string",
                "enum": ["auto", "arnndn", "deepfilternet", "afftdn"],
                "default": "auto",
                "description": (
                    "Denoising engine: auto selects arnndn (if RNNoise .rnnn model configured), "
                    "deepfilternet (if installed locally or hosted), else ffmpeg afftdn / studio.audio_fx."
                ),
            },
            "strength": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.85,
                "description": "Noise reduction strength (0.0 = bypass, 1.0 = maximum reduction).",
            },
            "model_path": {
                "type": "string",
                "description": "Path to a local RNNoise .rnnn model file for ffmpeg arnndn.",
            },
            "normalize": {
                "type": "boolean",
                "default": False,
                "description": "Also apply two-pass EBU R128 loudness normalization via studio.audio_fx.",
            },
            "speech_eq": {
                "type": "boolean",
                "default": False,
                "description": "Also apply studio.audio_fx high-pass (80 Hz) and speech EQ.",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "local", "replicate", "fal"],
                "default": "auto",
                "description": "Execution backend: CPU local path by default; replicate/fal run hosted DeepFilterNet.",
            },
        },
    }

    def __init__(self, *, http_client: httpx.Client | None = None) -> None:
        self._http_client = http_client

    def _local_available(self) -> tuple[bool, str]:
        if shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None:
            return True, ""
        return False, "install ffmpeg and ffprobe for local noise removal"

    def available(self) -> tuple[bool, str]:
        local_ok, local_reason = self._local_available()
        return _availability_report(prefer_local=True, local_ok=local_ok, local_reason=local_reason)

    def _resolve_rnnoise_model(self, params: dict[str, Any]) -> Path | None:
        raw = params.get("model_path") or os.environ.get("VS_RNNOISE_MODEL", "")
        if not raw:
            return None
        return Path(str(raw))

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        src = _resolve_input(inputs, "media", aliases=("audio", "video"))
        errors = _validate_params_against_schema(params, self.params_schema)
        if isinstance(params, dict):
            engine = params.get("engine", "auto")
            backend = params.get("backend", "auto")
            model_path = self._resolve_rnnoise_model(params)
            if engine == "arnndn" and backend in ("auto", "local"):
                if model_path is None:
                    errors.append(
                        {
                            "path": "params.model_path",
                            "message": "arnndn requires model_path or VS_RNNOISE_MODEL pointing to a .rnnn model file",
                        }
                    )
                elif not model_path.is_file():
                    errors.append(
                        {
                            "path": "params.model_path",
                            "message": f"RNNoise model file not found: {model_path}",
                        }
                    )
            elif "model_path" in params and model_path is not None and not model_path.is_file():
                errors.append({"path": "params.model_path", "message": f"RNNoise model file not found: {model_path}"})
        if errors:
            raise ToolInputError(errors)
        # Verify the input actually contains an audio stream (reusing studio.audio_fx).
        try:
            audio_fx._audio_stream(src)
        except audio_fx.AudioFxError as exc:
            raise ToolInputError([{"path": "inputs.media", "message": str(exc)}]) from exc

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        src = _resolve_input(inputs, "media", aliases=("audio", "video"))
        engine_req = str(params.get("engine", "auto"))
        strength = float(params.get("strength", 0.85))
        normalize = bool(params.get("normalize", False))
        speech_eq = bool(params.get("speech_eq", False))
        backend_req = str(params.get("backend", "auto"))

        streams = audio_fx._streams(src)
        audio_stream = next(s for s in streams if s.get("codec_type") == "audio")
        has_video = any(s.get("codec_type") == "video" for s in streams)
        sample_rate = audio_stream.get("sample_rate")

        suffix = src.suffix.lower()
        if suffix not in audio_fx._AUDIO_CODECS:
            suffix = ".mp4" if has_video else ".wav"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{src.stem}_denoised{suffix}"

        before_loudness = audio_fx.measure_loudness(src)
        rnnoise_model = self._resolve_rnnoise_model(params)

        used_backend = "local"
        used_engine = engine_req
        used_license = self.license

        if backend_req in ("replicate", "fal"):
            used_backend = _pick_backend(backend_req, prefer_local=False, local_ok=False, local_reason="")
            used_engine = "deepfilternet"
            used_license = "MIT OR Apache-2.0 (DeepFilterNet)"
            self._run_hosted_deepfilternet(
                src,
                out_path,
                backend=used_backend,
                has_video=has_video,
                suffix=suffix,
                sample_rate=sample_rate,
            )
        else:
            if engine_req == "auto":
                if rnnoise_model is not None and rnnoise_model.is_file() and _ffmpeg_has_filter("arnndn"):
                    used_engine = "arnndn"
                elif _module_available("df") or shutil.which("deepFilter") is not None:
                    used_engine = "deepfilternet"
                else:
                    used_engine = "afftdn"

            if used_engine == "arnndn":
                if rnnoise_model is None or not rnnoise_model.is_file():
                    raise RuntimeError("arnndn requires an RNNoise .rnnn model file")
                if not _ffmpeg_has_filter("arnndn"):
                    raise RuntimeError("installed ffmpeg was not built with the arnndn filter")
                used_license = "BSD-3-Clause (RNNoise via FFmpeg arnndn)"
                self._run_arnndn(
                    src,
                    out_path,
                    model_path=rnnoise_model,
                    strength=strength,
                    speech_eq=speech_eq,
                    normalize=normalize,
                    has_video=has_video,
                    suffix=suffix,
                    sample_rate=sample_rate,
                )
            elif used_engine == "deepfilternet":
                if _module_available("df") or shutil.which("deepFilter") is not None:
                    used_license = "MIT OR Apache-2.0 (DeepFilterNet)"
                    self._run_local_deepfilternet(
                        src,
                        out_path,
                        has_video=has_video,
                        suffix=suffix,
                        sample_rate=sample_rate,
                    )
                else:
                    rep_token, fal_key, _ = _hosted_keys()
                    if backend_req == "auto" and (rep_token or fal_key):
                        used_backend = _pick_backend(
                            "auto",
                            prefer_local=False,
                            local_ok=False,
                            local_reason="install deepfilternet for local DeepFilterNet",
                        )
                        used_license = "MIT OR Apache-2.0 (DeepFilterNet)"
                        self._run_hosted_deepfilternet(
                            src,
                            out_path,
                            backend=used_backend,
                            has_video=has_video,
                            suffix=suffix,
                            sample_rate=sample_rate,
                        )
                    else:
                        raise RuntimeError(
                            "DeepFilterNet is not installed locally (pip install deepfilternet) and no hosted "
                            "provider key (VS_REPLICATE_API_TOKEN / VS_FAL_API_KEY) is set"
                        )
            else:
                used_engine = "afftdn"
                used_license = "LGPL-2.1-or-later (FFmpeg afftdn / studio.audio_fx)"
                self._run_afftdn(
                    src,
                    out_path,
                    strength=strength,
                    normalize=normalize,
                    speech_eq=speech_eq,
                    has_video=has_video,
                    suffix=suffix,
                    sample_rate=sample_rate,
                )

        after_loudness = audio_fx.measure_loudness(out_path)
        return ToolOutput(
            files=[out_path],
            data={
                "engine": used_engine,
                "backend": used_backend,
                "license": used_license,
                "has_video": has_video,
                "strength": strength,
                "normalize": normalize,
                "speech_eq": speech_eq,
                "loudness_before_lufs": round(before_loudness.integrated_lufs, 2)
                if math.isfinite(before_loudness.integrated_lufs)
                else None,
                "loudness_after_lufs": round(after_loudness.integrated_lufs, 2)
                if math.isfinite(after_loudness.integrated_lufs)
                else None,
            },
        )

    def _run_afftdn(
        self,
        src: Path,
        dst: Path,
        *,
        strength: float,
        normalize: bool,
        speech_eq: bool,
        has_video: bool,
        suffix: str,
        sample_rate: str | None,
    ) -> None:
        del has_video, suffix, sample_rate
        audio_fx.denoise_audio(src, dst, engine="afftdn", strength=strength, speech_eq=speech_eq, normalize=normalize)

    def _run_arnndn(
        self,
        src: Path,
        dst: Path,
        *,
        model_path: Path,
        strength: float,
        speech_eq: bool,
        normalize: bool,
        has_video: bool,
        suffix: str,
        sample_rate: str | None,
    ) -> None:
        del has_video, suffix, sample_rate
        audio_fx.denoise_audio(
            src,
            dst,
            engine="arnndn",
            strength=strength,
            model_path=model_path,
            speech_eq=speech_eq,
            normalize=normalize,
        )

    def _run_local_deepfilternet(
        self,
        src: Path,
        dst: Path,
        *,
        has_video: bool,
        suffix: str,
        sample_rate: str | None,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="vs-df-") as tmpname:
            tmp = Path(tmpname)
            in_wav = tmp / "input_48k.wav"
            out_wav = tmp / "enhanced.wav"
            _ffmpeg(["-i", str(src), "-vn", "-ar", "48000", "-c:a", "pcm_s16le", str(in_wav)])
            if shutil.which("deepFilter") is not None:
                df_out_dir = tmp / "df_out"
                df_out_dir.mkdir()
                _run_subprocess(["deepFilter", str(in_wav), "-o", str(df_out_dir)])
                candidates = list(df_out_dir.glob("*.wav"))
                if not candidates:
                    raise RuntimeError("deepFilter produced no output WAV")
                out_wav = candidates[0]
            else:
                from df.enhance import enhance, init_df, load_audio, save_audio  # type: ignore[import-not-found]

                model, df_state, _ = init_df()
                audio, _ = load_audio(str(in_wav), sr=df_state.sr())
                enhanced = enhance(model, df_state, audio)
                save_audio(str(out_wav), enhanced, df_state.sr())
            self._remux_audio(src, out_wav, dst, has_video=has_video, suffix=suffix, sample_rate=sample_rate)

    def _run_hosted_deepfilternet(
        self,
        src: Path,
        dst: Path,
        *,
        backend: str,
        has_video: bool,
        suffix: str,
        sample_rate: str | None,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="vs-df-hosted-") as tmpname:
            tmp = Path(tmpname)
            audio_in = src
            if has_video:
                audio_in = tmp / "extracted.wav"
                _ffmpeg(["-i", str(src), "-vn", "-c:a", "pcm_s16le", str(audio_in)])
            downloaded = tmp / "denoised.wav"
            if backend == "replicate":
                rep_model = os.environ.get("VS_TOOL_DENOISE_REPLICATE_MODEL", DEFAULT_DENOISE_REPLICATE_MODEL)
                with _replicate_client(self._http_client) as client:
                    output = client.run(rep_model, {"audio": _encode_data_uri(audio_in, "audio/wav")})
                    urls = output_urls(output)
                    if not urls:
                        raise ProviderError("Replicate noise-remove returned no output URL", retryable=False)
                    client.download(urls[0], downloaded, MAX_AUDIO_BYTES)
            else:
                fal_model = os.environ.get("VS_TOOL_DENOISE_FAL_MODEL", DEFAULT_DENOISE_FAL_MODEL)
                with _fal_client(self._http_client) as client:
                    result = client.run(fal_model, {"audio_url": _encode_data_uri(audio_in, "audio/wav")})
                    url = _extract_fal_url(result, ("audio", "output"))
                    if not url:
                        raise ProviderError("fal.ai noise-remove returned no audio URL", retryable=False)
                    client.download(url, downloaded, MAX_AUDIO_BYTES)
            self._remux_audio(src, downloaded, dst, has_video=has_video, suffix=suffix, sample_rate=sample_rate)

    def _remux_audio(
        self,
        orig: Path,
        cleaned_audio: Path,
        dst: Path,
        *,
        has_video: bool,
        suffix: str,
        sample_rate: str | None,
    ) -> None:
        codec = audio_fx._AUDIO_CODECS[suffix]
        af = ["-af", f"aresample={sample_rate}"] if sample_rate else []
        if has_video:
            _ffmpeg(
                [
                    "-i",
                    str(orig),
                    "-i",
                    str(cleaned_audio),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    *af,
                    *codec,
                    "-shortest",
                    str(dst),
                ]
            )
        else:
            _ffmpeg(["-i", str(cleaned_audio), "-vn", *af, *codec, str(dst)])
