"""REST routes for retention at timeline events: per-format hook window specs & mapped snapshots (VS-15-011).

GET    /v1/analytics/retention/definitions                 canonical metric definitions & schema version
GET    /v1/analytics/retention/format-specs                list tenant-owned per-format retention specs
PUT    /v1/analytics/retention/format-specs/{format_key}   upsert per-format hook/opening window spec
GET    /v1/analytics/retention/format-specs/{format_key}   inspect one format spec (404 cross-tenant)
DELETE /v1/analytics/retention/format-specs/{format_key}   delete one format spec (404 cross-tenant)
POST   /v1/analytics/retention/timeline/map                map authorized retention points onto timeline events
GET    /v1/analytics/retention/timeline                    list stored retention timeline snapshots
GET    /v1/analytics/retention/timeline/jobs/{job_id}      snapshots tied to one production job (404 cross-tenant)
GET    /v1/analytics/retention/timeline/{snapshot_id}      single mapped retention timeline snapshot (404 cross-tenant)
DELETE /v1/analytics/retention/timeline/{snapshot_id}      delete one retention timeline snapshot (404 cross-tenant)
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio import retention_timeline as rtl
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter()


class RetentionFormatSpecUpsertIn(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    hook_window_s: float = Field(gt=0.0, description="Per-format hook window duration in seconds (> 0)")
    opening_segment_window_s: float | None = Field(
        default=None,
        gt=0.0,
        description="Optional per-format opening-segment window in seconds (>= hook_window_s)",
    )
    description: str = Field(default="", max_length=1000)
    spec_metadata: dict[str, Any] = Field(default_factory=dict)


class RetentionTimelineMapIn(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    youtube_analytics_record_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    publication_id: uuid.UUID | None = None
    external_video_id: str | None = Field(default=None, min_length=1, max_length=128)
    format_key: str | None = Field(default=None, min_length=1, max_length=64)
    format_spec: dict[str, Any] | None = None
    intel_format_spec_id: str | None = Field(default=None, min_length=1, max_length=128)
    timeline: dict[str, Any] | None = None
    timeline_events: list[dict[str, Any]] | None = None
    video_duration_ms: int | None = Field(default=None, gt=0)
    retention_curve: list[dict[str, Any]] | None = None
    retrieved_at: datetime | None = None
    period_start: date | None = None
    period_end: date | None = None
    source: str | None = Field(default=None, min_length=1, max_length=64)


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, rtl.RetentionTimelineNotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if isinstance(exc, (rtl.RetentionTimelineValidationError, ValueError)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    raise exc


@router.get("/v1/analytics/retention/definitions")
def get_retention_timeline_definitions(tenant_id: TenantId) -> dict:
    """Canonical retention-at-timeline-events metric definitions and schema version."""
    _ = tenant_id
    return {
        "schema_version": rtl.SCHEMA_VERSION,
        "format_spec_schema_version": rtl.FORMAT_SPEC_SCHEMA_VERSION,
        "metric_definitions": rtl.metric_definitions_snapshot(),
    }


@router.get("/v1/analytics/retention/format-specs")
def list_retention_format_specs(tenant_id: TenantId, db: DbSession) -> dict:
    """List this tenant's configured per-format retention window specs."""
    specs = rtl.list_format_specs_db(db, tenant_id=tenant_id)
    return {
        "count": len(specs),
        "format_specs": specs,
        "spec_version": rtl.FORMAT_SPEC_SCHEMA_VERSION,
    }


@router.put("/v1/analytics/retention/format-specs/{format_key}")
def upsert_retention_format_spec(
    format_key: str,
    body: RetentionFormatSpecUpsertIn,
    tenant_id: TenantId,
    db: DbSession,
) -> dict:
    """Create or update a per-format hook/opening retention window spec for the caller's tenant."""
    try:
        out = rtl.upsert_format_spec_db(
            db,
            tenant_id=tenant_id,
            format_key=format_key,
            hook_window_s=body.hook_window_s,
            opening_segment_window_s=body.opening_segment_window_s,
            description=body.description,
            spec_metadata=body.spec_metadata,
        )
    except (rtl.RetentionTimelineValidationError, ValueError) as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit(
        "retention_format_spec.upserted",
        format_name=out["format_key"],
        hook_window_s=out["hook_window_s"],
    )
    return out


@router.get("/v1/analytics/retention/format-specs/{format_key}")
def get_retention_format_spec(format_key: str, tenant_id: TenantId, db: DbSession) -> dict:
    """Fetch one tenant-owned per-format retention spec (404 when missing or cross-tenant)."""
    try:
        return rtl.get_format_spec_db(db, tenant_id=tenant_id, format_key=format_key)
    except (rtl.RetentionTimelineNotFoundError, rtl.RetentionTimelineValidationError, ValueError) as exc:
        _raise_http(exc)
    raise AssertionError("unreachable")


