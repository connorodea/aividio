"""HappyWan operations for Aividio's tenant-scoped media tools."""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import httpx
from PIL import Image

from video_studio import ingest
from video_studio.config import Settings, get_settings
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.providers.protoface import MODEL, MediaInput, ProtofaceClient, video_seconds
from video_studio.tools.base import Tool, ToolInputError, ToolOutput
from video_studio.tools.video_basic import _validate_params

RATIOS = ["adaptive", "16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
REFERENCE_SLOT = re.compile(r"reference_(image|audio|video)_([1-9][0-9]?)")
MAX_REFERENCES = {"image": 50, "video": 10, "audio": 10}
MEDIA_TYPES = {"image": "image/*", "audio": "audio/*", "video": "video/*"}


def _error(field: str, message: str) -> ToolInputError:
    return ToolInputError([{"path": field, "message": message}])


def _schema(*, prompt_required: bool = False, edit: bool = False, aspect_ratio: str = "adaptive") -> dict:
    props = {
        "prompt": {"type": "string", "minLength": 1, "maxLength": 5000 if edit else 25000},
        "resolution": {"type": "string", "enum": ["480p", "720p", "1080p", "4k"], "default": "720p"},
        "generate_audio": {"type": "boolean", "default": True},
        "economy_mode": {"type": "boolean", "default": False},
        "max_cost_usd": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "Optional lower spend limit for this run.",
        },
    }
    if not edit:
        props.update(
            {
                "duration": {"type": "integer", "minimum": 2, "maximum": 45, "default": 5},
                "aspect_ratio": {"type": "string", "enum": RATIOS, "default": aspect_ratio},
            }
        )
    return {
        "type": "object",
        "properties": props,
        "required": ["prompt"] if prompt_required else [],
        "additionalProperties": False,
    }


def _media(path: Path, kind: str, slot: str, operation: str, asset_limit: int) -> MediaInput:
    try:
        size = path.stat().st_size
        if not path.is_file() or not size:
            raise ValueError("file is empty or missing")
        limited_media = operation in ("video.animate", "video.reference")
        limit = (
            min(asset_limit, {"image": 30_000_000, "video": 200_000_000, "audio": 15_000_000}[kind])
            if limited_media
            else asset_limit
        )
        if size > limit:
            raise ValueError(f"file exceeds the {limit} byte limit")
        if kind == "image":
            with Image.open(path) as image:
                mime = Image.MIME.get(image.format)
                if mime not in {
                    "image/png",
                    "image/jpeg",
                    "image/webp",
                    "image/bmp",
                    "image/tiff",
                    "image/gif",
                    "image/heif",
                    "image/heic",
                }:
                    raise ValueError("unsupported image format")
                if limited_media and (
                    min(image.size) < 240 or max(image.size) > 8000 or max(image.size) > 8 * min(image.size)
                ):
                    raise ValueError("image dimensions must be 240–8000 pixels with an aspect ratio of at most 8:1")
                image.verify()
            return MediaInput(path, mime)
        if kind == "video":
            seconds = video_seconds(path)
            mime = "video/quicktime" if path.suffix.lower() == ".mov" else "video/mp4"
        else:
            family = ingest.sniff_audio(path)
            if family not in ("mp3", "wav"):
                raise ValueError("expected WAV or MP3 reference audio")
            info = ingest.ffprobe(path, demuxer=family)
            seconds = Decimal(str(info["format"]["duration"]))
            mime = "audio/mpeg" if family == "mp3" else "audio/wav"
        if not seconds.is_finite() or seconds < 2 or (slot != "video" and seconds > 45):
            raise ValueError("source video must be at least 2 seconds; references must be 2 to 45 seconds")
        return MediaInput(path, mime, seconds)
    except (OSError, ValueError, ArithmeticError, KeyError, ProviderError) as exc:
        raise _error(f"inputs.{slot}", str(exc)) from exc


