"""Generative media tools: canvas outpainting, rights-attested object removal, and consented talking portraits.

Every hosted model defaults to a commercially licensed provider endpoint already wired in `video_studio.providers`
(fal.ai and Replicate), computes a pre-run cost estimate from pricing configuration (or `None` with an explicit reason
when pricing is unknown), and enforces rights or consent attestations where required.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import math
import re
import shlex
import subprocess
import wave
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from PIL import Image, ImageDraw, ImageFilter, UnidentifiedImageError

from video_studio.config import Settings, get_settings
from video_studio.media_library import (
    LICENSE_BASES,
    MediaRightsAttestationError,
    RightsAttestation,
)
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError, TTSProvider
from video_studio.providers.budget import CostBudget, CostEstimate, GenerationRequest, estimate_model_cost
from video_studio.providers.deepgram_tts import DeepgramTTS
from video_studio.providers.fal import MAX_IMAGE_BYTES, MAX_VIDEO_BYTES, FalClient
from video_studio.providers.fish_audio_tts import FishAudioTTS, approved_fish_voice
from video_studio.providers.kokoro_proc import KokoroProcessTTS
from video_studio.providers.offline import EspeakTTS
from video_studio.providers.replicate import ReplicateClient, output_urls
from video_studio.render import RenderError
from video_studio.render import _ffmpeg as render_ffmpeg
from video_studio.render import probe as render_probe
from video_studio.tools.base import Tool, ToolInputError, ToolOutput
from video_studio.voices import language_for

MAX_AUDIO_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_DATA_URI_BYTES = 100 * 1024 * 1024
MAX_CANVAS_SIDE = 4096
SIZE_STEP = 16

DEFAULT_BG_EXTEND_FAL_MODEL = "fal-ai/flux-pro/v1/fill"
DEFAULT_BG_EXTEND_REPLICATE_MODEL = "black-forest-labs/flux-fill-pro"

DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL = "allenhooo/lama"
DEFAULT_OBJECT_REMOVE_FAL_MODEL = "fal-ai/flux-pro/v1/fill"
LOCAL_LAMA_MODEL = "advimman/lama"

DEFAULT_VIDEO_REMOVE_FAL_MODEL = "fal-ai/wan-vace-14b/inpainting"
DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL = "wan-video/wan-2.1-vace"

DEFAULT_TALKING_PHOTO_REPLICATE_MODEL = "wan-video/wan-2.2-s2v"
DEFAULT_TALKING_PHOTO_FAL_MODEL = "fal-ai/veed/fabric-1.0"

ANCHORS = (
    "center",
    "left",
    "right",
    "top",
    "bottom",
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
)

OUTPUT_FORMATS = {"png": ("PNG", "image/png"), "jpg": ("JPEG", "image/jpeg"), "webp": ("WEBP", "image/webp")}
ASPECT_RATIO_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*$")

# Verified commercial licenses for default models. See THIRD_PARTY_NOTICES.md.
MODEL_LICENSES: dict[str, str] = {
    f"fal:{DEFAULT_BG_EXTEND_FAL_MODEL}": "Commercial API (Black Forest Labs FLUX.1 [pro] Fill)",
    f"replicate:{DEFAULT_BG_EXTEND_REPLICATE_MODEL}": "Commercial API (Black Forest Labs FLUX.1 [pro] Fill)",
    f"replicate:{DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL}": "Apache-2.0 (advimman/lama)",
    f"local:{LOCAL_LAMA_MODEL}": "Apache-2.0 (advimman/lama)",
    f"fal:{DEFAULT_VIDEO_REMOVE_FAL_MODEL}": "Apache-2.0 (Alibaba Wan 2.1 VACE 14B)",
    f"replicate:{DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL}": "Apache-2.0 (Alibaba Wan 2.1 VACE)",
    f"replicate:{DEFAULT_TALKING_PHOTO_REPLICATE_MODEL}": "Apache-2.0 (Alibaba Wan 2.2 S2V 14B)",
    f"fal:{DEFAULT_TALKING_PHOTO_FAL_MODEL}": "Commercial API (VEED Fabric 1.0)",
}

# Known non-commercial or InsightFace-dependent model identifiers refused even when requested as custom overrides.
_FORBIDDEN_GENERAL_MODELS = (
    "bria-rmbg-2.0",
    "rmbg-2.0",
    "flux-fill-dev",
    "flux-dev",
    "insightface",
    "depth-anything-v2-base",
    "depth-anything-v2-large",
    "openpose",
    "xtts",
    "coqui",
)
_FORBIDDEN_VIDEO_REMOVE_MODELS = (
    "propainter",
    "diffueraser",
)
_FORBIDDEN_TALKING_MODELS = (
    "insightface",
    "liveportrait",
    "live-portrait",
    "hallo",
    "musetalk",
    "sadtalker",
    "echomimic",
    "wav2lip",
    "inswapper",
)

_ALLOWED_MARK_OWNERS = frozenset(
    {
        "self",
        "customer",
        "owner",
        "rights_holder",
        "rights-holder",
        "first_party",
        "first-party",
        "mine",
        "ours",
    }
)

_THIRD_PARTY_MARK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(third[\s-]?party|someone\s+else(?:'s)?|other\s+person(?:'s)?|another\s+(?:party|creator|artist|owner|photographer|agency))\b"
        r".{0,40}\b(mark|watermark|logo|credit|signature|copyright|stamp|overlay|badge)\b",
        re.I,
    ),
    re.compile(
        r"\b(mark|watermark|logo|credit|signature|copyright|stamp|badge)\b"
        r".{0,40}\b(belongs?\s+to|owned\s+by|from)\s+(?:a\s+)?(third[\s-]?party|someone\s+else|another|other|stock|photographer|creator|agency|network|channel)\b",
        re.I,
    ),
    re.compile(
        r"\b(getty|shutterstock|alamy|istock|adobe\s*stock|dreamstime|depositphotos|123rf|pond5|vecteezy|envato|storyblocks|artgrid|stock\s+photo|stock\s+video)\b"
        r".{0,40}\b(mark|watermark|logo|overlay|stamp)\b",
        re.I,
    ),
    re.compile(
        r"\b(mark|watermark|logo|overlay|stamp)\b"
        r".{0,40}\b(getty|shutterstock|alamy|istock|adobe\s*stock|dreamstime|depositphotos|123rf|pond5|vecteezy|envato|storyblocks|artgrid)\b",
        re.I,
    ),
    re.compile(r"\bremove\s+(?:the\s+)?copyright\s+(?:notice|mark|watermark|symbol)\b", re.I),
    re.compile(r"\bstock\s+watermark\b", re.I),
)

RIGHTS_ATTESTATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Rights attestation proving the caller holds rights to edit the input media.",
    "required": ["rights_attested", "attested_by", "attested_at", "license_basis"],
    "properties": {
        "rights_attested": {"type": "boolean", "const": True},
        "attested_by": {"type": "string", "minLength": 1, "maxLength": 160},
        "attested_at": {"type": "string", "format": "date-time"},
        "license_basis": {"type": "string", "enum": list(LICENSE_BASES)},
        "attribution": {"type": ["string", "null"], "maxLength": 160},
    },
    "additionalProperties": False,
}

CONSENT_ATTESTATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Verifiable consent record from the depicted person (who, when, scope).",
    "required": ["who", "when", "scope"],
    "properties": {
        "who": {"type": "string", "minLength": 1, "maxLength": 200},
        "when": {"type": "string", "format": "date-time"},
        "scope": {"type": "string", "minLength": 1, "maxLength": 500},
        "attested_by": {"type": ["string", "null"], "maxLength": 160},
        "confirmed": {"type": "boolean", "default": True},
    },
    "additionalProperties": False,
}

BOX_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {
            "type": "object",
            "required": ["x", "y", "width", "height"],
            "properties": {
                "x": {"type": "integer", "minimum": 0},
                "y": {"type": "integer", "minimum": 0},
                "width": {"type": "integer", "minimum": 1},
                "height": {"type": "integer", "minimum": 1},
            },
            "additionalProperties": False,
        },
        {
            "type": "array",
            "prefixItems": [
                {"type": "integer", "minimum": 0},
                {"type": "integer", "minimum": 0},
                {"type": "integer", "minimum": 1},
                {"type": "integer", "minimum": 1},
            ],
            "minItems": 4,
            "maxItems": 4,
        },
    ]
}


# --- pricing and backend resolution (delegated to providers.budget) -------------------------------------------


def _model_license(provider: str, model: str) -> str:
    return MODEL_LICENSES.get(f"{provider}:{model}", f"custom hosted model ({provider}:{model})")


def _resolve_hosted_provider(
    params: dict[str, Any],
    *,
    preferred_order: tuple[str, ...],
    fal_default: str,
    replicate_default: str,
    settings: Settings | None = None,
    has_injected_fal: bool = False,
    has_injected_replicate: bool = False,
) -> tuple[str | None, str, str]:
    """Return (provider, model, missing_reason). `provider` is None when no key/client is configured."""
    cfg = settings or get_settings()
    requested = str(params.get("provider", "auto")).lower()
    fal_ready = has_injected_fal or bool(cfg.fal_api_key.strip())
    rep_ready = has_injected_replicate or bool(cfg.replicate_api_token.strip())
    custom_model = params.get("model")

    def model_for(prov: str) -> str:
        if isinstance(custom_model, str) and custom_model.strip():
            return custom_model.strip()
        return fal_default if prov == "fal" else replicate_default

    if requested == "fal":
        if not fal_ready:
            return None, model_for("fal"), "VS_FAL_API_KEY is not set"
        return "fal", model_for("fal"), ""
    if requested == "replicate":
        if not rep_ready:
            return None, model_for("replicate"), "VS_REPLICATE_API_TOKEN is not set"
        return "replicate", model_for("replicate"), ""

    for candidate in preferred_order:
        if candidate == "fal" and fal_ready:
            return "fal", model_for("fal"), ""
        if candidate == "replicate" and rep_ready:
            return "replicate", model_for("replicate"), ""

    default_prov = preferred_order[0]
    return None, model_for(default_prov), "set VS_FAL_API_KEY or VS_REPLICATE_API_TOKEN for hosted inference"


def _check_model_allowed(
    model: str | None,
    *,
    extra_forbidden: tuple[str, ...] = (),
    errors: list[dict[str, str]],
) -> None:
    if model is None:
        return
    if not isinstance(model, str) or not model.strip():
        errors.append({"path": "params.model", "message": "model must be a non-empty string"})
        return
    lowered = model.strip().lower()
    for banned in (*_FORBIDDEN_GENERAL_MODELS, *extra_forbidden):
        if banned in lowered:
            errors.append(
                {
                    "path": "params.model",
                    "message": f"model {model!r} is disallowed because its weights or dependencies ({banned}) "
                    "do not allow commercial use",
                }
            )
            return


# --- validation helpers: rights, consent, boxes, masks, media -------------------------------------------------


def _parse_iso_datetime(raw: Any, path: str, errors: list[dict[str, str]]) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        errors.append({"path": path, "message": "must be a timezone-aware ISO-8601 timestamp string"})
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        errors.append({"path": path, "message": "must be a valid ISO-8601 timestamp"})
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        errors.append({"path": path, "message": "timestamp must include a timezone offset (e.g. Z or +00:00)"})
        return None
    return parsed


def _validate_rights_attestation(params: dict[str, Any], errors: list[dict[str, str]]) -> RightsAttestation | None:
    raw = params.get("rights_attestation")
    if not isinstance(raw, dict):
        errors.append(
            {
                "path": "params.rights_attestation",
                "message": (
                    "input asset rights attestation is required "
                    "(rights_attested, attested_by, attested_at, license_basis)"
                ),
            }
        )
        return None
    attested_at = _parse_iso_datetime(raw.get("attested_at"), "params.rights_attestation.attested_at", errors)
    if attested_at is None:
        return None
    candidate = RightsAttestation(
        rights_attested=raw.get("rights_attested"),  # type: ignore[arg-type]
        attested_by=raw.get("attested_by"),  # type: ignore[arg-type]
        attested_at=attested_at,
        license_basis=raw.get("license_basis", ""),  # type: ignore[arg-type]
        attribution=raw.get("attribution"),
    )
    try:
        return candidate.validate()
    except MediaRightsAttestationError as exc:
        errors.append({"path": "params.rights_attestation", "message": str(exc)})
        return None


def _validate_not_third_party_mark(params: dict[str, Any], errors: list[dict[str, str]]) -> None:
    if params.get("third_party_mark") is True:
        errors.append(
            {
                "path": "params.third_party_mark",
                "message": "refusing removal of a mark or watermark that belongs to a third party",
            }
        )
    for owner_key in ("subject_owner", "mark_owner", "owner"):
        owner_val = params.get(owner_key)
        if owner_val is not None:
            if not isinstance(owner_val, str) or owner_val.strip().lower() not in _ALLOWED_MARK_OWNERS:
                errors.append(
                    {
                        "path": f"params.{owner_key}",
                        "message": (
                            "refusing removal: target region must belong to the "
                            "rights-holding customer, not a third party"
                        ),
                    }
                )
    for field_name in ("prompt", "reason", "target", "description", "notes", "label"):
        val = params.get(field_name)
        if isinstance(val, str) and val.strip():
            for pattern in _THIRD_PARTY_MARK_PATTERNS:
                if pattern.search(val):
                    errors.append(
                        {
                            "path": f"params.{field_name}",
                            "message": "refusing removal of a third-party watermark, logo, or copyright mark",
                        }
                    )
                    break


def _validate_consent_attestation(params: dict[str, Any], errors: list[dict[str, str]]) -> dict[str, Any] | None:
    raw = params.get("consent_attestation")
    if not isinstance(raw, dict):
        errors.append(
            {
                "path": "params.consent_attestation",
                "message": "consent_attestation object is required with who, when, and scope",
            }
        )
        return None
    local_errors: list[dict[str, str]] = []
    who = raw.get("who")
    if not isinstance(who, str) or not who.strip():
        local_errors.append({"path": "params.consent_attestation.who", "message": "who must be a non-empty string"})
    scope = raw.get("scope")
    if not isinstance(scope, str) or not scope.strip():
        local_errors.append({"path": "params.consent_attestation.scope", "message": "scope must be a non-empty string"})
    when = _parse_iso_datetime(raw.get("when"), "params.consent_attestation.when", local_errors)
    confirmed = raw.get("confirmed", True)
    if type(confirmed) is not bool or confirmed is not True:
        local_errors.append(
            {"path": "params.consent_attestation.confirmed", "message": "confirmed must be true when provided"}
        )
    attested_by = raw.get("attested_by")
    if attested_by is not None and (not isinstance(attested_by, str) or not attested_by.strip()):
        local_errors.append(
            {"path": "params.consent_attestation.attested_by", "message": "attested_by must be a non-empty string"}
        )
    if local_errors:
        errors.extend(local_errors)
        return None
    assert isinstance(who, str) and isinstance(scope, str) and when is not None
    return {
        "who": " ".join(who.split())[:200],
        "when": when.isoformat(),
        "scope": " ".join(scope.split())[:500],
        "attested_by": " ".join(attested_by.split())[:160] if isinstance(attested_by, str) else None,
        "confirmed": True,
    }


def _validate_common_cost_and_provider(
    params: dict[str, Any],
    errors: list[dict[str, str]],
    *,
    allowed_providers: tuple[str, ...] = ("auto", "fal", "replicate"),
) -> None:
    provider = params.get("provider", "auto")
    if not isinstance(provider, str) or provider.lower() not in allowed_providers:
        errors.append({"path": "params.provider", "message": f"provider must be one of {', '.join(allowed_providers)}"})
    max_cost = params.get("max_cost_usd")
    if max_cost is not None:
        if (
            isinstance(max_cost, bool)
            or not isinstance(max_cost, (int, float))
            or not math.isfinite(max_cost)
            or max_cost < 0
        ):
            errors.append({"path": "params.max_cost_usd", "message": "max_cost_usd must be a non-negative number"})


def _parse_box(
    raw: Any, path: str, width: int, height: int, errors: list[dict[str, str]]
) -> tuple[int, int, int, int] | None:
    if isinstance(raw, dict):
        vals = [raw.get("x"), raw.get("y"), raw.get("width"), raw.get("height")]
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        vals = list(raw)
    else:
        errors.append({"path": path, "message": "box must be {x, y, width, height} or [x, y, width, height]"})
        return None
    if any(isinstance(v, bool) or not isinstance(v, int) for v in vals):
        errors.append({"path": path, "message": "box coordinates and size must be integers"})
        return None
    x, y, bw, bh = vals  # type: ignore[misc]
    if x < 0 or y < 0 or bw < 1 or bh < 1:
        errors.append({"path": path, "message": "box x,y must be >= 0 and width,height must be >= 1"})
        return None
    if x + bw > width or y + bh > height:
        errors.append({"path": path, "message": f"box [{x}, {y}, {bw}, {bh}] exceeds media bounds {width}x{height}"})
        return None
    return (x, y, bw, bh)


def _collect_boxes(
    params: dict[str, Any], width: int, height: int, errors: list[dict[str, str]]
) -> list[tuple[int, int, int, int]]:
    parsed: list[tuple[int, int, int, int]] = []
    if "box" in params and params["box"] is not None:
        item = _parse_box(params["box"], "params.box", width, height, errors)
        if item is not None:
            parsed.append(item)
    if "boxes" in params and params["boxes"] is not None:
        raw_boxes = params["boxes"]
        if not isinstance(raw_boxes, list) or not raw_boxes:
            errors.append({"path": "params.boxes", "message": "boxes must be a non-empty list of boxes"})
        else:
            for idx, entry in enumerate(raw_boxes):
                item = _parse_box(entry, f"params.boxes[{idx}]", width, height, errors)
                if item is not None:
                    parsed.append(item)
    return parsed


def _probe_image(path: Path | None, input_name: str, errors: list[dict[str, str]]) -> tuple[int, int] | None:
    if path is None or not isinstance(path, Path) or not path.is_file():
        errors.append({"path": f"inputs.{input_name}", "message": f"missing readable image file for {input_name!r}"})
        return None
    try:
        with Image.open(path) as img:
            w, h = img.size
    except (OSError, UnidentifiedImageError) as exc:
        errors.append({"path": f"inputs.{input_name}", "message": f"invalid image file: {exc}"})
        return None
    if w < 1 or h < 1:
        errors.append({"path": f"inputs.{input_name}", "message": "image dimensions must be positive"})
        return None
    return w, h


def _ffprobe_json(path: Path) -> dict[str, Any]:
    try:
        data = render_probe(path)
    except (RenderError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ProviderError(f"ffprobe failed on {path.name}: {exc}", retryable=False) from exc
    return data if isinstance(data, dict) else {}


def _probe_video(path: Path | None, errors: list[dict[str, str]]) -> tuple[int, int, float] | None:
    if path is None or not isinstance(path, Path) or not path.is_file():
        errors.append({"path": "inputs.video", "message": "missing readable video file"})
        return None
    try:
        info = _ffprobe_json(path)
    except ProviderError as exc:
        errors.append({"path": "inputs.video", "message": str(exc)})
        return None
    streams = [s for s in info.get("streams", []) if isinstance(s, dict) and s.get("codec_type") == "video"]
    if not streams:
        errors.append({"path": "inputs.video", "message": "file contains no video stream"})
        return None
    vs = streams[0]
    width = int(vs.get("width") or 0)
    height = int(vs.get("height") or 0)
    dur_raw = (info.get("format") or {}).get("duration") or vs.get("duration")
    try:
        duration_s = float(dur_raw) if dur_raw is not None else 0.0
    except (TypeError, ValueError):
        duration_s = 0.0
    if width < 1 or height < 1 or duration_s <= 0:
        errors.append({"path": "inputs.video", "message": "could not determine positive video dimensions and duration"})
        return None
    return width, height, duration_s


def _probe_audio_duration(path: Path) -> float | None:
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate > 0 and frames > 0:
                    return frames / rate
        except (OSError, wave.Error):
            pass
    try:
        info = _ffprobe_json(path)
    except ProviderError:
        return None
    dur_raw = (info.get("format") or {}).get("duration")
    if dur_raw is None:
        for stream in info.get("streams", []):
            if isinstance(stream, dict) and stream.get("codec_type") == "audio" and stream.get("duration"):
                dur_raw = stream["duration"]
                break
    try:
        val = float(dur_raw) if dur_raw is not None else None
    except (TypeError, ValueError):
        return None
    return val if val is not None and math.isfinite(val) and val > 0 else None


def _build_mask_image(
    width: int,
    height: int,
    *,
    mask_path: Path | None,
    boxes: list[tuple[int, int, int, int]],
    dilate_px: int = 0,
) -> Image.Image:
    """Create a binary white-on-black L mask image matching (width, height)."""
    mask = Image.new("L", (width, height), 0)
    if mask_path is not None:
        with Image.open(mask_path) as raw_mask:
            loaded = raw_mask.convert("L")
            if loaded.size != (width, height):
                loaded = loaded.resize((width, height), Image.Resampling.NEAREST)
            loaded = loaded.point(lambda p: 255 if p >= 128 else 0)
            mask = Image.composite(Image.new("L", (width, height), 255), mask, loaded)
    if boxes:
        draw = ImageDraw.Draw(mask)
        for x, y, bw, bh in boxes:
            draw.rectangle([x, y, x + bw - 1, y + bh - 1], fill=255)
    if dilate_px > 0:
        kernel = dilate_px * 2 + 1
        mask = mask.filter(ImageFilter.MaxFilter(size=min(kernel, 65)))
    return mask


def _file_to_data_uri(path: Path, mime_type: str, max_bytes: int = MAX_DATA_URI_BYTES) -> str:
    size = path.stat().st_size
    if size > max_bytes:
        raise ProviderError(
            f"input {path.name} ({size} bytes) exceeds data URI limit ({max_bytes} bytes)", retryable=False
        )
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _image_to_data_uri(img: Image.Image, fmt: str = "PNG") -> str:
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    mime = "image/png" if fmt.upper() == "PNG" else "image/jpeg"
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _mime_for_path(path: Path, default: str) -> str:
    ext = path.suffix.lower().lstrip(".")
    return {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "mp4": "video/mp4",
        "mov": "video/quicktime",
        "webm": "video/webm",
        "wav": "audio/wav",
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "flac": "audio/flac",
        "ogg": "audio/ogg",
    }.get(ext, default)


def _snap_up(value: float, step: int = SIZE_STEP) -> int:
    return max(step, int(math.ceil(value / step)) * step)


def _compute_extend_canvas(
    src_w: int,
    src_h: int,
    *,
    aspect_ratio: str | None,
    target_w: int | None,
    target_h: int | None,
    anchor: str,
) -> tuple[int, int, int, int]:
    """Return (canvas_w, canvas_h, paste_x, paste_y) enclosing the source image."""
    if target_w is not None and target_h is not None:
        cw, ch = target_w, target_h
    else:
        assert aspect_ratio is not None
        match = ASPECT_RATIO_RE.match(aspect_ratio)
        assert match is not None
        rw, rh = float(match.group(1)), float(match.group(2))
        ratio = rw / rh
        src_ratio = src_w / src_h
        if ratio >= src_ratio:
            cw = _snap_up(src_h * ratio)
            ch = _snap_up(cw / ratio)
            if ch < src_h:
                ch = _snap_up(src_h)
                cw = _snap_up(ch * ratio)
        else:
            ch = _snap_up(src_w / ratio)
            cw = _snap_up(ch * ratio)
            if cw < src_w:
                cw = _snap_up(src_w)
                ch = _snap_up(cw / ratio)

    # Ensure target canvas always covers the source image cleanly.
    cw = max(cw, src_w)
    ch = max(ch, src_h)

    if anchor in ("left", "top-left", "bottom-left"):
        px = 0
    elif anchor in ("right", "top-right", "bottom-right"):
        px = cw - src_w
    else:
        px = (cw - src_w) // 2

    if anchor in ("top", "top-left", "top-right"):
        py = 0
    elif anchor in ("bottom", "bottom-left", "bottom-right"):
        py = ch - src_h
    else:
        py = (ch - src_h) // 2

    return cw, ch, px, py


def _extract_fal_image_url(result: dict[str, Any]) -> str:
    images = result.get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict) and isinstance(images[0].get("url"), str):
        return images[0]["url"]
    image = result.get("image")
    if isinstance(image, dict) and isinstance(image.get("url"), str):
        return image["url"]
    if isinstance(result.get("url"), str):
        return result["url"]
    raise ProviderError("fal response missing output image url", retryable=False)


def _extract_fal_video_url(result: dict[str, Any]) -> str:
    video = result.get("video")
    if isinstance(video, dict) and isinstance(video.get("url"), str):
        return video["url"]
    if isinstance(result.get("url"), str):
        return result["url"]
    raise ProviderError("fal response missing output video url", retryable=False)


def _build_tts_provider(settings: Settings, voice: str | None = None, tenant_id: object | None = None) -> TTSProvider:
    """Wrap the existing `video_studio` TTS providers instead of duplicating synthesis code."""
    provider = settings.tts_provider
    if provider == "kokoro":
        chosen = voice or settings.kokoro_voice
        return KokoroProcessTTS(
            shlex.split(settings.kokoro_command),
            settings.kokoro_model.resolve(),
            settings.kokoro_voices.resolve(),
            voice=chosen,
            lang=language_for(chosen),
            timeout_s=120,
        )
    if provider == "deepgram":
        return DeepgramTTS(settings.deepgram_api_key, model=voice or settings.deepgram_tts_model)
    if provider == "fish_audio":
        backup = (
            DeepgramTTS(settings.deepgram_api_key, model=settings.deepgram_tts_model)
            if settings.deepgram_api_key
            else None
        )
        return FishAudioTTS(
            settings.fish_api_key,
            voice=approved_fish_voice(settings, voice, tenant_id),
            model=settings.fish_audio_tts_model,
            backup=backup,
        )
    return EspeakTTS(voice=voice or "en-us")


def _embed_ai_disclosure_mp4(src_mp4: Path, dst_mp4: Path, disclosure: dict[str, Any]) -> Path:
    """Write AI-generated disclosure metadata into the MP4 container tags without re-encoding."""
    try:
        ffmpeg = render_ffmpeg()
    except RenderError as exc:
        raise ProviderError(
            f"ffmpeg is not installed; cannot embed AI disclosure metadata: {exc}", retryable=False
        ) from exc
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    comment = (
        f"AI-generated synthetic video ({disclosure['disclosure']}; "
        f"model={disclosure['model']}; generator={disclosure['generator']})"
    )
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(src_mp4),
        "-c",
        "copy",
        "-movflags",
        "+faststart+use_metadata_tags",
        "-metadata",
        f"comment={comment}",
        "-metadata",
        "ai_generated=true",
        "-metadata",
        f"ai_disclosure={disclosure['disclosure']}",
        "-metadata",
        f"ai_generator={disclosure['generator']}",
        "-metadata",
        f"ai_model={disclosure['model']}",
        "-metadata",
        f"ai_model_license={disclosure['model_license']}",
        str(dst_mp4),
    ]
    try:
        proc = run_bounded(cmd, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise ProviderError("ffmpeg timed out embedding AI disclosure metadata", retryable=True) from exc
    except OutputLimitExceeded as exc:
        raise ProviderError(
            f"ffmpeg output exceeded limit embedding AI disclosure metadata: {exc}", retryable=False
        ) from exc
    except OSError as exc:
        raise ProviderError(f"ffmpeg failed embedding AI disclosure metadata: {exc}", retryable=False) from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()[:200]
        raise ProviderError(f"ffmpeg failed embedding AI disclosure metadata: {detail}", retryable=False)
    return dst_mp4


class _HostedToolMixin:
    """Shared hosted-client lifecycle and `providers.budget.CostBudget` reservation helpers."""

    def __init__(
        self,
        *,
        fal_client: FalClient | None = None,
        replicate_client: ReplicateClient | None = None,
        settings: Settings | None = None,
        budget: CostBudget | None = None,
        pricing_overrides: Mapping[str, dict[str, Any] | None] | None = None,
    ) -> None:
        self._fal_client = fal_client
        self._replicate_client = replicate_client
        self._settings = settings
        self._budget = budget
        self._pricing_overrides = dict(pricing_overrides) if pricing_overrides is not None else None

    def _cfg(self) -> Settings:
        return self._settings or get_settings()

    def _estimate(
        self,
        provider: str,
        model: str,
        *,
        quantity: float | None,
        expected_unit: str,
        resolution: str | None = None,
    ) -> CostEstimate:
        return estimate_model_cost(
            provider,
            model,
            quantity=quantity,
            expected_unit=expected_unit,
            resolution=resolution,
            pricing_overrides=self._pricing_overrides,
        )

    def _budget_for(self, provider: str, params: dict[str, Any], out_dir: Path) -> CostBudget:
        if self._budget is not None:
            return self._budget
        cfg = self._cfg()
        default_cap = cfg.fal_max_usd_per_job if provider == "fal" else cfg.replicate_max_usd_per_job
        cap = float(params["max_cost_usd"]) if params.get("max_cost_usd") is not None else default_cap
        return CostBudget(cap, ledger_path=out_dir / "budget_ledger.json")

    def _execute_reserved(
        self,
        *,
        tool_name: str,
        estimate: CostEstimate,
        params: dict[str, Any],
        out_dir: Path,
        call: Callable[[], str | None],
    ) -> tuple[GenerationRequest, CostBudget]:
        """Reserve through `providers.budget.CostBudget` before HTTP, then settle/release/mark_uncertain."""
        if params.get("require_known_cost") and estimate.estimated_usd is None:
            raise ProviderError(
                f"refusing run with unknown cost: {estimate.reason or 'pricing unavailable'}",
                retryable=False,
            )
        budget = self._budget_for(estimate.provider, params, out_dir)
        reserve_usd = estimate.estimated_usd if estimate.estimated_usd is not None else 0.0
        if params.get("max_cost_usd") is not None and estimate.estimated_usd is not None:
            max_cost = float(params["max_cost_usd"])
            if estimate.estimated_usd > max_cost:
                raise ProviderError(
                    f"estimated cost ${estimate.estimated_usd:.4f} exceeds max_cost_usd ${max_cost:.4f} "
                    f"for {estimate.provider}:{estimate.model}",
                    retryable=False,
                )
        req = budget.reserve(
            reserve_usd,
            what=f"{tool_name} ({estimate.provider}:{estimate.model})",
            provider=estimate.provider,
            model=estimate.model,
        )
        try:
            provider_req_id = call()
        except ProviderError as exc:
            if exc.retryable:
                budget.mark_uncertain(req.request_id, reason=str(exc))
            else:
                budget.release(req.request_id, reason=str(exc))
            raise
        except Exception as exc:
            budget.mark_uncertain(req.request_id, reason=f"{type(exc).__name__}: {exc}")
            raise
        settled = budget.settle(req.request_id, actual_usd=reserve_usd, provider_request_id=provider_req_id)
        return settled, budget

    def _acquire_fal(self) -> tuple[FalClient, bool]:
        if self._fal_client is not None:
            return self._fal_client, False
        cfg = self._cfg()
        if not cfg.fal_api_key.strip():
            raise ProviderError("VS_FAL_API_KEY is not set", retryable=False)
        return FalClient(cfg.fal_api_key), True

    def _acquire_replicate(self) -> tuple[ReplicateClient, bool]:
        if self._replicate_client is not None:
            return self._replicate_client, False
        cfg = self._cfg()
        if not cfg.replicate_api_token.strip():
            raise ProviderError("VS_REPLICATE_API_TOKEN is not set", retryable=False)
        return ReplicateClient(cfg.replicate_api_token, timeout_s=cfg.replicate_timeout_s), True


# --- 1. bg-extend ---------------------------------------------------------------------------------------------


class BgExtendTool(_HostedToolMixin, Tool):
    """Outpaint an image to a new aspect ratio or canvas size via a commercially licensed hosted model."""

    name: ClassVar[str] = "bg-extend"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = "Outpaint an image canvas to a new aspect ratio or size using a commercial hosted model."
    inputs: ClassVar[dict[str, str]] = {"image": "image/*"}
    license: ClassVar[str] = "Commercial API (Black Forest Labs FLUX.1 [pro] Fill)"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "aspect_ratio": {
                "type": "string",
                "pattern": r"^\d+(\.\d+)?:\d+(\.\d+)?$",
                "description": "Target aspect ratio such as '16:9', '9:16', '1:1', or '4:5'.",
            },
            "width": {"type": "integer", "minimum": 16, "maximum": MAX_CANVAS_SIDE},
            "height": {"type": "integer", "minimum": 16, "maximum": MAX_CANVAS_SIDE},
            "anchor": {"type": "string", "enum": list(ANCHORS), "default": "center"},
            "prompt": {
                "type": "string",
                "maxLength": 1000,
                "default": "seamless natural background continuation matching lighting, texture, and perspective",
            },
            "feather_px": {"type": "integer", "minimum": 0, "maximum": 64, "default": 8},
            "output_format": {"type": "string", "enum": ["png", "jpg", "webp"], "default": "png"},
            "provider": {"type": "string", "enum": ["auto", "fal", "replicate"], "default": "auto"},
            "model": {"type": "string", "minLength": 1, "maxLength": 200},
            "max_cost_usd": {"type": "number", "minimum": 0},
            "require_known_cost": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    }

    def available(self) -> tuple[bool, str]:
        prov, _model, reason = _resolve_hosted_provider(
            {},
            preferred_order=("fal", "replicate"),
            fal_default=DEFAULT_BG_EXTEND_FAL_MODEL,
            replicate_default=DEFAULT_BG_EXTEND_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        return (True, "") if prov else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        dims = _probe_image(inputs.get("image"), "image", errors)

        aspect_ratio = params.get("aspect_ratio")
        width = params.get("width")
        height = params.get("height")
        has_ratio = aspect_ratio is not None
        has_dims = width is not None or height is not None
        if not has_ratio and not has_dims:
            errors.append(
                {
                    "path": "params.aspect_ratio",
                    "message": "provide aspect_ratio (e.g. '16:9') or both width and height",
                }
            )
        if has_ratio:
            if not isinstance(aspect_ratio, str) or not ASPECT_RATIO_RE.match(aspect_ratio):
                errors.append({"path": "params.aspect_ratio", "message": "aspect_ratio must look like '16:9'"})
            else:
                m = ASPECT_RATIO_RE.match(aspect_ratio)
                assert m is not None
                if float(m.group(1)) <= 0 or float(m.group(2)) <= 0:
                    errors.append({"path": "params.aspect_ratio", "message": "aspect_ratio parts must be positive"})
        if has_dims:
            if width is None or height is None:
                errors.append({"path": "params.width", "message": "width and height must both be provided together"})
            elif (
                isinstance(width, bool)
                or isinstance(height, bool)
                or not isinstance(width, int)
                or not isinstance(height, int)
                or width < 16
                or height < 16
                or width > MAX_CANVAS_SIDE
                or height > MAX_CANVAS_SIDE
            ):
                errors.append(
                    {"path": "params.width", "message": f"width and height must be integers in 16..{MAX_CANVAS_SIDE}"}
                )
            elif dims is not None and (width < dims[0] or height < dims[1]):
                errors.append(
                    {
                        "path": "params.width",
                        "message": f"target {width}x{height} must be at least source size {dims[0]}x{dims[1]}",
                    }
                )

        anchor = params.get("anchor", "center")
        if anchor not in ANCHORS:
            errors.append({"path": "params.anchor", "message": f"anchor must be one of {', '.join(ANCHORS)}"})

        feather = params.get("feather_px", 8)
        if isinstance(feather, bool) or not isinstance(feather, int) or not 0 <= feather <= 64:
            errors.append({"path": "params.feather_px", "message": "feather_px must be an integer between 0 and 64"})

        out_fmt = params.get("output_format", "png")
        if out_fmt not in OUTPUT_FORMATS:
            errors.append(
                {"path": "params.output_format", "message": f"output_format must be one of {', '.join(OUTPUT_FORMATS)}"}
            )

        _validate_common_cost_and_provider(params, errors)
        _check_model_allowed(params.get("model"), errors=errors)

        if errors:
            raise ToolInputError(errors)

    def estimate_cost(self, inputs: dict[str, Path], params: dict[str, Any]) -> CostEstimate:
        self.validate(inputs, params)
        with Image.open(inputs["image"]) as src:
            src_w, src_h = src.size
        cw, ch, _px, _py = _compute_extend_canvas(
            src_w,
            src_h,
            aspect_ratio=params.get("aspect_ratio"),
            target_w=params.get("width"),
            target_h=params.get("height"),
            anchor=params.get("anchor", "center"),
        )
        prov, model, _reason = _resolve_hosted_provider(
            params,
            preferred_order=("fal", "replicate"),
            fal_default=DEFAULT_BG_EXTEND_FAL_MODEL,
            replicate_default=DEFAULT_BG_EXTEND_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        resolved_prov = prov or (params.get("provider") if params.get("provider") in ("fal", "replicate") else "fal")
        megapixels = (cw * ch) / 1_000_000.0
        return self._estimate(resolved_prov, model, quantity=megapixels, expected_unit="megapixel")

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        prov, model, reason = _resolve_hosted_provider(
            params,
            preferred_order=("fal", "replicate"),
            fal_default=DEFAULT_BG_EXTEND_FAL_MODEL,
            replicate_default=DEFAULT_BG_EXTEND_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        if prov is None:
            raise ProviderError(reason, retryable=False)

        anchor = str(params.get("anchor", "center"))
        feather_px = int(params.get("feather_px", 8))
        out_fmt = str(params.get("output_format", "png"))
        prompt = str(
            params.get("prompt")
            or "seamless natural background continuation matching lighting, texture, and perspective"
        )

        with Image.open(inputs["image"]) as raw_src:
            src_rgb = raw_src.convert("RGB")
            src_w, src_h = src_rgb.size
            cw, ch, px, py = _compute_extend_canvas(
                src_w,
                src_h,
                aspect_ratio=params.get("aspect_ratio"),
                target_w=params.get("width"),
                target_h=params.get("height"),
                anchor=anchor,
            )
            canvas = Image.new("RGB", (cw, ch), (128, 128, 128))
            canvas.paste(src_rgb, (px, py))

            # White = outpaint region, Black = keep original image.
            mask = Image.new("L", (cw, ch), 255)
            inset = min(feather_px, src_w // 4, src_h // 4)
            keep_box = [px + inset, py + inset, px + src_w - 1 - inset, py + src_h - 1 - inset]
            if keep_box[2] >= keep_box[0] and keep_box[3] >= keep_box[1]:
                ImageDraw.Draw(mask).rectangle(keep_box, fill=0)

        estimate = self._estimate(prov, model, quantity=(cw * ch) / 1_000_000.0, expected_unit="megapixel")

        image_uri = _image_to_data_uri(canvas, "PNG")
        mask_uri = _image_to_data_uri(mask, "PNG")

        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"extended.{out_fmt}"

        def _dispatch() -> str | None:
            if prov == "fal":
                client, owned = self._acquire_fal()
                try:
                    result = client.run(
                        model,
                        {
                            "image_url": image_uri,
                            "mask_url": mask_uri,
                            "prompt": prompt,
                            "output_format": "jpeg" if out_fmt == "jpg" else out_fmt,
                        },
                    )
                    out_url = _extract_fal_image_url(result)
                    client.download(out_url, dest, MAX_IMAGE_BYTES)
                    return (
                        str(result.get("request_id")) if isinstance(result, dict) and result.get("request_id") else None
                    )
                finally:
                    if owned:
                        client.close()
            rep_client, owned = self._acquire_replicate()
            try:
                output = rep_client.run(
                    model,
                    {
                        "image": image_uri,
                        "mask": mask_uri,
                        "prompt": prompt,
                        "output_format": out_fmt,
                    },
                )
                urls = output_urls(output)
                if not urls:
                    raise ProviderError("Replicate outpaint returned no image URL", retryable=False)
                rep_client.download(urls[0], dest, MAX_IMAGE_BYTES)
                return None
            finally:
                if owned:
                    rep_client.close()

        gen_req, budget = self._execute_reserved(
            tool_name=self.name,
            estimate=estimate,
            params=params,
            out_dir=out_dir,
            call=_dispatch,
        )

        return ToolOutput(
            files=[dest],
            data={
                "source_size": {"width": src_w, "height": src_h},
                "target_size": {"width": cw, "height": ch},
                "anchor": anchor,
                "aspect_ratio": params.get("aspect_ratio"),
                "provider": prov,
                "model": model,
                "model_license": _model_license(prov, model),
                "cost_estimate": estimate.to_dict(),
                "generation_request": gen_req.to_dict(),
                "budget_ledger_file": budget.ledger_path.name if budget.ledger_path else None,
            },
        )


# --- 2. object-remove -----------------------------------------------------------------------------------------


class ObjectRemoveTool(_HostedToolMixin, Tool):
    """Remove unwanted objects or regions from a rights-attested image via local LaMa (Apache-2.0) or hosted models."""

    name: ClassVar[str] = "object-remove"
    category: ClassVar[str] = "image"
    summary: ClassVar[str] = (
        "Inpaint a masked or boxed region out of a rights-attested image using LaMa or hosted models."
    )
    inputs: ClassVar[dict[str, str]] = {"image": "image/*", "mask": "image/* (optional)"}
    license: ClassVar[str] = "Apache-2.0"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = True
    params_schema: ClassVar[dict[str, Any]] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["rights_attestation"],
        "properties": {
            "rights_attestation": RIGHTS_ATTESTATION_SCHEMA,
            "box": BOX_SCHEMA,
            "boxes": {"type": "array", "minItems": 1, "items": BOX_SCHEMA},
            "dilate_px": {"type": "integer", "minimum": 0, "maximum": 64, "default": 4},
            "prompt": {"type": "string", "maxLength": 1000},
            "target": {"type": "string", "maxLength": 300},
            "reason": {"type": "string", "maxLength": 500},
            "subject_owner": {"type": "string", "maxLength": 80},
            "third_party_mark": {"type": "boolean", "const": False},
            "backend": {"type": "string", "enum": ["hosted", "local", "auto"], "default": "hosted"},
            "provider": {"type": "string", "enum": ["auto", "replicate", "fal"], "default": "auto"},
            "model": {"type": "string", "minLength": 1, "maxLength": 200},
            "output_format": {"type": "string", "enum": ["png", "jpg", "webp"], "default": "png"},
            "max_cost_usd": {"type": "number", "minimum": 0},
            "require_known_cost": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        fal_client: FalClient | None = None,
        replicate_client: ReplicateClient | None = None,
        local_inpainter: Callable[[Image.Image, Image.Image], Image.Image] | None = None,
        settings: Settings | None = None,
        budget: CostBudget | None = None,
        pricing_overrides: Mapping[str, dict[str, Any] | None] | None = None,
    ) -> None:
        super().__init__(
            fal_client=fal_client,
            replicate_client=replicate_client,
            settings=settings,
            budget=budget,
            pricing_overrides=pricing_overrides,
        )
        self._local_inpainter = local_inpainter

    def _local_lama_available(self) -> bool:
        return self._local_inpainter is not None or importlib.util.find_spec("simple_lama_inpainting") is not None

    def available(self, backend: str = "auto") -> tuple[bool, str]:
        if backend == "local":
            if self._local_lama_available():
                return True, ""
            return False, "local LaMa backend requires optional package simple-lama-inpainting (Apache-2.0)"
        prov, _model, reason = _resolve_hosted_provider(
            {},
            preferred_order=("replicate", "fal"),
            fal_default=DEFAULT_OBJECT_REMOVE_FAL_MODEL,
            replicate_default=DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        if prov is not None:
            return True, ""
        if backend == "auto" and self._local_lama_available():
            return True, ""
        return False, f"{reason} (or install simple-lama-inpainting for backend='local')"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        dims = _probe_image(inputs.get("image"), "image", errors)
        _validate_rights_attestation(params, errors)
        _validate_not_third_party_mark(params, errors)

        mask_path = inputs.get("mask")
        if mask_path is not None:
            _probe_image(mask_path, "mask", errors)

        boxes: list[tuple[int, int, int, int]] = []
        if dims is not None:
            boxes = _collect_boxes(params, dims[0], dims[1], errors)
        elif "box" in params or "boxes" in params:
            # Bounds cannot be verified when image failed to open.
            pass

        if mask_path is None and not boxes and "box" not in params and "boxes" not in params:
            errors.append({"path": "inputs.mask", "message": "provide a mask image input or box/boxes in params"})

        dilate_px = params.get("dilate_px", 4)
        if isinstance(dilate_px, bool) or not isinstance(dilate_px, int) or not 0 <= dilate_px <= 64:
            errors.append({"path": "params.dilate_px", "message": "dilate_px must be an integer between 0 and 64"})

        backend = params.get("backend", "hosted")
        if backend not in ("hosted", "local", "auto"):
            errors.append({"path": "params.backend", "message": "backend must be 'hosted', 'local', or 'auto'"})

        out_fmt = params.get("output_format", "png")
        if out_fmt not in OUTPUT_FORMATS:
            errors.append(
                {"path": "params.output_format", "message": f"output_format must be one of {', '.join(OUTPUT_FORMATS)}"}
            )

        _validate_common_cost_and_provider(params, errors)
        _check_model_allowed(params.get("model"), errors=errors)

        if errors:
            raise ToolInputError(errors)

    def estimate_cost(self, inputs: dict[str, Path], params: dict[str, Any]) -> CostEstimate:
        self.validate(inputs, params)
        backend = str(params.get("backend", "hosted"))
        if backend == "local":
            return CostEstimate(
                estimated_usd=0.0,
                provider="local",
                model=LOCAL_LAMA_MODEL,
                unit="run",
                quantity=1.0,
                unit_price_usd=0.0,
                reason=None,
            )
        prov, model, _reason = _resolve_hosted_provider(
            params,
            preferred_order=("replicate", "fal"),
            fal_default=DEFAULT_OBJECT_REMOVE_FAL_MODEL,
            replicate_default=DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        if prov is None and backend == "auto" and self._local_lama_available():
            return CostEstimate(
                estimated_usd=0.0,
                provider="local",
                model=LOCAL_LAMA_MODEL,
                unit="run",
                quantity=1.0,
                unit_price_usd=0.0,
                reason=None,
            )
        resolved_prov = prov or (
            params.get("provider") if params.get("provider") in ("fal", "replicate") else "replicate"
        )
        with Image.open(inputs["image"]) as src:
            w, h = src.size
        qty = (w * h) / 1_000_000.0 if resolved_prov == "fal" else 1.0
        unit = "megapixel" if resolved_prov == "fal" else "run"
        return self._estimate(resolved_prov, model, quantity=qty, expected_unit=unit)

    def _run_local_lama(self, src_rgb: Image.Image, mask: Image.Image) -> Image.Image:
        if self._local_inpainter is not None:
            return self._local_inpainter(src_rgb, mask)
        if importlib.util.find_spec("simple_lama_inpainting") is None:
            raise ProviderError(
                "local LaMa backend requires optional package simple-lama-inpainting (Apache-2.0)",
                retryable=False,
            )
        from simple_lama_inpainting import SimpleLama  # type: ignore[import-not-found]

        return SimpleLama()(src_rgb, mask)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        rights_errors: list[dict[str, str]] = []
        attestation = _validate_rights_attestation(params, rights_errors)
        assert attestation is not None

        with Image.open(inputs["image"]) as raw_src:
            src_rgb = raw_src.convert("RGB")
            w, h = src_rgb.size
            box_errors: list[dict[str, str]] = []
            boxes = _collect_boxes(params, w, h, box_errors)
            mask = _build_mask_image(
                w,
                h,
                mask_path=inputs.get("mask"),
                boxes=boxes,
                dilate_px=int(params.get("dilate_px", 4)),
            )

        masked_pixels = sum(mask.histogram()[128:])
        if masked_pixels == 0:
            raise ToolInputError([{"path": "inputs.mask", "message": "mask contains no selected pixels to remove"}])

        out_fmt = str(params.get("output_format", "png"))
        pil_fmt, _mime = OUTPUT_FORMATS[out_fmt]
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"cleaned.{out_fmt}"

        backend = str(params.get("backend", "hosted"))
        prov, model, reason = _resolve_hosted_provider(
            params,
            preferred_order=("replicate", "fal"),
            fal_default=DEFAULT_OBJECT_REMOVE_FAL_MODEL,
            replicate_default=DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )

        use_local = backend == "local" or (backend == "auto" and prov is None and self._local_lama_available())
        gen_req_dict: dict[str, Any] | None = None
        ledger_name: str | None = None
        if use_local:
            estimate = CostEstimate(
                estimated_usd=0.0,
                provider="local",
                model=LOCAL_LAMA_MODEL,
                unit="run",
                quantity=1.0,
                unit_price_usd=0.0,
                reason=None,
            )
            result_img = self._run_local_lama(src_rgb, mask)
            result_img.convert("RGB").save(dest, format=pil_fmt)
            used_provider = "local"
            used_model = LOCAL_LAMA_MODEL
        else:
            if prov is None:
                raise ProviderError(reason, retryable=False)
            qty = (w * h) / 1_000_000.0 if prov == "fal" else 1.0
            unit = "megapixel" if prov == "fal" else "run"
            estimate = self._estimate(prov, model, quantity=qty, expected_unit=unit)

            image_uri = _image_to_data_uri(src_rgb, "PNG")
            mask_uri = _image_to_data_uri(mask, "PNG")
            prompt = str(params.get("prompt") or "clean natural background seamlessly matching surroundings")

            def _dispatch() -> str | None:
                if prov == "replicate":
                    rep_client, owned = self._acquire_replicate()
                    try:
                        payload: dict[str, Any] = {"image": image_uri, "mask": mask_uri}
                        if "lama" not in model.lower():
                            payload["prompt"] = prompt
                            payload["output_format"] = out_fmt
                        output = rep_client.run(model, payload)
                        urls = output_urls(output)
                        if not urls:
                            raise ProviderError("Replicate inpaint returned no image URL", retryable=False)
                        rep_client.download(urls[0], dest, MAX_IMAGE_BYTES)
                        return None
                    finally:
                        if owned:
                            rep_client.close()
                fal_client, owned = self._acquire_fal()
                try:
                    result = fal_client.run(
                        model,
                        {
                            "image_url": image_uri,
                            "mask_url": mask_uri,
                            "prompt": prompt,
                            "output_format": "jpeg" if out_fmt == "jpg" else out_fmt,
                        },
                    )
                    out_url = _extract_fal_image_url(result)
                    fal_client.download(out_url, dest, MAX_IMAGE_BYTES)
                    return (
                        str(result.get("request_id")) if isinstance(result, dict) and result.get("request_id") else None
                    )
                finally:
                    if owned:
                        fal_client.close()

            gen_req, budget = self._execute_reserved(
                tool_name=self.name,
                estimate=estimate,
                params=params,
                out_dir=out_dir,
                call=_dispatch,
            )
            gen_req_dict = gen_req.to_dict()
            ledger_name = budget.ledger_path.name if budget.ledger_path else None
            used_provider = prov
            used_model = model

        return ToolOutput(
            files=[dest],
            data={
                "width": w,
                "height": h,
                "masked_pixels": masked_pixels,
                "mask_coverage_ratio": round(masked_pixels / (w * h), 6),
                "backend": "local" if use_local else "hosted",
                "provider": used_provider,
                "model": used_model,
                "model_license": _model_license(used_provider, used_model),
                "rights_attestation": attestation.to_dict(),
                "cost_estimate": estimate.to_dict(),
                "generation_request": gen_req_dict,
                "budget_ledger_file": ledger_name,
            },
        )


# --- 3. object-remove-video -----------------------------------------------------------------------------------


class ObjectRemoveVideoTool(_HostedToolMixin, Tool):
    """Temporally consistent object removal across a rights-attested video via Wan 2.1 VACE (Apache-2.0)."""

    name: ClassVar[str] = "object-remove-video"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = (
        "Remove a masked or boxed object across a rights-attested video with temporal consistency via hosted Wan VACE."
    )
    inputs: ClassVar[dict[str, str]] = {"video": "video/*", "mask": "image/* or video/* (optional)"}
    license: ClassVar[str] = "Apache-2.0"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = True
    params_schema: ClassVar[dict[str, Any]] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["rights_attestation"],
        "properties": {
            "rights_attestation": RIGHTS_ATTESTATION_SCHEMA,
            "box": BOX_SCHEMA,
            "boxes": {"type": "array", "minItems": 1, "items": BOX_SCHEMA},
            "dilate_px": {"type": "integer", "minimum": 0, "maximum": 64, "default": 4},
            "prompt": {
                "type": "string",
                "maxLength": 1000,
                "default": "clean temporally consistent background matching surrounding scene",
            },
            "target": {"type": "string", "maxLength": 300},
            "reason": {"type": "string", "maxLength": 500},
            "subject_owner": {"type": "string", "maxLength": 80},
            "third_party_mark": {"type": "boolean", "const": False},
            "provider": {"type": "string", "enum": ["auto", "fal", "replicate"], "default": "auto"},
            "model": {"type": "string", "minLength": 1, "maxLength": 200},
            "max_cost_usd": {"type": "number", "minimum": 0},
            "require_known_cost": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    }

    def available(self) -> tuple[bool, str]:
        prov, _model, reason = _resolve_hosted_provider(
            {},
            preferred_order=("fal", "replicate"),
            fal_default=DEFAULT_VIDEO_REMOVE_FAL_MODEL,
            replicate_default=DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        return (True, "") if prov else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        probed = _probe_video(inputs.get("video"), errors)
        _validate_rights_attestation(params, errors)
        _validate_not_third_party_mark(params, errors)

        mask_path = inputs.get("mask")
        if mask_path is not None and (not isinstance(mask_path, Path) or not mask_path.is_file()):
            errors.append({"path": "inputs.mask", "message": "mask path must point to an existing file"})

        boxes: list[tuple[int, int, int, int]] = []
        if probed is not None:
            boxes = _collect_boxes(params, probed[0], probed[1], errors)

        if mask_path is None and not boxes and "box" not in params and "boxes" not in params:
            errors.append({"path": "inputs.mask", "message": "provide a mask image/video input or box/boxes in params"})

        dilate_px = params.get("dilate_px", 4)
        if isinstance(dilate_px, bool) or not isinstance(dilate_px, int) or not 0 <= dilate_px <= 64:
            errors.append({"path": "params.dilate_px", "message": "dilate_px must be an integer between 0 and 64"})

        _validate_common_cost_and_provider(params, errors)
        _check_model_allowed(params.get("model"), extra_forbidden=_FORBIDDEN_VIDEO_REMOVE_MODELS, errors=errors)

        if errors:
            raise ToolInputError(errors)

    def estimate_cost(self, inputs: dict[str, Path], params: dict[str, Any]) -> CostEstimate:
        self.validate(inputs, params)
        probe_errors: list[dict[str, str]] = []
        probed = _probe_video(inputs.get("video"), probe_errors)
        assert probed is not None
        _w, _h, duration_s = probed
        prov, model, _reason = _resolve_hosted_provider(
            params,
            preferred_order=("fal", "replicate"),
            fal_default=DEFAULT_VIDEO_REMOVE_FAL_MODEL,
            replicate_default=DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        resolved_prov = prov or (params.get("provider") if params.get("provider") in ("fal", "replicate") else "fal")
        return self._estimate(resolved_prov, model, quantity=duration_s, expected_unit="second")

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        rights_errors: list[dict[str, str]] = []
        attestation = _validate_rights_attestation(params, rights_errors)
        assert attestation is not None

        probe_errors: list[dict[str, str]] = []
        probed = _probe_video(inputs.get("video"), probe_errors)
        assert probed is not None
        width, height, duration_s = probed

        prov, model, reason = _resolve_hosted_provider(
            params,
            preferred_order=("fal", "replicate"),
            fal_default=DEFAULT_VIDEO_REMOVE_FAL_MODEL,
            replicate_default=DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        if prov is None:
            raise ProviderError(reason, retryable=False)

        estimate = self._estimate(prov, model, quantity=duration_s, expected_unit="second")

        mask_path = inputs.get("mask")
        box_errors: list[dict[str, str]] = []
        boxes = _collect_boxes(params, width, height, box_errors)
        if mask_path is not None and _mime_for_path(mask_path, "").startswith("video/"):
            mask_uri = _file_to_data_uri(mask_path, _mime_for_path(mask_path, "video/mp4"))
        else:
            mask_img = _build_mask_image(
                width,
                height,
                mask_path=mask_path,
                boxes=boxes,
                dilate_px=int(params.get("dilate_px", 4)),
            )
            if sum(mask_img.histogram()[128:]) == 0:
                raise ToolInputError([{"path": "inputs.mask", "message": "mask contains no selected pixels to remove"}])
            mask_uri = _image_to_data_uri(mask_img, "PNG")

        video_uri = _file_to_data_uri(inputs["video"], _mime_for_path(inputs["video"], "video/mp4"))
        prompt = str(params.get("prompt") or "clean temporally consistent background matching surrounding scene")

        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / "cleaned.mp4"

        def _dispatch() -> str | None:
            if prov == "fal":
                fal_client, owned = self._acquire_fal()
                try:
                    result = fal_client.run(
                        model,
                        {
                            "video_url": video_uri,
                            "mask_url": mask_uri,
                            "prompt": prompt,
                        },
                    )
                    out_url = _extract_fal_video_url(result)
                    fal_client.download(out_url, dest, MAX_VIDEO_BYTES)
                    return (
                        str(result.get("request_id")) if isinstance(result, dict) and result.get("request_id") else None
                    )
                finally:
                    if owned:
                        fal_client.close()
            rep_client, owned = self._acquire_replicate()
            try:
                output = rep_client.run(
                    model,
                    {
                        "video": video_uri,
                        "mask": mask_uri,
                        "prompt": prompt,
                    },
                )
                urls = output_urls(output)
                if not urls:
                    raise ProviderError("Replicate video removal returned no video URL", retryable=False)
                rep_client.download(urls[0], dest, MAX_VIDEO_BYTES)
                return None
            finally:
                if owned:
                    rep_client.close()

        gen_req, budget = self._execute_reserved(
            tool_name=self.name,
            estimate=estimate,
            params=params,
            out_dir=out_dir,
            call=_dispatch,
        )

        return ToolOutput(
            files=[dest],
            data={
                "width": width,
                "height": height,
                "duration_s": round(duration_s, 3),
                "provider": prov,
                "model": model,
                "model_license": _model_license(prov, model),
                "rights_attestation": attestation.to_dict(),
                "cost_estimate": estimate.to_dict(),
                "generation_request": gen_req.to_dict(),
                "budget_ledger_file": budget.ledger_path.name if budget.ledger_path else None,
            },
        )


# --- 4. talking-photo -----------------------------------------------------------------------------------------


class TalkingPhotoTool(_HostedToolMixin, Tool):
    """Animate a consented portrait photo into a lip-synced video with embedded AI disclosure metadata."""

    name: ClassVar[str] = "talking-photo"
    category: ClassVar[str] = "video"
    summary: ClassVar[str] = (
        "Generate a lip-synced video from a consented portrait photo plus speech audio or text, "
        "with embedded AI disclosure metadata."
    )
    inputs: ClassVar[dict[str, str]] = {
        "image": "image/* (or omit when presenter_id is set)",
        "audio": "audio/* (optional)",
    }
    license: ClassVar[str] = "Apache-2.0"
    needs_consent: ClassVar[bool] = True
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["consent_attestation"],
        "properties": {
            "consent_attestation": CONSENT_ATTESTATION_SCHEMA,
            "presenter_id": {
                "type": "string",
                "minLength": 2,
                "maxLength": 64,
                "description": "Optional saved authorized presenter portrait ID (resolves portrait without re-upload).",
            },
            "text": {
                "type": "string",
                "minLength": 1,
                "maxLength": 5000,
                "description": "Speech text synthesized via Video Studio TTS when inputs.audio is omitted.",
            },
            "voice": {"type": "string", "minLength": 1, "maxLength": 120},
            "resolution": {"type": "string", "enum": ["480p", "720p"], "default": "480p"},
            "prompt": {
                "type": "string",
                "maxLength": 1000,
                "default": "natural expressive speaking portrait with subtle head motion and synchronized lip movement",
            },
            "provider": {"type": "string", "enum": ["auto", "fal", "replicate"], "default": "auto"},
            "model": {"type": "string", "minLength": 1, "maxLength": 200},
            "max_cost_usd": {"type": "number", "minimum": 0},
            "require_known_cost": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        fal_client: FalClient | None = None,
        replicate_client: ReplicateClient | None = None,
        tts_provider: TTSProvider | None = None,
        settings: Settings | None = None,
        budget: CostBudget | None = None,
        pricing_overrides: Mapping[str, dict[str, Any] | None] | None = None,
        portrait_store: Any = None,
        tenant_id: str | None = None,
    ) -> None:
        super().__init__(
            fal_client=fal_client,
            replicate_client=replicate_client,
            settings=settings,
            budget=budget,
            pricing_overrides=pricing_overrides,
        )
        self._tts_provider = tts_provider
        self._portrait_store = portrait_store
        self._tenant_id = str(tenant_id) if tenant_id is not None else None

    def bind_tenant(self, tenant_id: str | Any, *, settings: Settings | None = None) -> None:
        """Bind authenticated tenant ownership and default portrait store for a registered tool invocation."""
        self._tenant_id = str(tenant_id)
        if settings is not None:
            self._settings = settings
        if self._portrait_store is None:
            from video_studio.presenter_portraits import PresenterPortraitStore

            self._portrait_store = PresenterPortraitStore(self._cfg().data_dir)

    def validate_params(self, params: dict[str, Any]) -> None:
        settings = self._cfg()
        if params.get("text") and params.get("voice") and settings.tts_provider == "fish_audio":
            try:
                approved_fish_voice(settings, params["voice"], self._tenant_id)
            except ProviderError as exc:
                raise ToolInputError([{"path": "params.voice", "message": str(exc)}]) from exc

    def _lookup_character_portrait(self, presenter_id: str, errors: list[dict[str, str]]) -> tuple[Path | None, bool]:
        """Resolve a tenant's active character reference photo through the Character store.

        Returns `(path, matched_character)`: when a character exists but fails consent or digest checks,
        an explicit error is appended to `errors` and `(None, True)` is returned.
        """
        import hashlib as _hashlib
        import uuid as _uuid

        if not self._tenant_id:
            return None, False
        try:
            tid = _uuid.UUID(str(self._tenant_id))
            cid = _uuid.UUID(presenter_id)
        except ValueError:
            return None, False
        from video_studio.characters import CharacterNotFoundError, _char_dir, get_character
        from video_studio.path_guard import PathGuardError, require_regular_file

        root = self._cfg().data_dir
        try:
            char = get_character(root, tid, cid)
            cdir = _char_dir(root, tid, cid)
        except CharacterNotFoundError:
            return None, False

        if char.depicts_real_person:
            att = char.consent_attestation
            if att is None or getattr(att, "confirmed", False) is not True:
                errors.append(
                    {
                        "path": "params.presenter_id",
                        "message": "character depicts a real person and lacks verified consent attestation",
                    }
                )
                return None, True

        if not char.references:
            errors.append(
                {
                    "path": "params.presenter_id",
                    "message": f"character {presenter_id!r} has no stored reference portrait",
                }
            )
            return None, True

        for ref in char.references:
            cand = cdir / "references" / f"{ref.reference_id}{ref.canonical_ext}"
            try:
                checked = require_regular_file(
                    cand, allowed_root=cdir, max_bytes=MAX_IMAGE_BYTES, label="character portrait"
                )
            except PathGuardError:
                continue
            actual_sha = _hashlib.sha256(checked.read_bytes()).hexdigest()
            if actual_sha != ref.sha256:
                errors.append(
                    {
                        "path": "params.presenter_id",
                        "message": f"character {presenter_id!r} reference image failed SHA-256 integrity check",
                    }
                )
                return None, True
            return checked, True

        errors.append(
            {
                "path": "params.presenter_id",
                "message": f"character {presenter_id!r} reference file is missing or invalid",
            }
        )
        return None, True

    def _resolve_portrait_image(
        self, inputs: dict[str, Path], params: dict[str, Any], errors: list[dict[str, str]]
    ) -> Path | None:
        raw_image = inputs.get("image")
        presenter_id = params.get("presenter_id")
        if raw_image is not None and presenter_id is not None:
            errors.append(
                {
                    "path": "params.presenter_id",
                    "message": "provide either inputs.image or params.presenter_id, not both",
                }
            )
            return None
        if raw_image is not None:
            _probe_image(raw_image, "image", errors)
            return raw_image
        if presenter_id is None:
            _probe_image(None, "image", errors)
            return None
        if not isinstance(presenter_id, str) or not presenter_id.strip():
            errors.append({"path": "params.presenter_id", "message": "presenter_id must be a non-empty string"})
            return None
        if not self._tenant_id:
            errors.append(
                {
                    "path": "params.presenter_id",
                    "message": "presenter_id requires an authenticated tenant_id bound to the tool",
                }
            )
            return None
        from video_studio.presenter_portraits import PresenterPortraitNotFoundError, PresenterPortraitStore

        store = self._portrait_store or PresenterPortraitStore(self._cfg().data_dir)
        pid = presenter_id.strip()
        try:
            portrait = store.get_portrait(self._tenant_id, pid)
            _probe_image(portrait.image_path, "image", errors)
            return portrait.image_path
        except PresenterPortraitNotFoundError:
            char_img, matched_char = self._lookup_character_portrait(pid, errors)
            if char_img is not None:
                _probe_image(char_img, "image", errors)
                return char_img
            if not matched_char:
                errors.append(
                    {"path": "params.presenter_id", "message": f"presenter portrait {presenter_id!r} not found"}
                )
            return None

    def available(self) -> tuple[bool, str]:
        prov, _model, reason = _resolve_hosted_provider(
            {},
            preferred_order=("replicate", "fal"),
            fal_default=DEFAULT_TALKING_PHOTO_FAL_MODEL,
            replicate_default=DEFAULT_TALKING_PHOTO_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        return (True, "") if prov else (False, reason)

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        self._resolve_portrait_image(inputs, params, errors)
        _validate_consent_attestation(params, errors)

        audio_path = inputs.get("audio")
        text = params.get("text")
        has_audio = audio_path is not None
        has_text = isinstance(text, str) and bool(text.strip())
        if text is not None and not isinstance(text, str):
            errors.append({"path": "params.text", "message": "text must be a string"})
        elif isinstance(text, str) and not text.strip():
            errors.append({"path": "params.text", "message": "text must be non-empty when provided"})

        if has_audio and has_text:
            errors.append({"path": "params.text", "message": "provide either inputs.audio or params.text, not both"})
        elif not has_audio and not has_text:
            errors.append({"path": "inputs.audio", "message": "provide inputs.audio or params.text"})

        if has_audio:
            if not isinstance(audio_path, Path) or not audio_path.is_file():
                errors.append({"path": "inputs.audio", "message": "audio input must point to an existing file"})
            elif _probe_audio_duration(audio_path) is None:
                errors.append({"path": "inputs.audio", "message": "could not measure audio duration"})

        resolution = params.get("resolution", "480p")
        if resolution not in ("480p", "720p"):
            errors.append({"path": "params.resolution", "message": "resolution must be '480p' or '720p'"})

        _validate_common_cost_and_provider(params, errors)
        _check_model_allowed(params.get("model"), extra_forbidden=_FORBIDDEN_TALKING_MODELS, errors=errors)

        if errors:
            raise ToolInputError(errors)

    def _estimate_text_seconds(self, text: str) -> float:
        words = max(1, len(text.split()))
        return round(max(1.0, words / 2.6), 3)

    def estimate_cost(self, inputs: dict[str, Path], params: dict[str, Any]) -> CostEstimate:
        self.validate(inputs, params)
        prov, model, _reason = _resolve_hosted_provider(
            params,
            preferred_order=("replicate", "fal"),
            fal_default=DEFAULT_TALKING_PHOTO_FAL_MODEL,
            replicate_default=DEFAULT_TALKING_PHOTO_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        resolved_prov = prov or (
            params.get("provider") if params.get("provider") in ("fal", "replicate") else "replicate"
        )
        audio_path = inputs.get("audio")
        if audio_path is not None:
            duration_s = _probe_audio_duration(audio_path)
        else:
            duration_s = self._estimate_text_seconds(str(params["text"]))
        return self._estimate(
            resolved_prov,
            model,
            quantity=duration_s,
            expected_unit="second",
            resolution=str(params.get("resolution", "480p")),
        )

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        consent_errors: list[dict[str, str]] = []
        consent = _validate_consent_attestation(params, consent_errors)
        assert consent is not None

        prov, model, reason = _resolve_hosted_provider(
            params,
            preferred_order=("replicate", "fal"),
            fal_default=DEFAULT_TALKING_PHOTO_FAL_MODEL,
            replicate_default=DEFAULT_TALKING_PHOTO_REPLICATE_MODEL,
            settings=self._cfg(),
            has_injected_fal=self._fal_client is not None,
            has_injected_replicate=self._replicate_client is not None,
        )
        if prov is None:
            raise ProviderError(reason, retryable=False)

        out_dir.mkdir(parents=True, exist_ok=True)
        audio_path = inputs.get("audio")
        audio_source = "upload"
        if audio_path is None:
            audio_source = "tts"
            tts = self._tts_provider or _build_tts_provider(
                self._cfg(), voice=params.get("voice"), tenant_id=self._tenant_id
            )
            audio_path = tts.synthesize(str(params["text"]), out_dir / "speech.wav")

        duration_s = _probe_audio_duration(audio_path)
        resolution = str(params.get("resolution", "480p"))
        estimate = self._estimate(
            prov,
            model,
            quantity=duration_s,
            expected_unit="second",
            resolution=resolution,
        )

        portrait_errors: list[dict[str, str]] = []
        portrait_image = self._resolve_portrait_image(inputs, params, portrait_errors)
        assert portrait_image is not None
        image_uri = _file_to_data_uri(portrait_image, _mime_for_path(portrait_image, "image/png"), MAX_IMAGE_BYTES)
        audio_uri = _file_to_data_uri(audio_path, _mime_for_path(audio_path, "audio/wav"), MAX_AUDIO_UPLOAD_BYTES)
        prompt = str(
            params.get("prompt")
            or "natural expressive speaking portrait with subtle head motion and synchronized lip movement"
        )

        raw_mp4 = out_dir / "talking_raw.mp4"
        final_mp4 = out_dir / "talking_photo.mp4"

        def _dispatch() -> str | None:
            if prov == "fal":
                fal_client, owned = self._acquire_fal()
                try:
                    result = fal_client.run(
                        model,
                        {
                            "image_url": image_uri,
                            "audio_url": audio_uri,
                            "resolution": resolution,
                        },
                    )
                    out_url = _extract_fal_video_url(result)
                    fal_client.download(out_url, raw_mp4, MAX_VIDEO_BYTES)
                    return (
                        str(result.get("request_id")) if isinstance(result, dict) and result.get("request_id") else None
                    )
                finally:
                    if owned:
                        fal_client.close()
            rep_client, owned = self._acquire_replicate()
            try:
                output = rep_client.run(
                    model,
                    {
                        "image": image_uri,
                        "audio": audio_uri,
                        "prompt": prompt,
                        "resolution": resolution,
                    },
                )
                urls = output_urls(output)
                if not urls:
                    raise ProviderError("Replicate talking-photo returned no video URL", retryable=False)
                rep_client.download(urls[0], raw_mp4, MAX_VIDEO_BYTES)
                return None
            finally:
                if owned:
                    rep_client.close()

        gen_req, budget = self._execute_reserved(
            tool_name=self.name,
            estimate=estimate,
            params=params,
            out_dir=out_dir,
            call=_dispatch,
        )

        model_license = _model_license(prov, model)
        ai_disclosure = {
            "ai_generated": True,
            "disclosure": "AI-generated lip-synced portrait video (synthetic media)",
            "generator": "video-studio:talking-photo",
            "provider": prov,
            "model": model,
            "model_license": model_license,
            "embedded_in_container": True,
        }
        try:
            _embed_ai_disclosure_mp4(raw_mp4, final_mp4, ai_disclosure)
        finally:
            raw_mp4.unlink(missing_ok=True)

        return ToolOutput(
            files=[final_mp4],
            data={
                "audio_source": audio_source,
                **({"presenter_id": params["presenter_id"]} if params.get("presenter_id") else {}),
                "duration_s": round(duration_s, 3) if duration_s is not None else None,
                "resolution": resolution,
                "provider": prov,
                "model": model,
                "model_license": model_license,
                "consent_attestation": consent,
                "ai_disclosure": ai_disclosure,
                "cost_estimate": estimate.to_dict(),
                "generation_request": gen_req.to_dict(),
                "budget_ledger_file": budget.ledger_path.name if budget.ledger_path else None,
            },
        )
