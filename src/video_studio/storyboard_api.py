"""REST API for Storyboard / Production Timeline planning layer (/v1/storyboards).

Routes:
  GET    /v1/schemas/storyboard/1               Published Draft 2020-12 JSON Schema
  POST   /v1/storyboards/validate               Stateless validate a storyboard payload (JSON pointers)
  POST   /v1/storyboards/draft                  Draft-tier planner from brief/script (zero paid calls)
  POST   /v1/storyboards/import                 Parse 7-column Markdown or CSV table into a storyboard
  POST   /v1/storyboards                        Create a storyboard (starts awaiting_approval)
  GET    /v1/storyboards                        List tenant storyboards (newest first)
  GET    /v1/storyboards/{storyboard_id}        Inspect one storyboard (404 across tenants)
  PATCH  /v1/storyboards/{storyboard_id}        Update storyboard (bumps revision, resets approval)
  DELETE /v1/storyboards/{storyboard_id}        Delete one storyboard (204)
  POST   /v1/storyboards/{storyboard_id}/validate  Validate a stored storyboard against tenant resources
  POST   /v1/storyboards/{storyboard_id}/approve   Record human approval bound to current content_hash
  POST   /v1/storyboards/{storyboard_id}/compile   Compile approved storyboard -> RenderSpec v1
  POST   /v1/storyboards/{storyboard_id}/render    Compile approved storyboard & queue RenderSpec v1 job
  GET    /v1/storyboards/{storyboard_id}/export    Export as 7-column Markdown (?format=md), CSV, or JSON
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.commissioning.hashing import content_hash
from video_studio.config import get_settings
from video_studio.db import Job, StoryboardRecord, Upload, UploadStatus, utcnow
from video_studio.ingest import upload_kind
from video_studio.observability import audit
from video_studio.render_spec import validate_spec_payload
from video_studio.render_spec_api import RenderJobOut, _owned_render_job, _provider_render_errors, _render_job_out
from video_studio.storage import check_writable
from video_studio.storyboard import (
    MAX_STORYBOARD_BYTES,
    Storyboard,
    StoryboardValidationResult,
    compile_storyboard_to_render_spec,
    draft_storyboard_from_brief,
    export_storyboard_csv,
    export_storyboard_markdown,
    import_storyboard_csv,
    import_storyboard_markdown,
    storyboard_json_schema,
    validate_storyboard_payload,
)
from video_studio.studio_api import _replay, queue
from video_studio.timeline import VERTICAL_CANVAS, CanvasDimension
from video_studio.usage import TIMELINE_RENDER_KIND

router = APIRouter()

StoryboardIdempotencyKey = Annotated[
    str | None,
    Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$"),
]

MAX_STORYBOARDS_PER_TENANT = 500


class _StrictReq(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class StoryboardDraftRequest(_StrictReq):
    title: str = Field(min_length=1, max_length=200)
    brief: str | None = Field(default=None, min_length=3, max_length=5000)
    script: str | None = Field(default=None, min_length=20, max_length=5000)
    canvas: tuple[CanvasDimension, CanvasDimension] = VERTICAL_CANVAS
    fps: int = Field(default=30, ge=12, le=60)
    target_duration_ms: int | None = Field(default=None, ge=1000, le=1_800_000)
    speaker: str = Field(default="Narrator", min_length=1, max_length=120)
    caption_style: str = Field(default="bounce", min_length=1, max_length=64)
    music_bpm: float = Field(default=116.0, ge=40.0, le=240.0)
    duck_to_pct: float = Field(default=25.0, ge=0.0, le=100.0)


class StoryboardImportRequest(_StrictReq):
    format: Literal["md", "markdown", "csv"] = "md"
    content: str = Field(min_length=10, max_length=MAX_STORYBOARD_BYTES)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    canvas: tuple[CanvasDimension, CanvasDimension] = VERTICAL_CANVAS
    fps: int = Field(default=30, ge=12, le=60)
    dry_run: bool = False


class StoryboardApproveRequest(_StrictReq):
    notes: str = Field(default="", max_length=2000)
    content_hash: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="Optional expected content_hash; mismatches answer 409 Conflict.",
    )
    approver: str | None = Field(default=None, max_length=200)


class StoryboardCompileRequest(_StrictReq):
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    narration_mode: Literal["espeak", "tone", "silent"] = "espeak"


class StoryboardOut(BaseModel):
    id: uuid.UUID
    title: str
    schema_version: str
    status: str
    revision: int
    content_hash: str
    approved: bool
    approved_content_hash: str | None = None
    approved_at: datetime | None = None
    approved_by: str | None = None
    approval_notes: str | None = None
    latest_render_job_id: uuid.UUID | None = None
    storyboard: dict[str, Any]
    compiled_render_spec: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class StoryboardCompileOut(BaseModel):
    storyboard_id: uuid.UUID
    revision: int
    content_hash: str
    render_spec: dict[str, Any]
    render_spec_valid: bool
    warnings: list[str] = Field(default_factory=list)


class StoryboardRenderOut(BaseModel):
    storyboard_id: uuid.UUID
    revision: int
    content_hash: str
    render_job: RenderJobOut


def _owned(db: Session, tenant_id: uuid.UUID, storyboard_id: uuid.UUID) -> StoryboardRecord:
    row = db.scalar(
        select(StoryboardRecord).where(
            StoryboardRecord.id == storyboard_id,
            StoryboardRecord.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "storyboard not found")
    return row


def _is_approved(row: StoryboardRecord) -> bool:
    return (
        row.status in ("approved", "rendered")
        and row.approved_content_hash is not None
        and row.approved_content_hash == row.content_hash
    )


def _to_out(row: StoryboardRecord) -> StoryboardOut:
    spec_dict = dict(row.spec or {})
    spec_dict["id"] = str(row.id)
    return StoryboardOut(
        id=row.id,
        title=row.title,
        schema_version=row.schema_version,
        status=row.status,
        revision=row.revision,
        content_hash=row.content_hash,
        approved=_is_approved(row),
        approved_content_hash=row.approved_content_hash,
        approved_at=row.approved_at,
        approved_by=row.approved_by,
        approval_notes=row.approval_notes,
        latest_render_job_id=row.latest_render_job_id,
        storyboard=spec_dict,
        compiled_render_spec=row.compiled_render_spec,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _read_storyboard_json(request: Request) -> Any:
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_STORYBOARD_BYTES:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"storyboard payload exceeds {MAX_STORYBOARD_BYTES} bytes",
            )
        payload.extend(chunk)
    try:
        return json.loads(bytes(payload).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"pointer": "", "code": "invalid_json", "message": "request body must be valid UTF-8 JSON"}],
        ) from None


def _upload_kind_map(db: Session, tenant_id: uuid.UUID, sb: Storyboard) -> dict[uuid.UUID, str]:
    ids = {sc.visual.asset_ref.upload_id for sc in sb.scenes if sc.visual.asset_ref.upload_id is not None}
    if not ids:
        return {}
    rows = db.scalars(
        select(Upload).where(
            Upload.id.in_(ids),
            Upload.tenant_id == tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
    ).all()
    return {r.id: upload_kind(r.filename) for r in rows}


def _check_tenant_limit(db: Session, tenant_id: uuid.UUID) -> None:
    count = len(db.scalars(select(StoryboardRecord.id).where(StoryboardRecord.tenant_id == tenant_id)).all())
    if count >= MAX_STORYBOARDS_PER_TENANT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"storyboard limit of {MAX_STORYBOARDS_PER_TENANT} reached",
        )


def _persist_new_storyboard(db: Session, tenant_id: uuid.UUID, sb: Storyboard) -> StoryboardRecord:
    _check_tenant_limit(db, tenant_id)
    now = utcnow()
    row_id = uuid.uuid4()
    spec_dict = sb.model_dump(mode="json")
    spec_dict["id"] = str(row_id)
    digest = content_hash(spec_dict)
    row = StoryboardRecord(
        id=row_id,
        tenant_id=tenant_id,
        title=sb.title,
        schema_version=sb.schema_version,
        status="awaiting_approval",
        revision=1,
        content_hash=digest,
        spec=spec_dict,
        compiled_render_spec=None,
        approved_content_hash=None,
        approved_at=None,
        approved_by=None,
        approval_notes=None,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _raise_validation_error(validation: StoryboardValidationResult, *, sb: Storyboard | None) -> None:
    codes = {issue.code for issue in validation.errors}
    if sb is not None and codes <= {"upload_not_found", "asset_not_found", "media_not_found"}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "referenced upload, media item, or asset not found")
    if sb is not None and codes <= {"digest_mismatch"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "referenced upload digest mismatch")
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        [issue.model_dump() for issue in validation.errors],
    )


def _require_approved(row: StoryboardRecord) -> None:
    if not _is_approved(row):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"storyboard {row.id} requires human approval for revision {row.revision} "
            f"(content_hash={row.content_hash[:12]}) before compile or render",
        )


# ---------- Routes ----------


@router.get("/v1/schemas/storyboard/1")
def get_storyboard_schema(_tenant_id: TenantId) -> dict[str, Any]:
    """Return the published Draft 2020-12 JSON Schema for Storyboard v1."""
    return storyboard_json_schema()


@router.post("/v1/storyboards/validate", response_model=StoryboardValidationResult)
async def validate_storyboard_stateless(
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
) -> StoryboardValidationResult:
    """Validate an arbitrary storyboard payload and return all errors with RFC 6901 JSON pointers."""
    raw = await _read_storyboard_json(request)
    _, result = validate_storyboard_payload(raw, db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir)
    return result


@router.post("/v1/storyboards/draft", status_code=status.HTTP_201_CREATED, response_model=StoryboardOut)
def draft_storyboard(
    body: StoryboardDraftRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> StoryboardOut:
    """Draft a storyboard from a brief or script (draft tier; zero paid model calls; awaits human approval)."""
    try:
        sb = draft_storyboard_from_brief(
            title=body.title,
            brief=body.brief,
            script=body.script,
            canvas=body.canvas,
            fps=body.fps,
            target_duration_ms=body.target_duration_ms,
            speaker=body.speaker,
            caption_style=body.caption_style,
            music_bpm=body.music_bpm,
            duck_to_pct=body.duck_to_pct,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    _, validation = validate_storyboard_payload(
        sb.model_dump(mode="json"), db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir
    )
    if not validation.valid:
        _raise_validation_error(validation, sb=sb)

    row = _persist_new_storyboard(db, tenant_id, sb)
    audit("storyboard.draft", tenant_id=str(tenant_id), storyboard_id=str(row.id), scenes=len(sb.scenes))
    return _to_out(row)


@router.post("/v1/storyboards/import", status_code=status.HTTP_201_CREATED)
def import_storyboard(
    body: StoryboardImportRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Parse a 7-column Markdown or CSV production table into a validated Storyboard."""
    try:
        if body.format == "csv":
            sb = import_storyboard_csv(
                body.content,
                title=body.title or "Imported Storyboard",
                canvas=body.canvas,
                fps=body.fps,
            )
        else:
            sb = import_storyboard_markdown(
                body.content,
                title=body.title,
                canvas=body.canvas,
                fps=body.fps,
            )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    _, validation = validate_storyboard_payload(
        sb.model_dump(mode="json"), db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir
    )
    if not validation.valid:
        _raise_validation_error(validation, sb=sb)

    if body.dry_run:
        return {
            "dry_run": True,
            "valid": True,
            "storyboard": sb.model_dump(mode="json"),
            "summary": validation.summary.model_dump() if validation.summary else None,
        }

    row = _persist_new_storyboard(db, tenant_id, sb)
    audit("storyboard.import", tenant_id=str(tenant_id), storyboard_id=str(row.id), format=body.format)
    return _to_out(row).model_dump(mode="json")


