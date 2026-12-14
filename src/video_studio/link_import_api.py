"""HTTP routes for owner-attested YouTube & social video link imports (VS-09-007).

GET    /v1/link-imports/platforms               list supported platforms, policy rules, and tenant plan limits
POST   /v1/link-imports/inspect                 validate a link (SSRF, platform, policy) without downloading
POST   /v1/link-imports                         queue a rights-attested link import job (202, Idempotency-Key)
GET    /v1/link-imports                         list this tenant's link imports (filter by status/platform)
GET    /v1/link-imports/{import_id}             inspect one tenant-owned link import (404 cross-tenant)
GET    /v1/link-imports/{import_id}/provenance  inspect rights attestation & provenance record (404 cross-tenant)
POST   /v1/link-imports/{import_id}/caption     queue a 9:16 captioned job from an imported link (202, Idempotency-Key)
DELETE /v1/link-imports/{import_id}             soft-delete a tenant-owned link import (404 cross-tenant)
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import link_import as li
from video_studio.api import DbSession, JobCreate, JobOut, TenantId, create_job
from video_studio.caption_pipeline import CaptionOptions
from video_studio.db import Job, LinkImport, utcnow
from video_studio.observability import audit
from video_studio.studio_api import clean_folder

router = APIRouter()

IdempotencyKey = Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")]


# ---------- schemas ----------


class LinkImportLimitsOut(BaseModel):
    plan: str
    max_video_bytes: int
    max_video_seconds: int


class LinkImportPlatformsOut(BaseModel):
    platforms: list[li.PlatformSpec]
    license_bases: list[str]
    rights_attestation_required: bool = True
    drm_circumvention_allowed: bool = False
    ssrf_guard_enabled: bool = True
    limits: LinkImportLimitsOut


class LinkImportInspectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    url: str = Field(min_length=1, max_length=li.MAX_URL_LENGTH)


class LinkImportInspectOut(BaseModel):
    url: str
    platform: li.LinkPlatform
    downloader: str
    external_video_id: str | None = None
    ssrf_checked: bool = True
    rights_attestation_required: bool = True
    drm_circumvention_allowed: bool = False
    limits: LinkImportLimitsOut


class LinkImportCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    url: str = Field(
        min_length=1,
        max_length=li.MAX_URL_LENGTH,
        description="Public HTTPS YouTube, social, or direct video link",
    )
    rights_attested: bool = Field(
        description="Must be explicitly true: attests that you own or hold rights to import and process this video"
    )
    rights_statement: str = Field(
        min_length=1,
        max_length=li.MAX_RIGHTS_STATEMENT_LEN,
        description="Explicit statement affirming ownership or licensed rights; stored as immutable provenance",
    )
    attested_by: str = Field(
        min_length=1,
        max_length=160,
        description="Name, email, or handle of the person making the rights attestation",
    )
    license_basis: li.LicenseBasis = Field(
        default="owner",
        description="Rights basis: owner, authorized-license, public-domain, or creative-commons",
    )
    attested_at: datetime | None = Field(
        default=None,
        description="Optional timezone-aware ISO-8601 attestation timestamp (defaults to server UTC time)",
    )
    attribution: str | None = Field(default=None, max_length=200)
    filename: str | None = Field(default=None, max_length=200)
    create_project: bool = Field(default=False, description="Also create a Studio project once import succeeds")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    folder: str = Field(default="/", max_length=200)

    @field_validator("folder")
    @classmethod
    def _clean_folder(cls, value: str) -> str:
        return clean_folder(value)


class LinkImportOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID | None = None
    upload_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    platform: str
    source_url: str
    external_video_id: str | None = None
    source_title: str | None = None
    source_author: str | None = None
    filename: str | None = None
    downloader: str
    rights_attested: bool
    rights_statement: str
    license_basis: str
    attested_by: str
    attested_at: datetime
    attribution: str | None = None
    provenance: dict[str, Any]
    status: str
    error: str | None = None
    size_bytes: int | None = None
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    sha256: str | None = None
    created_at: datetime
    completed_at: datetime | None = None


class LinkImportProvenanceOut(BaseModel):
    link_import_id: uuid.UUID
    upload_id: uuid.UUID | None = None
    platform: str
    source_url: str
    external_video_id: str | None = None
    source_title: str | None = None
    source_author: str | None = None
    downloader: str
    drm_checked: bool = True
    rights_attested: bool
    rights_statement: str
    license_basis: str
    attested_by: str
    attested_at: datetime
    attribution: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    duration_ms: int | None = None
    provenance: dict[str, Any]


class LinkImportCaptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    captions: CaptionOptions | None = None
    webhook_url: str | None = None
    webhook_events: list[str] | None = None


# ---------- helpers ----------


def _tenant_limits(db: Session, tenant_id: uuid.UUID) -> LinkImportLimitsOut:
    from video_studio import upload_api

    plan = upload_api._plan(db, tenant_id)
    return LinkImportLimitsOut(
        plan=plan.name,
        max_video_bytes=upload_api.max_bytes(plan, "video.mp4"),
        max_video_seconds=upload_api.max_seconds(plan, "video.mp4"),
    )


def _out(row: LinkImport) -> LinkImportOut:
    return LinkImportOut(
        id=row.id,
        job_id=row.job_id,
        upload_id=row.upload_id,
        project_id=row.project_id,
        platform=row.platform,
        source_url=row.source_url,
        external_video_id=row.external_video_id,
        source_title=row.source_title,
        source_author=row.source_author,
        filename=row.filename,
        downloader=row.downloader,
        rights_attested=row.rights_attested,
        rights_statement=row.rights_statement,
        license_basis=row.license_basis,
        attested_by=row.attested_by,
        attested_at=row.attested_at,
        attribution=row.attribution,
        provenance=dict(row.provenance or {}),
        status=row.status,
        error=row.error,
        size_bytes=row.size_bytes,
        duration_ms=row.duration_ms,
        width=row.width,
        height=row.height,
        sha256=row.sha256,
        created_at=row.created_at,
        completed_at=row.completed_at,
    )


def _provenance_out(row: LinkImport) -> LinkImportProvenanceOut:
    prov = dict(row.provenance or {})
    return LinkImportProvenanceOut(
        link_import_id=row.id,
        upload_id=row.upload_id,
        platform=row.platform,
        source_url=row.source_url,
        external_video_id=row.external_video_id,
        source_title=row.source_title,
        source_author=row.source_author,
        downloader=row.downloader,
        drm_checked=bool(prov.get("drm_checked", True)),
        rights_attested=row.rights_attested,
        rights_statement=row.rights_statement,
        license_basis=row.license_basis,
        attested_by=row.attested_by,
        attested_at=row.attested_at,
        attribution=row.attribution,
        sha256=row.sha256,
        size_bytes=row.size_bytes,
        duration_ms=row.duration_ms,
        provenance=prov,
    )


def _owned(db: Session, tenant_id: uuid.UUID, import_id: uuid.UUID) -> LinkImport:
    row = db.execute(
        select(LinkImport).where(
            LinkImport.id == import_id,
            LinkImport.tenant_id == tenant_id,
            LinkImport.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "link import not found")
    return row


def _fingerprint(
    body: LinkImportCreateRequest, canonical_url: str, attestation: li.LinkRightsAttestation
) -> dict[str, Any]:
    return {
        "canonical_url": canonical_url,
        "rights_statement": attestation.rights_statement,
        "license_basis": attestation.license_basis,
        "attested_by": attestation.attested_by,
        "attribution": attestation.attribution,
        "filename": body.filename,
        "create_project": body.create_project,
        "name": body.name,
        "folder": body.folder,
    }


# ---------- routes ----------


@router.get("/v1/link-imports/platforms", response_model=LinkImportPlatformsOut)
def list_link_import_platforms(tenant_id: TenantId, db: DbSession) -> LinkImportPlatformsOut:
    """List supported YouTube/social platforms, rights policy, and this tenant's dynamic plan limits."""
    return LinkImportPlatformsOut(
        platforms=list(li.PLATFORM_SPECS),
        license_bases=list(li.LICENSE_BASES),
        limits=_tenant_limits(db, tenant_id),
    )


