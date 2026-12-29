"""Tenant-scoped parameterized RenderSpec templates CRUD, ``{{merge}}`` render, and batch API.

Routes:
  POST   /v1/render-templates                    Create a reusable RenderSpec template (201)
  GET    /v1/render-templates                    List this tenant's templates (200)
  GET    /v1/render-templates/{template_id}      Fetch one template (200 / 404 cross-tenant)
  PATCH  /v1/render-templates/{template_id}      Update a template and bump version (200 / 404)
  DELETE /v1/render-templates/{template_id}      Delete a template (204 / 404)
  POST   /v1/render-templates/{template_id}/preview  Dry-run merge + RenderSpec validation (200)
  POST   /v1/render-templates/{template_id}/render   Merge variables and enqueue 1 render job (202, Idempotency-Key)
  POST   /v1/render-templates/{template_id}/batch    Merge JSON/CSV rows and enqueue batch renders (202, Idempotency)
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import RenderTemplate, RenderTemplateBatch, utcnow
from video_studio.render_spec import (
    RenderSpec,
    ValidationResult,
    validate_spec_payload,
)
from video_studio.render_spec_api import (
    RenderIdempotencyKey,
    RenderJobOut,
    _owned_render_job,
    _provider_render_errors,
    _render_job_out,
)
from video_studio.render_templates import (
    MAX_BATCH_ROWS,
    MAX_TEMPLATE_VARIABLES,
    MergeError,
    MergeVariableSpec,
    merge_template,
    parse_batch_inputs,
    validate_template_definition,
)
from video_studio.storage import check_writable
from video_studio.studio_api import _replay, queue
from video_studio.usage import TIMELINE_RENDER_KIND, bulk_rejection, current_usage, plan_for

router = APIRouter(prefix="/v1/render-templates")


class RenderTemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    spec_template: dict[str, Any]
    variables: list[MergeVariableSpec] | None = Field(default=None, max_length=MAX_TEMPLATE_VARIABLES)


class RenderTemplateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    spec_template: dict[str, Any] | None = None
    variables: list[MergeVariableSpec] | None = Field(default=None, max_length=MAX_TEMPLATE_VARIABLES)


class RenderTemplateOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    spec_template: dict[str, Any]
    variables: list[MergeVariableSpec]
    version: int
    created_at: datetime
    updated_at: datetime


class TemplateMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    variables: dict[str, Any] = Field(default_factory=dict)


class TemplatePreviewOut(BaseModel):
    template_id: uuid.UUID
    template_version: int
    spec: dict[str, Any]
    validation: ValidationResult


class TemplateBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    rows: list[dict[str, Any]] | None = Field(default=None, max_length=MAX_BATCH_ROWS)
    csv: str | None = None
    strict: bool = False


class TemplateBatchRowOut(BaseModel):
    row: int
    status: Literal["queued", "rejected"]
    job_id: uuid.UUID | None = None
    error: str | None = None
    job: RenderJobOut | None = None


class RenderTemplateBatchOut(BaseModel):
    id: uuid.UUID
    template_id: uuid.UUID | None
    template_version: int
    name: str
    row_count: int
    queued_count: int
    rejected_count: int
    rows: list[TemplateBatchRowOut]
    created_at: datetime


def _template_out(row: RenderTemplate) -> RenderTemplateOut:
    return RenderTemplateOut(
        id=row.id,
        name=row.name,
        description=row.description,
        spec_template=dict(row.spec_template),
        variables=[MergeVariableSpec.model_validate(v) for v in (row.variables or [])],
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _owned_template(db: Session, tenant_id: uuid.UUID, template_id: uuid.UUID) -> RenderTemplate:
    row = db.scalar(
        select(RenderTemplate).where(
            RenderTemplate.id == template_id,
            RenderTemplate.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "render template not found")
    return row


def _template_variables(row: RenderTemplate) -> list[MergeVariableSpec]:
    return [MergeVariableSpec.model_validate(v) for v in (row.variables or [])]


def _validate_merged_spec(
    merged: dict[str, Any],
    *,
    db: Session,
    tenant_id: uuid.UUID,
    data_dir,
) -> tuple[RenderSpec, ValidationResult]:
    spec, validation = validate_spec_payload(merged, db=db, tenant_id=tenant_id, data_dir=data_dir)
    if spec is not None:
        provider_issues = _provider_render_errors(spec, tenant_id)
        if provider_issues:
            validation = validation.model_copy(
                update={"valid": False, "errors": [*validation.errors, *provider_issues]}
            )
    if spec is None or not validation.valid:
        codes = {issue.code for issue in validation.errors}
        if spec is not None and codes <= {"upload_not_found", "asset_not_found"}:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "referenced upload or asset not found")
        if spec is not None and codes <= {"digest_mismatch"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "referenced upload digest mismatch")
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [issue.model_dump() for issue in validation.errors],
        )
    return spec, validation


def _raise_merge_error(exc: MergeError) -> None:
    detail = [i.model_dump() for i in exc.issues] if exc.issues else str(exc)
    raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail) from None


def _batch_out(
    batch: RenderTemplateBatch,
    *,
    template_version: int,
    db: Session,
    tenant_id: uuid.UUID,
) -> RenderTemplateBatchOut:
    rows_out: list[TemplateBatchRowOut] = []
    queued_count = 0
    rejected_count = 0
    for item in batch.row_results or []:
        row_num = int(item["row"])
        job_id_raw = item.get("job_id")
        if job_id_raw is not None:
            jid = uuid.UUID(str(job_id_raw))
            try:
                job_out = _render_job_out(_owned_render_job(db, tenant_id, jid))
            except HTTPException:
                job_out = None
            rows_out.append(TemplateBatchRowOut(row=row_num, status="queued", job_id=jid, job=job_out))
            queued_count += 1
        else:
            rows_out.append(
                TemplateBatchRowOut(row=row_num, status="rejected", error=str(item.get("error") or "invalid row"))
            )
            rejected_count += 1
    return RenderTemplateBatchOut(
        id=batch.id,
        template_id=batch.template_id,
        template_version=template_version,
        name=batch.name,
        row_count=len(rows_out),
        queued_count=queued_count,
        rejected_count=rejected_count,
        rows=rows_out,
        created_at=batch.created_at,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=RenderTemplateOut)
def create_render_template(
    body: RenderTemplateCreate,
    tenant_id: TenantId,
    db: DbSession,
) -> RenderTemplateOut:
    """Create a tenant-scoped parameterized RenderSpec template with typed ``{{merge}}`` variables."""
    name = body.name.strip()
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "template name must not be blank")
    try:
        declared = validate_template_definition(body.spec_template, body.variables)
    except MergeError as exc:
        _raise_merge_error(exc)

    existing = db.scalar(
        select(RenderTemplate).where(RenderTemplate.tenant_id == tenant_id, RenderTemplate.name == name)
    )
    if existing is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"render template named {name!r} already exists")

    now = utcnow()
    row = RenderTemplate(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=name,
        description=body.description,
        spec_template=body.spec_template,
        variables=[v.model_dump(mode="json") for v in declared],
        version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"render template named {name!r} already exists") from None
    return _template_out(row)


@router.get("", response_model=list[RenderTemplateOut])
def list_render_templates(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RenderTemplateOut]:
    """List this tenant's render templates, newest first."""
    rows = db.scalars(
        select(RenderTemplate)
        .where(RenderTemplate.tenant_id == tenant_id)
        .order_by(RenderTemplate.created_at.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [_template_out(row) for row in rows]


@router.get("/{template_id}", response_model=RenderTemplateOut)
def get_render_template(
    template_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> RenderTemplateOut:
    """Fetch one render template owned by this tenant."""
    return _template_out(_owned_template(db, tenant_id, template_id))


@router.patch("/{template_id}", response_model=RenderTemplateOut)
def update_render_template(
    template_id: uuid.UUID,
    body: RenderTemplateUpdate,
    tenant_id: TenantId,
    db: DbSession,
) -> RenderTemplateOut:
    """Update a render template's metadata, blueprint, or typed variables and increment its version."""
    row = _owned_template(db, tenant_id, template_id)
    if body.name is None and body.description is None and body.spec_template is None and body.variables is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "supply at least one field to update")

    new_name = body.name.strip() if body.name is not None else row.name
    if not new_name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "template name must not be blank")
    if new_name != row.name:
        dupe = db.scalar(
            select(RenderTemplate).where(
                RenderTemplate.tenant_id == tenant_id,
                RenderTemplate.name == new_name,
                RenderTemplate.id != row.id,
            )
        )
        if dupe is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, f"render template named {new_name!r} already exists")

    new_spec = body.spec_template if body.spec_template is not None else dict(row.spec_template)
    new_vars = body.variables if body.variables is not None else _template_variables(row)
    try:
        declared = validate_template_definition(new_spec, new_vars)
    except MergeError as exc:
        _raise_merge_error(exc)

    row.name = new_name
    if body.description is not None:
        row.description = body.description
    row.spec_template = new_spec
    row.variables = [v.model_dump(mode="json") for v in declared]
    row.version = int(row.version or 1) + 1
    row.updated_at = utcnow()
    db.flush()
    return _template_out(row)