@router.post("/v1/storyboards", status_code=status.HTTP_201_CREATED, response_model=StoryboardOut)
async def create_storyboard(
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
) -> StoryboardOut:
    """Create a validated Storyboard (starts in awaiting_approval status)."""
    raw = await _read_storyboard_json(request)
    sb, validation = validate_storyboard_payload(raw, db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir)
    if sb is None or not validation.valid:
        _raise_validation_error(validation, sb=sb)
    row = _persist_new_storyboard(db, tenant_id, sb)
    audit("storyboard.create", tenant_id=str(tenant_id), storyboard_id=str(row.id), scenes=len(sb.scenes))
    return _to_out(row)


@router.get("/v1/storyboards", response_model=list[StoryboardOut])
def list_storyboards(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[StoryboardOut]:
    """List this tenant's storyboards, newest first."""
    rows = db.scalars(
        select(StoryboardRecord)
        .where(StoryboardRecord.tenant_id == tenant_id)
        .order_by(StoryboardRecord.updated_at.desc())
        .limit(limit)
    ).all()
    return [_to_out(r) for r in rows]


@router.get("/v1/storyboards/{storyboard_id}", response_model=StoryboardOut)
def get_storyboard(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> StoryboardOut:
    """Fetch one storyboard owned by the authenticated tenant (404 across tenants)."""
    return _to_out(_owned(db, tenant_id, storyboard_id))


@router.patch("/v1/storyboards/{storyboard_id}", response_model=StoryboardOut)
async def update_storyboard(
    storyboard_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
) -> StoryboardOut:
    """Replace or patch a storyboard's spec; any content change increments revision and clears prior approval."""
    row = _owned(db, tenant_id, storyboard_id)
    raw = await _read_storyboard_json(request)
    if not isinstance(raw, dict):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"pointer": "", "code": "invalid_type", "message": "patch body must be a JSON object"}],
        )
    merged = {**(row.spec or {}), **raw}
    merged["id"] = str(row.id)
    sb, validation = validate_storyboard_payload(merged, db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir)
    if sb is None or not validation.valid:
        _raise_validation_error(validation, sb=sb)

    spec_dict = sb.model_dump(mode="json")
    spec_dict["id"] = str(row.id)
    new_hash = content_hash(spec_dict)
    row.title = sb.title
    row.spec = spec_dict
    row.updated_at = utcnow()
    if new_hash != row.content_hash:
        row.revision += 1
        row.content_hash = new_hash
        row.status = "awaiting_approval"
        row.approved_content_hash = None
        row.approved_at = None
        row.approved_by = None
        row.approval_notes = None
        row.compiled_render_spec = None
    db.flush()
    audit("storyboard.update", tenant_id=str(tenant_id), storyboard_id=str(row.id), revision=row.revision)
    return _to_out(row)