@router.post("/v1/link-imports/inspect", response_model=LinkImportInspectOut)
def inspect_link_import(body: LinkImportInspectRequest, tenant_id: TenantId, db: DbSession) -> LinkImportInspectOut:
    """Validate a video link against HTTPS, SSRF public-IP, and platform rules without downloading."""
    try:
        parsed = li.validate_import_url(body.url, check_dns=True)
    except li.LinkImportError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    return LinkImportInspectOut(
        url=parsed.canonical_url,
        platform=parsed.platform,
        downloader=parsed.downloader,
        external_video_id=parsed.external_video_id,
        limits=_tenant_limits(db, tenant_id),
    )


@router.post("/v1/link-imports", status_code=status.HTTP_202_ACCEPTED, response_model=LinkImportOut)
def create_link_import(
    body: LinkImportCreateRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: IdempotencyKey = None,
) -> LinkImportOut:
    """Queue a rights-attested YouTube/social/direct video link import.

    Server-side enforces explicit rights_attested=true, non-empty rights_statement, public HTTPS SSRF guard,
    and no DRM circumvention. Stores the rights statement as immutable provenance.
    """
    from video_studio.studio_api import queue as studio_queue

    # 1. Server-side rights attestation enforcement (before any network/DNS or DB mutation).
    try:
        attestation = li.validate_link_rights(
            rights_attested=body.rights_attested,
            rights_statement=body.rights_statement,
            attested_by=body.attested_by,
            license_basis=body.license_basis,
            attested_at=body.attested_at,
            attribution=body.attribution,
        )
    except li.LinkImportError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None

    # 2. Check idempotency replay before DNS lookup so retries work even if remote DNS later flakes.
    try:
        parsed_syntax = li.validate_import_url(body.url, check_dns=False)
    except li.LinkImportError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None

    fp = _fingerprint(body, parsed_syntax.canonical_url, attestation)
    if idempotency_key:
        existing_job = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
        if existing_job is not None:
            if existing_job.kind != "link_import" or (existing_job.options or {}).get("_fingerprint") != fp:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different request")
            existing_id_str = (existing_job.options or {}).get("link_import_id")
            if existing_id_str:
                existing_row = db.execute(
                    select(LinkImport).where(
                        LinkImport.id == uuid.UUID(existing_id_str),
                        LinkImport.tenant_id == tenant_id,
                    )
                ).scalar_one_or_none()
                if existing_row is not None:
                    return _out(existing_row)
            raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with an unavailable link import")

    # 3. Full SSRF public-IP DNS check.
    try:
        parsed = li.validate_import_url(body.url, check_dns=True)
    except li.LinkImportError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None

    import_id = uuid.uuid4()
    initial_provenance = li.build_provenance_record(
        platform=parsed.platform,
        canonical_url=parsed.canonical_url,
        attestation=attestation,
        downloader=parsed.downloader,
        external_video_id=parsed.external_video_id,
        drm_checked=False,
    )

    options: dict[str, Any] = {
        "link_import_id": str(import_id),
        "raw_url": parsed.raw_url,
        "canonical_url": parsed.canonical_url,
        "platform": parsed.platform,
        "filename": body.filename,
        "create_project": body.create_project,
        "name": body.name,
        "folder": body.folder,
        "_fingerprint": fp,
    }

    def _create_record(job_id: uuid.UUID) -> None:
        row = LinkImport(
            id=import_id,
            tenant_id=tenant_id,
            job_id=job_id,
            platform=parsed.platform,
            source_url=parsed.canonical_url,
            external_video_id=parsed.external_video_id,
            filename=body.filename,
            downloader=parsed.downloader,
            rights_attested=True,
            rights_statement=attestation.rights_statement,
            license_basis=attestation.license_basis,
            attested_by=attestation.attested_by,
            attested_at=attestation.attested_at,
            attribution=attestation.attribution,
            provenance=initial_provenance,
            status="queued",
            created_at=utcnow(),
        )
        db.add(row)

    studio_queue(
        db,
        tenant_id,
        "link_import",
        f"Link import ({parsed.platform})",
        options,
        idempotency_key=idempotency_key,
        on_admitted=_create_record,
    )

    # Re-read so eager-mode tests see the completed status immediately.
    db.expire_all()
    row = db.get(LinkImport, import_id)
    if row is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "link import record was not persisted")
    audit(
        "link_import.created",
        link_import_id=str(row.id),
        platform=row.platform,
        license_basis=row.license_basis,
        rights_attested=True,
    )
    return _out(row)