class HappyWanTool(Tool):
    category = "video"
    license = "Hosted API (Protoface terms and applicable model terms)"
    operation: ClassVar[str]
    reference_kinds: ClassVar[tuple[str, ...]] = ()

    def __init__(self) -> None:
        self.settings = get_settings()
        self.job_id: uuid.UUID | None = None
        self.tenant_id: uuid.UUID | None = None

    def bind_job(self, tenant_id: uuid.UUID, job_id: uuid.UUID, settings: Settings) -> None:
        self.settings, self.tenant_id, self.job_id = settings, tenant_id, job_id

    def available(self) -> tuple[bool, str]:
        if self.settings.protoface_api_key.strip():
            return True, ""
        return False, "Set VS_PROTOFACE_API_KEY to enable HappyWan."

    def validate_params(self, params: dict[str, Any]) -> None:
        _validate_params(params, self.params_schema)
        if any(value is None for value in params.values()):
            raise _error("params", "omit optional values instead of sending null")
        if "prompt" in params and not params["prompt"].strip():
            raise _error("params.prompt", "prompt cannot be blank")

    def validate_input_keys(self, keys: Collection[str]) -> None:
        if self.operation == "video.edit" and "video" not in keys:
            raise _error("inputs.video", "editing requires a source video")
        if self.operation in ("video.animate", "video.reference") and not keys:
            raise _error("inputs", "at least one media input is required")
        slots: dict[str, list[int]] = {}
        for key in keys:
            ref = REFERENCE_SLOT.fullmatch(key)
            if ref and ref[1] in self.reference_kinds and int(ref[2]) <= MAX_REFERENCES[ref[1]]:
                slots.setdefault(ref[1], []).append(int(ref[2]))
            elif key not in self.inputs:
                raise _error(f"inputs.{key}", "unsupported input for this operation")
        for kind, indices in slots.items():
            if sorted(indices) != list(range(1, len(indices) + 1)):
                raise _error("inputs", f"number {kind} references consecutively from 1")

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        self.validate_params(params)
        self.validate_input_keys(inputs.keys())

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        ok, reason = self.available()
        if not ok:
            raise ProviderError(reason, retryable=False)
        payload = {key: spec["default"] for key, spec in self.params_schema["properties"].items() if "default" in spec}
        payload.update({k: v for k, v in params.items() if k != "max_cost_usd"}, operation=self.operation)
        references: dict[str, list[tuple[int, MediaInput]]] = {}
        for key, path in inputs.items():
            if ref := REFERENCE_SLOT.fullmatch(key):
                references.setdefault(ref[1], []).append(
                    (int(ref[2]), _media(path, ref[1], key, self.operation, self.settings.asset_max_bytes))
                )
            else:
                payload[key] = _media(
                    path,
                    "image" if key in ("image", "last_image") else "video",
                    key,
                    self.operation,
                    self.settings.asset_max_bytes,
                )
        for kind, items in references.items():
            media = [item for _, item in sorted(items)]
            if sum(item.seconds for item in media) > 45:
                raise _error("inputs", f"combined {kind} reference duration exceeds 45 seconds")
            payload[f"reference_{kind}s"] = media

        cap = min(
            self.settings.protoface_max_usd_per_job, params.get("max_cost_usd", self.settings.protoface_max_usd_per_job)
        )
        budget = CostBudget.for_job(
            self.settings, cap, tenant_id=self.tenant_id, job_id=self.job_id, provider="protoface", model=MODEL
        )
        key = budget.make_key("protoface", self.operation, None if self.job_id else uuid.uuid4())
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / "happywan.mp4"
        with httpx.Client(trust_env=False) as http:
            client = ProtofaceClient(self.settings.protoface_api_key.strip(), http, self.settings.protoface_timeout_s)
            data = client.generate(payload, budget, key, dest)
        return ToolOutput([dest], data=data)


class HappyWanGenerate(HappyWanTool):
    name = "happywan-generate"
    operation = "video.generate"
    summary = "Generate a HappyWan video from a scene description."
    inputs: ClassVar[dict[str, str]] = {}
    params_schema = _schema(prompt_required=True, aspect_ratio="16:9")


class HappyWanAnimate(HappyWanTool):
    name = "happywan-animate"
    operation = "video.animate"
    summary = "Animate an opening frame, a closing frame, or both with HappyWan."
    inputs: ClassVar[dict[str, str]] = {"image": "image/*", "last_image": "image/*"}
    params_schema = _schema()


class HappyWanEdit(HappyWanTool):
    name = "happywan-edit"
    operation = "video.edit"
    summary = "Edit a source video with HappyWan and optional image or audio references."
    reference_kinds = ("image", "audio")
    inputs: ClassVar[dict[str, str]] = {
        "video": "video/*",
        **{f"reference_{k}_1": MEDIA_TYPES[k] for k in ("image", "audio")},
    }
    params_schema = _schema(prompt_required=True, edit=True)


class HappyWanReference(HappyWanTool):
    name = "happywan-reference"
    operation = "video.reference"
    summary = "Generate a HappyWan video from image, video, or audio references."
    reference_kinds = ("image", "video", "audio")
    inputs: ClassVar[dict[str, str]] = {f"reference_{k}_1": MEDIA_TYPES[k] for k in ("image", "video", "audio")}
    params_schema = _schema()
