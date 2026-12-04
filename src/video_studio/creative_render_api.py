"""Queue bounded renders of immutable, tenant-owned creative designs."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import ValidationError

from video_studio.api import DbSession, JobOut, TenantId
from video_studio.creative_element_api import _read_json
from video_studio.creative_render_job import MAX_RENDER_REQUEST_BYTES, RenderRequest, validate_audio, validate_input
from video_studio.studio_api import _replay, queue
from video_studio.usage import CREATIVE_RENDER_KIND

router = APIRouter(prefix="/v1/creative/renders")
RenderKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")]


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
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/CreativeRenderRequest"}}},
        },
    },
)
def submit_render(
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: RenderKey,
    request: Annotated[RenderRequest, Depends(_read_render)],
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
    )
