"""Trend, idea research, and reference profile HTTP routes (VS-09-008, VS-15-001, docs/API.md, docs/INTEL.md).

POST   /v1/intel/trends                         suggest topics from official YouTube Data API v3 with source shown
GET    /v1/intel/trends                         list this tenant's trend research reports (30-day retention)
GET    /v1/intel/trends/{report_id}             inspect one saved trend report (404 cross-tenant)
DELETE /v1/intel/trends/{report_id}             delete one saved trend report (404 cross-tenant)
POST   /v1/intel/outliers                       discover YouTube videos outperforming their channel's median
GET    /v1/intel/outliers                       list this tenant's outlier reports (30-day retention)
GET    /v1/intel/outliers/{report_id}           inspect one saved outlier report (404 cross-tenant)
DELETE /v1/intel/outliers/{report_id}           delete one saved outlier report (404 cross-tenant)
GET    /v1/intel/reference                      inspect one YouTube reference video's metadata and chapters
GET    /v1/intel/quota                          inspect this tenant's daily YouTube Data API quota usage
PUT    /v1/intel/youtube-key                    store or clear this tenant's sealed YouTube Data API key
POST   /v1/intel/reference-profiles             queue measured reference profiling job (upload or URL)
GET    /v1/intel/reference-profiles             list completed reference profiles for this tenant
GET    /v1/intel/reference-profiles/{profile_id} inspect one measured reference profile (404 cross-tenant)
DELETE /v1/intel/reference-profiles/{profile_id} delete one measured reference profile (404 cross-tenant)
POST   /v1/intel/format-profiles                extract a FormatProfile from a reference profile or transcript
GET    /v1/intel/format-profiles                list saved format profiles for this tenant
GET    /v1/intel/format-profiles/{profile_id}   inspect one saved format profile (404 cross-tenant)
POST   /v1/intel/topic-demand                   measure search demand via paid intel provider (503 when off)
POST   /v1/intel/niche                          expand and rank niche topics via paid intel provider (503 when off)
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from video_studio import format_service, intel_service, reference_service
from video_studio.api import DbSession, JobOut, TenantId, _enqueue_all, _out, _require_storage
from video_studio.config import get_settings
from video_studio.db import Job, utcnow
from video_studio.intel.opportunities import (
    FormatCostEnvelope,
    OpportunityProviderKind,
    RankedOpportunityRecord,
    UnrankedOpportunityCandidate,
)
from video_studio.intel.outliers import OutlierCandidate
from video_studio.intel.reference_download import ReferenceDownloadError
from video_studio.intel.trends import SourceLicense, SourceProvider, TopicSuggestion
from video_studio.observability import audit
from video_studio.usage import admit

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


class OpportunityReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    generated_at: str
    channel_id: uuid.UUID | None
    provider: OpportunityProviderKind
    input_hash: str
    ranked: tuple[RankedOpportunityRecord, ...]
    unranked: tuple[UnrankedOpportunityCandidate, ...]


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
    except intel_service.ResearchInvalid as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except intel_service.ResearchUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None
    except reference_service.ProfileConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ReferenceDownloadError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except format_service.MissingTranscript as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None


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


@router.post("/v1/intel/reference-profiles", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def profile_reference(
    body: reference_service.ProfileRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> JobOut:
    _require_storage()
    decision = admit(db, tenant_id, utcnow(), renders=False)
    if idempotency_key:
        existing = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
        if existing is not None:
            if existing.kind != reference_service.KIND or (existing.options or {}).get(
                "_request_fingerprint"
            ) != reference_service.request_fingerprint(body):
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different request")
            return _out(existing)
    with _research_errors():
        job = reference_service.make_job(db, get_settings(), tenant_id, body, idempotency_key)
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 30)},
        )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused by another job") from None
    _enqueue_all(db, [job])
    db.refresh(job)
    audit("intel.reference_profile.create", job_id=str(job.id), has_upload=body.upload_id is not None)
    return _out(job)


@router.get("/v1/intel/reference-profiles", response_model=list[reference_service.ProfileSummary])
def list_reference_profiles(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[reference_service.ProfileSummary]:
    return reference_service.list_profiles(db, tenant_id, limit)


@router.get("/v1/intel/reference-profiles/{profile_id}", response_model=reference_service.ReferenceProfileOut)
def get_reference_profile(
    profile_id: uuid.UUID, tenant_id: TenantId, db: DbSession
) -> reference_service.ReferenceProfileOut:
    with _research_errors():
        return reference_service.get_profile(db, get_settings(), tenant_id, profile_id)


@router.delete("/v1/intel/reference-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_reference_profile(profile_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    with _research_errors():
        reference_service.delete_profile(db, get_settings(), tenant_id, profile_id)
    audit("intel.reference_profile.delete", profile_id=str(profile_id))


@router.post("/v1/intel/format-profiles", status_code=status.HTTP_201_CREATED, response_model=format_service.FormatOut)
def analyze_reference_format(
    body: format_service.FormatRequest, tenant_id: TenantId, db: DbSession
) -> format_service.FormatOut:
    with _research_errors():
        result = format_service.analyze(db, get_settings(), tenant_id, body)
    audit("intel.format_profile.create", profile_id=str(result.id))
    return result


@router.get("/v1/intel/format-profiles", response_model=list[format_service.FormatSummary])
def list_format_profiles(
    tenant_id: TenantId,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[format_service.FormatSummary]:
    with _research_errors():
        return format_service.list_profiles(get_settings(), tenant_id, limit)


@router.get("/v1/intel/format-profiles/{profile_id}", response_model=format_service.FormatOut)
def get_format_profile(profile_id: uuid.UUID, tenant_id: TenantId) -> format_service.FormatOut:
    with _research_errors():
        return format_service.get_profile(get_settings(), tenant_id, profile_id)


@router.post("/v1/intel/topic-demand", response_model=list[intel_service.TopicMeasurement])
def topic_demand(
    body: intel_service.TopicDemandRequest, tenant_id: TenantId, db: DbSession
) -> list[intel_service.TopicMeasurement]:
    with _research_errors():
        return intel_service.measure_topic_demand(db, get_settings(), tenant_id, body)


@router.post("/v1/intel/niche", response_model=list[intel_service.NicheCandidate])
def research_niche(
    body: intel_service.NicheRequest, tenant_id: TenantId, db: DbSession
) -> list[intel_service.NicheCandidate]:
    with _research_errors():
        return intel_service.research_niche(db, get_settings(), tenant_id, body)


@router.put("/v1/intel/format-envelopes/{format_name}", response_model=FormatCostEnvelope)
def put_format_envelope(
    format_name: str,
    body: intel_service.FormatEnvelopeUpsertRequest,
    tenant_id: TenantId,
) -> FormatCostEnvelope:
    with _research_errors():
        envelope = intel_service.upsert_format_envelope(get_settings(), tenant_id, format_name, body)
    audit("intel.format_envelope.upsert", format=envelope.format)
    return envelope


@router.get("/v1/intel/format-envelopes", response_model=list[FormatCostEnvelope])
def list_format_envelopes(tenant_id: TenantId) -> list[FormatCostEnvelope]:
    with _research_errors():
        return intel_service.list_format_envelopes(get_settings(), tenant_id)


@router.get("/v1/intel/format-envelopes/{format_name}", response_model=FormatCostEnvelope)
def get_format_envelope(format_name: str, tenant_id: TenantId) -> FormatCostEnvelope:
    with _research_errors():
        return intel_service.get_format_envelope(get_settings(), tenant_id, format_name)


@router.delete("/v1/intel/format-envelopes/{format_name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_format_envelope(format_name: str, tenant_id: TenantId) -> None:
    with _research_errors():
        intel_service.remove_format_envelope(get_settings(), tenant_id, format_name)
    audit("intel.format_envelope.delete", format=format_name)


@router.post("/v1/intel/opportunities/rank", status_code=status.HTTP_201_CREATED, response_model=OpportunityReportOut)
def rank_opportunities_route(
    body: intel_service.RankOpportunitiesRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> OpportunityReportOut:
    with _research_errors():
        report = intel_service.run_opportunity_ranking(db, get_settings(), tenant_id, body)
    audit(
        "intel.opportunities.rank",
        report_id=str(report.id),
        ranked=len(report.ranked),
        unranked=len(report.unranked),
    )
    return OpportunityReportOut.model_validate(report)


@router.get("/v1/intel/opportunities", response_model=list[intel_service.OpportunityReportSummary])
def list_opportunity_reports(tenant_id: TenantId) -> list[intel_service.OpportunityReportSummary]:
    with _research_errors():
        return intel_service.list_opportunity_reports(get_settings(), tenant_id)


@router.get("/v1/intel/opportunities/{report_id}", response_model=OpportunityReportOut)
def get_opportunity_report(report_id: uuid.UUID, tenant_id: TenantId) -> OpportunityReportOut:
    with _research_errors():
        return OpportunityReportOut.model_validate(
            intel_service.get_opportunity_report(get_settings(), tenant_id, report_id)
        )


@router.delete("/v1/intel/opportunities/{report_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_opportunity_report(report_id: uuid.UUID, tenant_id: TenantId) -> None:
    with _research_errors():
        intel_service.remove_opportunity_report(get_settings(), tenant_id, report_id)
    audit("intel.opportunities.delete", report_id=str(report_id))