@router.delete("/v1/analytics/retention/format-specs/{format_key}", status_code=status.HTTP_204_NO_CONTENT)
def delete_retention_format_spec(format_key: str, tenant_id: TenantId, db: DbSession) -> Response:
    """Delete one tenant-owned per-format retention spec (404 when missing or cross-tenant)."""
    try:
        rtl.delete_format_spec_db(db, tenant_id=tenant_id, format_key=format_key)
    except (rtl.RetentionTimelineNotFoundError, rtl.RetentionTimelineValidationError, ValueError) as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit("retention_format_spec.deleted", format_name=format_key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/analytics/retention/timeline/map")
def map_retention_timeline(body: RetentionTimelineMapIn, tenant_id: TenantId, db: DbSession) -> dict:
    """Deterministically map authorized retention points onto timeline events and store snapshot + points."""
    curve_provided = "retention_curve" in body.model_fields_set
    try:
        out = rtl.map_and_store_retention_timeline_db(
            db,
            get_settings(),
            tenant_id=tenant_id,
            youtube_analytics_record_id=body.youtube_analytics_record_id,
            job_id=body.job_id,
            publication_id=body.publication_id,
            external_video_id=body.external_video_id,
            format_spec_in=body.format_spec,
            format_key=body.format_key,
            intel_format_spec_id=body.intel_format_spec_id,
            timeline_dict=body.timeline,
            timeline_events_in=body.timeline_events,
            video_duration_ms=body.video_duration_ms,
            retention_curve_in=body.retention_curve,
            retention_curve_provided=curve_provided,
            retrieved_at=body.retrieved_at,
            period_start=body.period_start,
            period_end=body.period_end,
            source=body.source,
        )
    except (rtl.RetentionTimelineNotFoundError, rtl.RetentionTimelineValidationError, ValueError) as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit(
        "retention_timeline.mapped",
        snapshot_id=out["snapshot_id"],
        format_name=out["format_key"],
        retention_status=out["retention_status"],
        point_count=out["point_count"],
    )
    return out


@router.get("/v1/analytics/retention/timeline")
def list_retention_timeline_snapshots(
    tenant_id: TenantId,
    db: DbSession,
    job_id: uuid.UUID | None = None,
    publication_id: uuid.UUID | None = None,
    format_key: str | None = None,
    retention_status: rtl.RetentionStatus | None = None,
    external_video_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict:
    """List tenant-owned retention-at-timeline-events snapshots."""
    try:
        snapshots = rtl.list_snapshots_db(
            db,
            tenant_id=tenant_id,
            job_id=job_id,
            publication_id=publication_id,
            format_key=format_key,
            retention_status=retention_status,
            external_video_id=external_video_id,
            limit=limit,
        )
    except (rtl.RetentionTimelineValidationError, ValueError) as exc:
        _raise_http(exc)
    return {
        "count": len(snapshots),
        "snapshots": snapshots,
        "schema_version": rtl.SCHEMA_VERSION,
        "metric_definitions": rtl.metric_definitions_snapshot(),
    }


@router.get("/v1/analytics/retention/timeline/jobs/{job_id}")
def get_job_retention_timeline(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    """List retention-at-timeline-events snapshots linked to one tenant-owned job (404 cross-tenant)."""
    try:
        snapshots = rtl.list_job_snapshots_db(db, tenant_id=tenant_id, job_id=job_id)
    except rtl.RetentionTimelineNotFoundError as exc:
        _raise_http(exc)
    return {
        "job_id": str(job_id),
        "count": len(snapshots),
        "snapshots": snapshots,
        "schema_version": rtl.SCHEMA_VERSION,
        "metric_definitions": rtl.metric_definitions_snapshot(),
    }


@router.get("/v1/analytics/retention/timeline/{snapshot_id}")
def get_retention_timeline_snapshot(snapshot_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    """Fetch one tenant-owned retention timeline snapshot with mapped points and event summaries (404 cross-tenant)."""
    try:
        return rtl.get_snapshot_db(db, tenant_id=tenant_id, snapshot_id=snapshot_id)
    except rtl.RetentionTimelineNotFoundError as exc:
        _raise_http(exc)
    raise AssertionError("unreachable")


@router.delete("/v1/analytics/retention/timeline/{snapshot_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_retention_timeline_snapshot(snapshot_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Response:
    """Delete one tenant-owned retention timeline snapshot and its stored points (404 cross-tenant)."""
    try:
        rtl.delete_snapshot_db(db, tenant_id=tenant_id, snapshot_id=snapshot_id)
    except rtl.RetentionTimelineNotFoundError as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit("retention_timeline.deleted", snapshot_id=str(snapshot_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
