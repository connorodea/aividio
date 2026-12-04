"""Queue bounded renders of immutable, tenant-owned creative designs."""

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ValidationError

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
