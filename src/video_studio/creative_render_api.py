"""Queue bounded renders of immutable, tenant-owned creative designs."""

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from video_studio.api import DbSession, JobOut, TenantId
from video_studio.creative_element_api import _read_json
from video_studio.creative_render_job import (
    MAX_RENDER_REQUEST_BYTES,
    RenderFormat,
    RenderRequest,
    validate_audio,
    validate_input,
)
from video_studio.studio_api import _replay, queue
from video_studio.usage import CREATIVE_RENDER_KIND

router = APIRouter(prefix="/v1/creative/renders")
RenderKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")]
_REQUEST_BODY = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/CreativeRenderRequest"}}},
    },
}


class RenderEstimate(BaseModel):
    format: RenderFormat
    width: int
    height: int
    frame_count: int
    fps: float
    duration_ms: int
    quota_duration_ms: int


class RenderBenchmarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    width: Annotated[int, Field(strict=True, ge=64, le=1920)] = 1080
    height: Annotated[int, Field(strict=True, ge=64, le=1920)] = 1920
    fps: Annotated[int, Field(strict=True, ge=1, le=60)] = 30
    duration_s: Annotated[float, Field(gt=0, le=30.0)] = 10.0
    chunk_frames: Annotated[int, Field(strict=True, ge=1, le=1800)] = 90
    concurrency: Annotated[int, Field(strict=True, ge=1, le=16)] = 4
    verify_hashes: Annotated[bool, Field(strict=True)] = True

    @model_validator(mode="after")
    def _check_even(self) -> "RenderBenchmarkRequest":
        if self.width % 2 or self.height % 2:
            raise ValueError("width and height must be even")
        return self


class RenderBenchmarkOut(BaseModel):
    width: int
    height: int
    fps: int
    frames: int
    duration_s: float
    chunk_frames: int
    chunk_count: int
    concurrency: int
    serial_elapsed_s: float
    parallel_elapsed_s: float
    concat_elapsed_s: float
    speedup: float
    frame_count_match: bool
    frame_hashes_identical: bool | None
    seam_frames: list[int]
    seam_hashes_identical: bool | None


async def _read_render(request: Request, _tenant: TenantId) -> RenderRequest:
    data = await _read_json(request, MAX_RENDER_REQUEST_BYTES)
    try:
        return RenderRequest.model_validate(data)
    except ValidationError:
        raise HTTPException(422, "invalid creative render request") from None


@router.post(
    "",
    status_code=202,
    responses={
        404: {"description": "The design revision or an input does not exist in this workspace."},
        409: {"description": "The digest or idempotency key does not match."},
        413: {"description": "The request body exceeds the byte limit."},
        422: {"description": "Invalid render options or inputs."},
    },
    openapi_extra=_REQUEST_BODY,
)
def submit_render(
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: RenderKey,
    request: Annotated[RenderRequest, Depends(_read_render)],
) -> JobOut:
    return queue_render(tenant_id, db, idempotency_key, request)


def queue_render(
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: str,
    request: RenderRequest,
    *,
    on_admitted: Callable[[UUID], None] | None = None,
) -> JobOut:
    options = request.model_dump(mode="json")
    replay = _replay(db, tenant_id, CREATIVE_RENDER_KIND, options, idempotency_key)
    if replay is not None:
        return replay
    inputs = validate_input(db, tenant_id, request)

    def lock_inputs() -> None:
        validate_audio(db, tenant_id, request.audio, inputs.composition, lock=True)

    return queue(
        db,
        tenant_id,
        CREATIVE_RENDER_KIND,
        f"Render {request.reference.design_id}",
        options,
        idempotency_key,
        reserved_render_ms=inputs.reservation_ms,
        lock_inputs=lock_inputs if request.audio else None,
        on_admitted=on_admitted,
    )


@router.post("/estimate", openapi_extra=_REQUEST_BODY)
def estimate_render(
    tenant_id: TenantId,
    db: DbSession,
    request: Annotated[RenderRequest, Depends(_read_render)],
) -> RenderEstimate:
    inputs = validate_input(db, tenant_id, request)
    composition = inputs.composition
    return RenderEstimate(
        format=request.format,
        width=composition.width,
        height=composition.height,
        frame_count=composition.frame_count if request.format == "mp4" else 1,
        fps=composition.fps,
        duration_ms=inputs.duration_ms,
        quota_duration_ms=inputs.reservation_ms,
    )


@router.post(
    "/benchmark",
    responses={
        422: {"description": "Invalid benchmark parameters."},
        503: {"description": "Headless Chromium renderer or FFmpeg is unavailable."},
    },
)
def benchmark_render(
    _tenant_id: TenantId,
    body: RenderBenchmarkRequest,
) -> RenderBenchmarkOut:
    from video_studio.graphics.chunked_render import benchmark_chunked_render, default_benchmark_spec
    from video_studio.graphics.render import GraphicsRenderError

    spec = default_benchmark_spec(
        width=body.width,
        height=body.height,
        fps=body.fps,
        duration_s=body.duration_s,
    )
    try:
        report = benchmark_chunked_render(
            spec,
            chunk_frames=body.chunk_frames,
            concurrency=body.concurrency,
            verify_hashes=body.verify_hashes,
        )
    except GraphicsRenderError as exc:
        raise HTTPException(503, str(exc)) from None
    return RenderBenchmarkOut(**report)
