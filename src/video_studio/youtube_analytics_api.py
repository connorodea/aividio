"""REST routes for job-linked YouTube Analytics v2 ingestion and format-separated reporting (VS-12-007).

GET  /v1/analytics/youtube                  list stored per-video records + separated shorts/long-form summary
GET  /v1/analytics/youtube/summary          strictly separated shorts vs long-form rollups (never fake CTR)
GET  /v1/analytics/youtube/definitions      canonical metric definitions & schema version
GET  /v1/analytics/youtube/jobs/{job_id}    analytics snapshots tied to one production job (404 cross-tenant)
GET  /v1/analytics/youtube/records/{id}     single stored analytics snapshot with retention curve (404 cross-tenant)
POST /v1/analytics/youtube/ingest           trigger idempotent YouTube Analytics v2 ingestion (approval-gated)
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Annotated

import httpx
from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio import youtube_analytics as yta
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter()

# Optional test seams for injecting mocked YouTube Analytics / token HTTP transports without live network calls.
CLIENT_FACTORY: Callable[[str], yta.YouTubeAnalyticsClient] | None = None
TOKEN_TRANSPORT: httpx.BaseTransport | None = None


class YouTubeAnalyticsIngestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(default=28, ge=1, le=365)
    start_date: date | None = None
    end_date: date | None = None
    publication_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    channel_profile_id: uuid.UUID | None = None
    include_retention: bool = True
    approve_live_pull: bool = False
    dry_run: bool = False
    partial_ok: bool = True


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, yta.PublicationTargetNotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if isinstance(exc, yta.YouTubeCredentialNotConfiguredError):
        raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, str(exc)) from exc
    if isinstance(exc, yta.YouTubeAnalyticsError):
        if exc.retryable or exc.status_code == 429:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    raise exc


@router.get("/v1/analytics/youtube")
def list_youtube_analytics(
    tenant_id: TenantId,
    db: DbSession,
    video_format: yta.VideoFormat | None = None,
    job_id: uuid.UUID | None = None,
    publication_id: uuid.UUID | None = None,
    channel_profile_id: uuid.UUID | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict:
    """List tenant-owned YouTube Analytics records tied to production jobs plus separated format rollups."""
    try:
        records = yta.list_db_records(
            db,
            tenant_id=tenant_id,
            video_format=video_format,
            job_id=job_id,
            publication_id=publication_id,
            channel_profile_id=channel_profile_id,
            period_start=period_start,
            period_end=period_end,
            limit=limit,
        )
    except ValueError as exc:
        _raise_http(exc)
    summary = yta.summarize_analytics(records, tenant_id=tenant_id)
    return {
        "count": len(records),
        "records": [yta.record_to_dict(r) for r in records],
        "summary": yta.report_to_dict(summary),
        "schema_version": yta.SCHEMA_VERSION,
        "metric_definitions": yta.metric_definitions_snapshot(),
    }


@router.get("/v1/analytics/youtube/summary")
def get_youtube_analytics_summary(
    tenant_id: TenantId,
    db: DbSession,
    channel_profile_id: uuid.UUID | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict:
    """Strictly separated Shorts vs long-form YouTube Analytics rollups for the caller's tenant."""
    try:
        records = yta.list_db_records(
            db,
            tenant_id=tenant_id,
            channel_profile_id=channel_profile_id,
            period_start=period_start,
            period_end=period_end,
            limit=500,
        )
    except ValueError as exc:
        _raise_http(exc)
    return yta.report_to_dict(yta.summarize_analytics(records, tenant_id=tenant_id))


@router.get("/v1/analytics/youtube/definitions")
def get_youtube_analytics_definitions(tenant_id: TenantId) -> dict:
    """Canonical YouTube Analytics metric definitions, units, aggregations, and schema version."""
    _ = tenant_id
    return {
        "schema_version": yta.SCHEMA_VERSION,
        "metric_definitions": yta.metric_definitions_snapshot(),
    }


@router.get("/v1/analytics/youtube/jobs/{job_id}")
def get_youtube_job_analytics(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    """YouTube Analytics records tied to one tenant-owned production job (404 when missing or cross-tenant)."""
    try:
        records = yta.list_db_records_for_job(db, tenant_id=tenant_id, job_id=job_id)
    except yta.PublicationTargetNotFoundError as exc:
        _raise_http(exc)
    summary = yta.summarize_analytics(records, tenant_id=tenant_id)
    return {
        "job_id": str(job_id),
        "count": len(records),
        "records": [yta.record_to_dict(r) for r in records],
        "summary": yta.report_to_dict(summary),
        "schema_version": yta.SCHEMA_VERSION,
        "metric_definitions": yta.metric_definitions_snapshot(),
    }


@router.get("/v1/analytics/youtube/records/{record_id}")
def get_youtube_analytics_record(record_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    """Single stored YouTube Analytics record including retention curve, period, retrieval time, and definitions."""
    try:
        record = yta.get_db_record(db, tenant_id=tenant_id, record_id=record_id)
    except yta.PublicationTargetNotFoundError as exc:
        _raise_http(exc)
    return yta.record_to_dict(record)


@router.post("/v1/analytics/youtube/ingest")
def ingest_youtube_analytics(body: YouTubeAnalyticsIngestIn, tenant_id: TenantId, db: DbSession) -> dict:
    """Idempotently ingest YouTube Analytics v2 metrics and retention curves tied to production jobs."""
    try:
        out = yta.ingest_for_tenant_db(
            db,
            get_settings(),
            tenant_id=tenant_id,
            start_date=body.start_date,
            end_date=body.end_date,
            days=body.days,
            publication_id=body.publication_id,
            job_id=body.job_id,
            channel_profile_id=body.channel_profile_id,
            include_retention=body.include_retention,
            approve_live_pull=body.approve_live_pull,
            dry_run=body.dry_run,
            partial_ok=body.partial_ok,
            client_factory=CLIENT_FACTORY,
            token_transport=TOKEN_TRANSPORT,
        )
    except (yta.PublicationTargetNotFoundError, yta.YouTubeAnalyticsError, ValueError) as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit(
        "youtube_analytics.ingested",
        dry_run=out["dry_run"],
        targeted=out["targeted_count"],
        ingested=out["ingested_count"],
        failed=out["failed_count"],
    )
    return out
