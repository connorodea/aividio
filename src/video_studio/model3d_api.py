"""Authenticated HTTP routes for Sculta 3D modeling and Three.js 3D camera shots.

GET  /v1/model3d/status   availability of external Sculta binary + headless Chromium renderer
POST /v1/model3d/eval     evaluate Sculta-Pipe source -> GLB/PNG/SVG + inspect/lint JSON
POST /v1/model3d/shot     render a GLB with Three.js camera move + lighting -> deterministic MP4
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import tempfile
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from video_studio import sculta
from video_studio.api import TenantId
from video_studio.compute_quota import (
    ComputeConcurrencyExceeded,
    acquire_cpu_slot,
    raise_cpu_concurrency_http_error,
)
from video_studio.config import get_settings
from video_studio.db import Tenant, session_scope
from video_studio.graphics.model3d_shot import (
    CAMERA_MOVES,
    LIGHTING_PRESETS,
    MAX_GLB_BYTES,
    CameraMove,
    LightingPreset,
    render_glb_shot,
    shot_renderer_status,
    validate_glb,
)
from video_studio.graphics.render import GraphicsRenderError
from video_studio.observability import audit
from video_studio.spend import cpu_ops_limit

router = APIRouter(prefix="/v1/model3d")

_MAX_GLB_B64_CHARS = ((MAX_GLB_BYTES + 2) // 3) * 4 + 1024


def _tenant_cpu_limit(tenant_id: uuid.UUID) -> int:
    """Resolve `max_concurrent_cpu_ops` for `tenant_id` without holding a DB connection during subprocess execution."""
    settings = get_settings()
    plan_name = "free"
    try:
        with session_scope() as db:
            tenant = db.get(Tenant, tenant_id)
            if tenant is not None:
                plan_name = tenant.plan
    except Exception:
        # Standalone route unit tests without a DB default to the free-plan CPU concurrency limit.
        plan_name = "free"
    return cpu_ops_limit(settings, plan_name)


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Model3DEvalIn(_StrictIn):
    pipe_source: str = Field(min_length=1, max_length=sculta.MAX_PIPE_BYTES)
    outputs: list[str] = Field(default_factory=lambda: ["glb", "png", "svg"])
    strict: bool = True
    critique: bool = False
    scene: bool = False
    view: Literal["quad", "front", "back", "right", "left", "top", "iso"] = "quad"
    size: int = Field(default=512, ge=64, le=2048)
    unit: Literal["m", "cm", "mm", "um", "in", "ft"] = "m"
    timeout_s: float = Field(default=sculta.DEFAULT_TIMEOUT_S, gt=0, le=sculta.MAX_TIMEOUT_S)


class Model3DEvalOut(BaseModel):
    ok: bool
    runner: str
    inspect: dict[str, Any]
    lint: dict[str, Any]
    artifacts: dict[str, str]
    sizes: dict[str, int]
    sha256: dict[str, str]


class Model3DShotIn(_StrictIn):
    glb_b64: str = Field(min_length=1, max_length=_MAX_GLB_B64_CHARS)
    move: CameraMove = "turntable"
    lighting: LightingPreset = "studio"
    seconds: float = Field(default=6.0, gt=0, le=60.0)
    width: int = Field(default=1080, ge=64, le=1920)
    height: int = Field(default=1080, ge=64, le=1920)
    fps: int = Field(default=30, ge=1, le=60)
    background: str = Field(default="#0f141e", pattern=r"^#[0-9a-fA-F]{6}$")
    timeout_s: float = Field(default=180.0, gt=0, le=300.0)


class Model3DShotOut(BaseModel):
    ok: bool
    move: CameraMove
    lighting: LightingPreset
    width: int
    height: int
    fps: int
    frames: int
    duration_s: float
    size_bytes: int
    sha256: str
    mp4_b64: str


@router.get("/status")
async def model3d_status(tenant_id: TenantId) -> dict[str, Any]:
    """Report availability of the external Sculta binary and the 3D shot Chromium renderer."""
    del tenant_id
    sculta_ok, sculta_detail = await run_in_threadpool(sculta.available)
    shot_ok, shot_detail = await run_in_threadpool(shot_renderer_status)
    return {
        "sculta": {
            "available": sculta_ok,
            "detail": sculta_detail,
            "pinned_version": sculta.PINNED_VERSION,
            "pinned_tag": sculta.PINNED_TAG,
            "license": "GPL-3.0-or-later (external subprocess only)",
        },
        "shot_renderer": {
            "available": shot_ok,
            "detail": shot_detail,
        },
        "outputs": sorted(sculta.VALID_OUTPUTS),
        "moves": list(CAMERA_MOVES),
        "lighting_presets": list(LIGHTING_PRESETS),
    }


@router.post("/eval", response_model=Model3DEvalOut)
async def model3d_eval(tenant_id: TenantId, body: Model3DEvalIn) -> Model3DEvalOut:
    """Evaluate a Sculta-Pipe script in a sandboxed subprocess and return artifacts + inspect/lint JSON."""
    cpu_limit = await run_in_threadpool(_tenant_cpu_limit, tenant_id)
    try:
        with acquire_cpu_slot(
            tenant_id,
            cpu_limit,
            lease_ttl_s=body.timeout_s + 30.0,
            operation="model3d.eval",
        ):
            result = await run_in_threadpool(
                sculta.eval,
                body.pipe_source,
                outputs=body.outputs,
                strict=body.strict,
                critique=body.critique,
                scene=body.scene,
                view=body.view,
                size=body.size,
                unit=body.unit,
                timeout=body.timeout_s,
            )
    except ComputeConcurrencyExceeded as exc:
        raise_cpu_concurrency_http_error(exc)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except sculta.ScultaUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except sculta.ScultaTimeoutError as exc:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, str(exc)) from exc
    except sculta.ScultaStrictError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"strict geometry check failed: {exc}") from exc
    except sculta.ScultaError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    artifacts = {f"{ext}_b64": base64.b64encode(data).decode("ascii") for ext, data in result.outputs.items()}
    sizes = {ext: len(data) for ext, data in result.outputs.items()}
    digests = {ext: hashlib.sha256(data).hexdigest() for ext, data in result.outputs.items()}
    audit("model3d.eval", tenant_id=str(tenant_id), outputs=sorted(result.outputs), strict=body.strict)
    return Model3DEvalOut(
        ok=result.ok,
        runner=result.runner,
        inspect=result.inspect,
        lint=result.lint,
        artifacts=artifacts,
        sizes=sizes,
        sha256=digests,
    )


def _render_shot_bytes(glb_bytes: bytes, body: Model3DShotIn) -> tuple[bytes, int]:
    with tempfile.TemporaryDirectory(prefix="vs-model3d-shot-") as tmp_raw:
        out_path = Path(tmp_raw) / "shot.mp4"
        receipt = render_glb_shot(
            glb_bytes,
            out_path,
            move=body.move,
            lighting=body.lighting,
            seconds=body.seconds,
            width=body.width,
            height=body.height,
            fps=body.fps,
            background=body.background,
            timeout_s=body.timeout_s,
        )
        return out_path.read_bytes(), receipt.frames


@router.post("/shot", response_model=Model3DShotOut)
async def model3d_shot(tenant_id: TenantId, body: Model3DShotIn) -> Model3DShotOut:
    """Render a GLB mesh to a deterministic MP4 shot using the existing Chromium + Three.js renderer."""
    if body.width % 2 or body.height % 2:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "width and height must be even integers")
    try:
        glb_bytes = base64.b64decode(body.glb_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "glb_b64 must be valid base64") from exc
    try:
        validate_glb(glb_bytes)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    cpu_limit = await run_in_threadpool(_tenant_cpu_limit, tenant_id)
    try:
        with acquire_cpu_slot(
            tenant_id,
            cpu_limit,
            lease_ttl_s=body.timeout_s + 30.0,
            operation="model3d.shot",
        ):
            mp4_bytes, frames = await run_in_threadpool(_render_shot_bytes, glb_bytes, body)
    except ComputeConcurrencyExceeded as exc:
        raise_cpu_concurrency_http_error(exc)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except GraphicsRenderError as exc:
        msg = str(exc)
        if "unavailable" in msg.lower():
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, msg) from exc
        if "wall-clock limit" in msg.lower() or "timed out" in msg.lower():
            raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, msg) from exc
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, msg) from exc

    digest = hashlib.sha256(mp4_bytes).hexdigest()
    audit("model3d.shot", tenant_id=str(tenant_id), move=body.move, lighting=body.lighting, frames=frames)
    return Model3DShotOut(
        ok=True,
        move=body.move,
        lighting=body.lighting,
        width=body.width,
        height=body.height,
        fps=body.fps,
        frames=frames,
        duration_s=body.seconds,
        size_bytes=len(mp4_bytes),
        sha256=digest,
        mp4_b64=base64.b64encode(mp4_bytes).decode("ascii"),
    )