@router.delete("/v1/storyboards/{storyboard_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_storyboard(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> Response:
    """Delete an owned storyboard (404 for unknown or another tenant's ID)."""
    row = _owned(db, tenant_id, storyboard_id)
    db.delete(row)
    db.flush()
    audit("storyboard.delete", tenant_id=str(tenant_id), storyboard_id=str(storyboard_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/storyboards/{storyboard_id}/validate", response_model=StoryboardValidationResult)
def validate_stored_storyboard(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> StoryboardValidationResult:
    """Validate a stored storyboard against schema, semantics, tenant assets, rights, consent, and safe zones."""
    row = _owned(db, tenant_id, storyboard_id)
    _, result = validate_storyboard_payload(row.spec, db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir)
    return result


@router.post("/v1/storyboards/{storyboard_id}/approve", response_model=StoryboardOut)
def approve_storyboard(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: StoryboardApproveRequest | None = None,
) -> StoryboardOut:
    """Approve the current storyboard revision (bound to content_hash) so compile and render are unlocked."""
    row = _owned(db, tenant_id, storyboard_id)
    req = body or StoryboardApproveRequest()
    if req.content_hash is not None and req.content_hash != row.content_hash:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"content_hash mismatch: expected {row.content_hash}, got {req.content_hash}",
        )
    sb, validation = validate_storyboard_payload(row.spec, db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir)
    if sb is None or not validation.valid:
        _raise_validation_error(validation, sb=sb)

    now = utcnow()
    row.status = "approved"
    row.approved_content_hash = row.content_hash
    row.approved_at = now
    row.approved_by = req.approver or "tenant"
    row.approval_notes = req.notes or ""
    row.updated_at = now
    db.flush()
    audit(
        "storyboard.approve",
        tenant_id=str(tenant_id),
        storyboard_id=str(row.id),
        revision=row.revision,
        content_hash=row.content_hash,
    )
    return _to_out(row)


@router.post("/v1/storyboards/{storyboard_id}/compile", response_model=StoryboardCompileOut)
def compile_storyboard_route(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: StoryboardCompileRequest | None = None,
) -> StoryboardCompileOut:
    """Compile an approved storyboard deterministically into a validated RenderSpec v1."""
    row = _owned(db, tenant_id, storyboard_id)
    _require_approved(row)
    req = body or StoryboardCompileRequest()
    settings = get_settings()

    sb, validation = validate_storyboard_payload(row.spec, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)
    if sb is None or not validation.valid:
        _raise_validation_error(validation, sb=sb)

    kinds = _upload_kind_map(db, tenant_id, sb)
    try:
        render_spec = compile_storyboard_to_render_spec(
            sb,
            seed=req.seed,
            narration_mode=req.narration_mode,
            upload_kinds=kinds,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    spec_dict = render_spec.model_dump(mode="json")
    _, rs_validation = validate_spec_payload(spec_dict, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)
    if not rs_validation.valid:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [issue.model_dump() for issue in rs_validation.errors],
        )

    row.compiled_render_spec = spec_dict
    row.updated_at = utcnow()
    db.flush()
    audit("storyboard.compile", tenant_id=str(tenant_id), storyboard_id=str(row.id), revision=row.revision)
    return StoryboardCompileOut(
        storyboard_id=row.id,
        revision=row.revision,
        content_hash=row.content_hash,
        render_spec=spec_dict,
        render_spec_valid=True,
        warnings=rs_validation.warnings,
    )


@router.post(
    "/v1/storyboards/{storyboard_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=StoryboardRenderOut
)
def render_storyboard_route(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: StoryboardCompileRequest | None = None,
    idempotency_key: StoryboardIdempotencyKey = None,
) -> StoryboardRenderOut:
    """Compile an approved storyboard into RenderSpec v1 and enqueue a deterministic render job."""
    row = _owned(db, tenant_id, storyboard_id)
    _require_approved(row)
    req = body or StoryboardCompileRequest()
    settings = get_settings()

    sb, validation = validate_storyboard_payload(row.spec, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)
    if sb is None or not validation.valid:
        _raise_validation_error(validation, sb=sb)

    kinds = _upload_kind_map(db, tenant_id, sb)
    try:
        render_spec = compile_storyboard_to_render_spec(
            sb,
            seed=req.seed,
            narration_mode=req.narration_mode,
            upload_kinds=kinds,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    spec_dict = render_spec.model_dump(mode="json")
    validated_spec, rs_validation = validate_spec_payload(
        spec_dict, db=db, tenant_id=tenant_id, data_dir=settings.data_dir
    )
    if validated_spec is not None:
        provider_issues = _provider_render_errors(validated_spec, tenant_id)
        if provider_issues:
            rs_validation = rs_validation.model_copy(
                update={"valid": False, "errors": [*rs_validation.errors, *provider_issues]}
            )
    if validated_spec is None or not rs_validation.valid:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [issue.model_dump() for issue in rs_validation.errors],
        )

    options = {
        "spec": spec_dict,
        "storyboard_id": str(row.id),
        "storyboard_revision": row.revision,
        "storyboard_content_hash": row.content_hash,
    }
    replay = _replay(db, tenant_id, TIMELINE_RENDER_KIND, options, idempotency_key)
    if replay is not None:
        job_row = _owned_render_job(db, tenant_id, replay.id)
        return StoryboardRenderOut(
            storyboard_id=row.id,
            revision=row.revision,
            content_hash=row.content_hash,
            render_job=_render_job_out(job_row),
        )

    try:
        check_writable(settings.data_dir)
    except OSError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage unavailable",
            headers={"Retry-After": "30"},
        ) from None

    reservation_ms = max(1, validated_spec.effective_duration_ms())
    job_out = queue(
        db,
        tenant_id,
        TIMELINE_RENDER_KIND,
        sb.title or "Storyboard render",
        options,
        idempotency_key,
        reserved_render_ms=reservation_ms,
    )
    job_row: Job = _owned_render_job(db, tenant_id, job_out.id)
    row.compiled_render_spec = spec_dict
    row.latest_render_job_id = job_row.id
    row.status = "rendered"
    row.updated_at = utcnow()
    db.flush()
    audit(
        "storyboard.render",
        tenant_id=str(tenant_id),
        storyboard_id=str(row.id),
        job_id=str(job_row.id),
    )
    return StoryboardRenderOut(
        storyboard_id=row.id,
        revision=row.revision,
        content_hash=row.content_hash,
        render_job=_render_job_out(job_row),
    )


@router.get("/v1/storyboards/{storyboard_id}/export")
def export_storyboard_route(
    storyboard_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    format: Annotated[Literal["md", "markdown", "csv", "json"], Query(alias="format")] = "md",
) -> Response:
    """Export an owned storyboard as the 7-column Markdown table, CSV table, or JSON document."""
    row = _owned(db, tenant_id, storyboard_id)
    sb = Storyboard.model_validate(row.spec)
    if format in ("md", "markdown"):
        return Response(
            content=export_storyboard_markdown(sb),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="storyboard-{row.id}.md"'},
        )
    if format == "csv":
        return Response(
            content=export_storyboard_csv(sb),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="storyboard-{row.id}.csv"'},
        )
    return Response(
        content=json.dumps({**sb.model_dump(mode="json"), "id": str(row.id)}, indent=2, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
    )
