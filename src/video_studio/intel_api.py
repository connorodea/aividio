"""Trend and idea research HTTP routes (VS-09-008, docs/API.md, docs/INTEL.md).

POST   /v1/intel/trends                suggest topics from official YouTube Data API v3 with source shown
GET    /v1/intel/trends                list this tenant's trend research reports (30-day retention)
GET    /v1/intel/trends/{report_id}    inspect one saved trend report (404 cross-tenant)
DELETE /v1/intel/trends/{report_id}    delete one saved trend report (404 cross-tenant)
POST   /v1/intel/outliers              discover YouTube videos outperforming their channel's median
GET    /v1/intel/outliers              list this tenant's outlier reports (30-day retention)
GET    /v1/intel/outliers/{report_id}  inspect one saved outlier report (404 cross-tenant)
DELETE /v1/intel/outliers/{report_id}  delete one saved outlier report (404 cross-tenant)
GET    /v1/intel/reference             inspect one YouTube reference video's metadata and chapters
GET    /v1/intel/quota                 inspect this tenant's daily YouTube Data API quota usage
PUT    /v1/intel/youtube-key           store or clear this tenant's sealed YouTube Data API key
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from video_studio import intel_service
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.intel.outliers import OutlierCandidate
from video_studio.intel.trends import SourceLicense, SourceProvider, TopicSuggestion
from video_studio.observability import audit

router = APIRouter()


class OutlierReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    generated_at: str
    queries: tuple[str, ...]
    candidates: tuple[OutlierCandidate, ...]
    quota_units_used: int


class TrendReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    generated_at: str
    source_provider: SourceProvider
    source_license: SourceLicense
    queries: tuple[str, ...]
    channel_id: uuid.UUID | None
    suggestions: tuple[TopicSuggestion, ...]
    quota_units_used: int


class YouTubeKeySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    api_key: SecretStr | None

    @field_validator("api_key")
    @classmethod
    def _validate_key(cls, key: SecretStr | None) -> SecretStr | None:
        if key is None:
            return None
        raw = key.get_secret_value().strip()
        if not (0 < len(raw) <= 256 and raw.isascii() and raw.replace("-", "").replace("_", "").isalnum()):
            raise ValueError("provide a YouTube Data API key or null to clear it")
        return SecretStr(raw)


@contextmanager
def _research_errors() -> Iterator[None]:
    try:
        yield
    except intel_service.ResearchQuotaExceeded as exc:
        headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s is not None else None
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc), headers=headers) from None
    except intel_service.ResearchNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except intel_service.ResearchUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None


@router.post("/v1/intel/trends", status_code=status.HTTP_201_CREATED, response_model=TrendReportOut)
def create_trend_report(body: intel_service.TrendRequest, tenant_id: TenantId, db: DbSession) -> TrendReportOut:
    with _research_errors():
        report = intel_service.run_trend_research(db, get_settings(), tenant_id, body)
    audit("intel.trends.create", report_id=str(report.id), suggestions=len(report.suggestions))
    return TrendReportOut.model_validate(report)


@router.get("/v1/intel/trends", response_model=list[intel_service.TrendReportSummary])
def list_trend_reports(tenant_id: TenantId) -> list[intel_service.TrendReportSummary]:
    with _research_errors():
        return intel_service.list_trend_reports(get_settings(), tenant_id)


@router.get("/v1/intel/trends/{report_id}", response_model=TrendReportOut)
def get_trend_report(report_id: uuid.UUID, tenant_id: TenantId) -> TrendReportOut:
    with _research_errors():
        return TrendReportOut.model_validate(intel_service.get_trend_report(get_settings(), tenant_id, report_id))


@router.delete("/v1/intel/trends/{report_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_trend_report(report_id: uuid.UUID, tenant_id: TenantId) -> None:
    with _research_errors():
        intel_service.remove_trend_report(get_settings(), tenant_id, report_id)
    audit("intel.trends.delete", report_id=str(report_id))


@router.post("/v1/intel/outliers", status_code=status.HTTP_201_CREATED, response_model=OutlierReportOut)
def run_outlier_report(body: intel_service.OutlierRequest, tenant_id: TenantId, db: DbSession) -> OutlierReportOut:
    with _research_errors():
        report = intel_service.run_outlier_report(db, get_settings(), tenant_id, body)
    audit("intel.outliers.create", report_id=str(report.id), candidates=len(report.candidates))
    return OutlierReportOut.model_validate(report)


@router.get("/v1/intel/outliers", response_model=list[intel_service.ReportSummary])
def list_outlier_reports(tenant_id: TenantId) -> list[intel_service.ReportSummary]:
    with _research_errors():
        return intel_service.list_outlier_reports(get_settings(), tenant_id)


@router.get("/v1/intel/outliers/{report_id}", response_model=OutlierReportOut)
def get_outlier_report(report_id: uuid.UUID, tenant_id: TenantId) -> OutlierReportOut:
    with _research_errors():
        return OutlierReportOut.model_validate(intel_service.get_outlier_report(get_settings(), tenant_id, report_id))


@router.delete("/v1/intel/outliers/{report_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_outlier_report(report_id: uuid.UUID, tenant_id: TenantId) -> None:
    with _research_errors():
        intel_service.remove_outlier_report(get_settings(), tenant_id, report_id)
    audit("intel.outliers.delete", report_id=str(report_id))


@router.get("/v1/intel/reference", response_model=intel_service.ReferenceMetadata)
def inspect_reference_video(
    url: Annotated[intel_service.YouTubeVideoRef, Query()], tenant_id: TenantId, db: DbSession
) -> intel_service.ReferenceMetadata:
    with _research_errors():
        return intel_service.inspect_reference_video(db, get_settings(), tenant_id, url)


@router.get("/v1/intel/quota", response_model=intel_service.ResearchQuota)
def get_research_quota(tenant_id: TenantId, db: DbSession) -> intel_service.ResearchQuota:
    with _research_errors():
        return intel_service.get_research_quota(db, get_settings(), tenant_id)


@router.put("/v1/intel/youtube-key", status_code=status.HTTP_204_NO_CONTENT)
def put_research_youtube_key(body: YouTubeKeySettings, tenant_id: TenantId, db: DbSession) -> None:
    with _research_errors():
        api_key = body.api_key.get_secret_value() if body.api_key is not None else None
        intel_service.set_youtube_key(db, get_settings(), tenant_id, api_key)
    audit("intel.youtube_key.update", configured=body.api_key is not None)