@router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_render_template(
    template_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> Response:
    """Delete an owned render template. Existing render jobs remain unaffected."""
    row = _owned_template(db, tenant_id, template_id)
    db.delete(row)
    db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{template_id}/preview", response_model=TemplatePreviewOut)
def preview_render_template(
    template_id: uuid.UUID,
    body: TemplateMergeRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> TemplatePreviewOut:
    """Dry-run ``{{merge}}`` substitution and RenderSpec validation without queuing a job."""
    row = _owned_template(db, tenant_id, template_id)
    try:
        merged = merge_template(row.spec_template, _template_variables(row), body.variables)
    except MergeError as exc:
        _raise_merge_error(exc)
    settings = get_settings()
    spec, validation = validate_spec_payload(merged, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)
    if spec is not None:
        provider_issues = _provider_render_errors(spec, tenant_id)
        if provider_issues:
            validation = validation.model_copy(
                update={"valid": False, "errors": [*validation.errors, *provider_issues]}
            )
    return TemplatePreviewOut(
        template_id=row.id,
        template_version=row.version,
        spec=spec.model_dump(mode="json") if spec is not None else merged,
        validation=validation,
    )


@router.post("/{template_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=RenderJobOut)
def render_from_template(
    template_id: uuid.UUID,
    body: TemplateMergeRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: RenderIdempotencyKey = None,
) -> RenderJobOut:
    """Merge typed ``{{merge}}`` variables into a template and enqueue one deterministic render job."""
    row = _owned_template(db, tenant_id, template_id)
    try:
        merged = merge_template(row.spec_template, _template_variables(row), body.variables)
    except MergeError as exc:
        _raise_merge_error(exc)

    settings = get_settings()
    spec, _ = _validate_merged_spec(merged, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)

    options = {
        "spec": spec.model_dump(mode="json"),
        "template_id": str(row.id),
        "template_version": row.version,
    }
    replay = _replay(db, tenant_id, TIMELINE_RENDER_KIND, options, idempotency_key)
    if replay is not None:
        return _render_job_out(_owned_render_job(db, tenant_id, replay.id))

    try:
        check_writable(settings.data_dir)
    except OSError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage unavailable",
            headers={"Retry-After": "30"},
        ) from None

    reservation_ms = max(1, spec.effective_duration_ms())
    job_out = queue(
        db,
        tenant_id,
        TIMELINE_RENDER_KIND,
        spec.name or row.name,
        options,
        idempotency_key,
        reserved_render_ms=reservation_ms,
    )
    return _render_job_out(_owned_render_job(db, tenant_id, job_out.id))


@router.post("/{template_id}/batch", status_code=status.HTTP_202_ACCEPTED, response_model=RenderTemplateBatchOut)
def batch_render_from_template(
    template_id: uuid.UUID,
    body: TemplateBatchRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: RenderIdempotencyKey = None,
) -> RenderTemplateBatchOut:
    """Stamp JSON or CSV rows through a template and enqueue one render job per valid row."""
    row = _owned_template(db, tenant_id, template_id)

    digest_payload = {
        "template_id": str(row.id),
        "template_version": row.version,
        "name": body.name,
        "rows": body.rows,
        "csv": body.csv,
        "strict": body.strict,
    }
    request_sha256 = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    if idempotency_key is not None:
        existing_batch = db.scalar(
            select(RenderTemplateBatch).where(
                RenderTemplateBatch.tenant_id == tenant_id,
                RenderTemplateBatch.idempotency_key == idempotency_key,
            )
        )
        if existing_batch is not None:
            if existing_batch.request_sha256 != request_sha256:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "idempotency key reused with a different render template batch",
                )
            return _batch_out(existing_batch, template_version=row.version, db=db, tenant_id=tenant_id)

    try:
        parsed_rows, from_csv = parse_batch_inputs(rows=body.rows, csv_data=body.csv)
    except MergeError as exc:
        _raise_merge_error(exc)

    settings = get_settings()
    variables = _template_variables(row)
    prepared: list[tuple[int, RenderSpec | None, str | None]] = []
    valid_specs: list[RenderSpec] = []

    for idx, row_values in enumerate(parsed_rows, 1):
        try:
            merged = merge_template(row.spec_template, variables, row_values, from_csv=from_csv)
            spec, _ = _validate_merged_spec(merged, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)
            prepared.append((idx, spec, None))
            valid_specs.append(spec)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND:
                # Cross-tenant or missing upload always answers 404 immediately.
                raise
            if body.strict:
                raise
            prepared.append((idx, None, str(exc.detail)))
        except MergeError as exc:
            if body.strict:
                _raise_merge_error(exc)
            prepared.append((idx, None, str(exc)))

    if not valid_specs:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"row": r, "error": err} for r, _, err in prepared],
        )

    # Check tenant bulk quota before queuing any job so an over-quota batch never queues partial jobs.
    from video_studio.db import Tenant

    tenant = db.get(Tenant, tenant_id)
    if tenant is not None:
        plan = plan_for(tenant)
        usage = current_usage(db, tenant, utcnow(), include_reserved=True)
        durations = tuple(max(1, s.effective_duration_ms()) for s in valid_specs)
        rejection = bulk_rejection(plan, usage, len(valid_specs), reserved_ms=durations)
        if rejection is not None:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, rejection)

    try:
        check_writable(settings.data_dir)
    except OSError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage unavailable",
            headers={"Retry-After": "30"},
        ) from None

    batch_id = uuid.uuid4()
    row_results: list[dict[str, Any]] = []
    for row_num, spec, err in prepared:
        if spec is None:
            row_results.append({"row": row_num, "job_id": None, "error": err})
            continue
        options = {
            "spec": spec.model_dump(mode="json"),
            "template_id": str(row.id),
            "template_version": row.version,
            "template_batch_id": str(batch_id),
            "template_batch_row": row_num,
        }
        row_key = f"rtb:{idempotency_key or batch_id.hex}:{row_num}"[:128]
        reservation_ms = max(1, spec.effective_duration_ms())
        job_out = queue(
            db,
            tenant_id,
            TIMELINE_RENDER_KIND,
            spec.name or f"{row.name} #{row_num}",
            options,
            row_key,
            reserved_render_ms=reservation_ms,
        )
        row_results.append({"row": row_num, "job_id": str(job_out.id), "error": None})

    batch = RenderTemplateBatch(
        id=batch_id,
        tenant_id=tenant_id,
        template_id=row.id,
        name=body.name or f"{row.name} batch",
        idempotency_key=idempotency_key,
        request_sha256=request_sha256,
        row_results=row_results,
        created_at=utcnow(),
    )
    db.add(batch)
    db.flush()
    return _batch_out(batch, template_version=row.version, db=db, tenant_id=tenant_id)