@router.get("/v1/link-imports", response_model=list[LinkImportOut])
def list_link_imports(
    tenant_id: TenantId,
    db: DbSession,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    platform: Annotated[li.LinkPlatform | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[LinkImportOut]:
    """List this tenant's link imports, newest first."""
    if status_filter is not None and status_filter not in li.LINK_IMPORT_STATUSES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"status must be one of {', '.join(li.LINK_IMPORT_STATUSES)}",
        )
    stmt = select(LinkImport).where(LinkImport.tenant_id == tenant_id, LinkImport.deleted_at.is_(None))
    if status_filter is not None:
        stmt = stmt.where(LinkImport.status == status_filter)
    if platform is not None:
        stmt = stmt.where(LinkImport.platform == platform)
    rows = db.execute(stmt.order_by(LinkImport.created_at.desc()).limit(limit)).scalars().all()
    return [_out(r) for r in rows]


@router.get("/v1/link-imports/{import_id}", response_model=LinkImportOut)
def get_link_import(import_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> LinkImportOut:
    """Inspect one tenant-owned link import (404 for unknown or cross-tenant IDs)."""
    return _out(_owned(db, tenant_id, import_id))


@router.get("/v1/link-imports/{import_id}/provenance", response_model=LinkImportProvenanceOut)
def get_link_import_provenance(import_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> LinkImportProvenanceOut:
    """Inspect the recorded rights attestation statement and canonical provenance for a link import."""
    return _provenance_out(_owned(db, tenant_id, import_id))


@router.post("/v1/link-imports/{import_id}/caption", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def caption_link_import(
    import_id: uuid.UUID,
    body: LinkImportCaptionRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: IdempotencyKey = None,
) -> JobOut:
    """Queue a 9:16 captioned render job from a succeeded link import, propagating its rights provenance."""
    row = _owned(db, tenant_id, import_id)
    if row.status != "succeeded" or row.upload_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"link import is {row.status}; wait until it succeeds before captioning",
        )
    job_req = JobCreate(
        source_upload_id=row.upload_id,
        captions=body.captions,
        webhook_url=body.webhook_url,
        webhook_events=body.webhook_events,
    )
    return create_job(job_req, tenant_id, db, idempotency_key=idempotency_key)


@router.delete("/v1/link-imports/{import_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_link_import(import_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    """Soft-delete a tenant-owned link import (404 cross-tenant, 409 while queued/running)."""
    row = _owned(db, tenant_id, import_id)
    if row.status in ("queued", "running"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "cannot delete a link import while its job is still in progress",
        )
    row.deleted_at = utcnow()
    db.commit()
    audit("link_import.deleted", link_import_id=str(import_id))
