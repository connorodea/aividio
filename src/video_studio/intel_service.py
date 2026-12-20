"""Tenant-scoped YouTube metadata, outlier, and trend/topic research service (VS-09-008).

Shared by the REST API (``intel_api.py``), GraphQL slice (``gql/intel.py``), and agent tools.
Uses only official APIs (YouTube Data API v3) with tenant-sealed credentials taking precedence
over the server key, atomic daily per-plan quota accounting, and strict 30-day tenant-scoped storage.
"""

from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from math import ceil
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import ChannelProfile, ChannelProfileVersion, Tenant, utcnow
from video_studio.intel import niche_research, topic_demand
from video_studio.intel.niche_research import blocked_topics, load_used_topics
from video_studio.intel.opportunities import (
    ComparableVideo,
    FormatCostEnvelope,
    OfflineOpportunityProvider,
    OpportunityCandidateInput,
    OpportunityProviderKind,
    OpportunityReport,
    ProductionMode,
    delete_format_envelope,
    delete_opportunity_report,
    load_all_format_envelopes,
    load_format_envelope,
    load_opportunity_report,
    normalize_format_key,
    rank_opportunities,
    save_format_envelope,
    save_opportunity_report,
)
from video_studio.intel.outliers import (
    OutlierReport,
    ShortsFilter,
    YouTubeDataApiError,
    YouTubeDataApiOutlierProvider,
    YouTubeQuotaExceededError,
    delete_outlier_report,
    discover_outliers,
    load_outlier_report,
    parse_iso_duration,
    save_outlier_report,
)
from video_studio.intel.providers import HttpIntelProvider, open_tenant_api_key, seal_tenant_api_key, tenant_intel_dir
from video_studio.intel.trends import (
    SourceLicense,
    SourceProvider,
    TrendReport,
    delete_trend_report,
    load_trend_report,
    save_trend_report,
    suggest_topics_from_outliers,
)
from video_studio.llm_budget import spend_llm_call
from video_studio.providers.base import ProviderError
from video_studio.usage import plan_for

_REPORT_TTL = timedelta(days=30)
_BASELINE_VIDEOS = 30
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_CHAPTER = re.compile(r"(?:(\d{1,3}):)?(\d{1,3}):([0-5]\d)\s+(?:[-–—]\s+)?(.+)", re.ASCII)
_paid_transport: httpx.BaseTransport | None = None


class ResearchError(RuntimeError):
    """A research request could not be completed. Messages are safe to return."""


class ResearchUnavailable(ResearchError):
    pass


class ResearchNotFound(ResearchError):
    pass


class ResearchInvalid(ResearchError):
    pass


class ResearchQuotaExceeded(ResearchError):
    def __init__(self, message: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


SearchQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class OutlierRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries: list[SearchQuery] = Field(min_length=1, max_length=5)
    per_query: int = Field(default=25, ge=1, le=50)
    min_views: int = Field(default=100_000, ge=0)
    shorts: ShortsFilter = "include"


class TrendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries: list[SearchQuery] = Field(min_length=1, max_length=5)
    per_query: int = Field(default=25, ge=1, le=50)
    min_views: int = Field(default=10_000, ge=0)
    shorts: ShortsFilter = "include"
    max_topics: int = Field(default=10, ge=1, le=50)
    channel_id: UUID | None = None


class TopicDemandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topics: list[SearchQuery] = Field(min_length=1, max_length=5)
    geo: str = Field(default=topic_demand.DEFAULT_GEO, pattern=r"^(?:[A-Z]{2}|)$")
    timeframe: str = Field(default=topic_demand.DEFAULT_TIMEFRAME, pattern=r"^[a-z0-9_]{1,32}$")


class NicheRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    niche: SearchQuery
    seeds: list[SearchQuery] = Field(default_factory=list, max_length=4)
    forbidden_topics: list[SearchQuery] = Field(default_factory=list, max_length=10)
    language: str = Field(default="en", pattern=r"^[a-z]{2}(?:-[A-Z]{2})?$")


class TopicMeasurement(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    topic: str
    demand: float
    slope: float
    buckets: int
    granularity: str | None
    stale: bool


class NicheCandidate(BaseModel):
    topic: str
    score: float


class ReportSummary(BaseModel):
    id: UUID
    created_at: datetime
    queries: tuple[str, ...]
    candidate_count: int
    quota_units_used: int


class TrendReportSummary(BaseModel):
    id: UUID
    created_at: datetime
    source_provider: SourceProvider
    source_license: SourceLicense
    queries: tuple[str, ...]
    channel_id: UUID | None
    suggestion_count: int
    quota_units_used: int


class Chapter(BaseModel):
    start_s: int
    title: str


class ReferenceMetadata(BaseModel):
    video_id: str
    title: str
    channel_id: str
    channel_title: str
    duration_s: float
    views: int | None
    likes: int | None
    comments: int | None
    published_at: str
    tags: list[str]
    category_id: str | None
    chapters: list[Chapter]
    channel_subscribers: int | None
    channel_video_count: int | None
    quota_units_used: int


class ResearchQuota(BaseModel):
    utc_day: date
    key_source: Literal["tenant", "server"] | None
    units_used: int
    units_reserved: int
    units_left: int | None
    daily_limit: int | None


class FormatEnvelopeUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    programmatic_min_usd: float = Field(ge=0.0)
    programmatic_max_usd: float = Field(ge=0.0)
    generative_min_usd: float = Field(ge=0.0)
    generative_max_usd: float = Field(ge=0.0)
    preferred_mode: ProductionMode | None = None
    max_budget_usd: float | None = Field(default=None, gt=0.0)


class RankOpportunitiesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[OpportunityCandidateInput] = Field(min_length=1, max_length=100)
    comparable_videos: list[ComparableVideo] = Field(default_factory=list, max_length=500)
    format_envelopes: list[FormatCostEnvelope] = Field(default_factory=list, max_length=50)
    channel_id: UUID | None = None
    use_offline_provider: bool = False


class OpportunityReportSummary(BaseModel):
    id: UUID
    created_at: datetime
    channel_id: UUID | None
    provider: OpportunityProviderKind
    input_hash: str
    ranked_count: int
    unranked_count: int


class _Usage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    used: int = Field(ge=0)
    reserved: int = Field(ge=0)


def parse_video_id(url_or_id: str) -> str:
    """Extract an ID without fetching or following anything at the supplied URL."""
    value = url_or_id.strip()
    if _VIDEO_ID.fullmatch(value):
        return value
    if len(value) <= 2048 and not any(c.isspace() or ord(c) < 32 for c in value):
        try:
            url = urlsplit(value)
            if url.scheme in ("https", "http"):
                host = url.netloc.lower()
                if host == "youtu.be":
                    video_id = url.path.removeprefix("/")
                    if _VIDEO_ID.fullmatch(video_id):
                        return video_id
                elif host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
                    if url.path == "/watch":
                        ids = parse_qs(url.query, keep_blank_values=True).get("v", [])
                        if len(ids) == 1 and _VIDEO_ID.fullmatch(ids[0]):
                            return ids[0]
                    elif url.path.startswith("/shorts/"):
                        video_id = url.path.removeprefix("/shorts/")
                        if _VIDEO_ID.fullmatch(video_id):
                            return video_id
        except ValueError:
            pass
    raise ValueError("provide a YouTube watch, youtu.be or Shorts URL, or an 11-character video ID")


YouTubeVideoRef = Annotated[str, StringConstraints(max_length=2048), AfterValidator(parse_video_id)]


def parse_chapters(description: str) -> list[Chapter]:
    chapters = []
    for line in description.splitlines():
        match = _CHAPTER.fullmatch(line.strip())
        if match:
            hours, minutes, seconds, title = match.groups()
            if hours is None or int(minutes) < 60:
                chapters.append(Chapter(start_s=int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds), title=title))
    return chapters


def _tenant(db: Session, tenant_id: UUID) -> Tenant:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise ResearchNotFound("Tenant not found")
    return tenant


def set_youtube_key(db: Session, settings: Settings, tenant_id: UUID, api_key: str | None) -> None:
    tenant = _tenant(db, tenant_id)
    try:
        sealed = seal_tenant_api_key(tenant_id, api_key, settings=settings) if api_key else None
    except ProviderError:
        raise ResearchUnavailable("The tenant YouTube Data API key could not be stored") from None
    tenant.youtube_data_api_key_sealed = sealed
    db.commit()


def _key_source(settings: Settings, tenant: Tenant) -> Literal["tenant", "server"] | None:
    if tenant.youtube_data_api_key_sealed:
        return "tenant"
    return "server" if settings.youtube_data_api_key.strip() else None


def _youtube_key(settings: Settings, tenant: Tenant, source: Literal["tenant", "server"] | None) -> str:
    if source == "tenant":
        try:
            return open_tenant_api_key(tenant.id, tenant.youtube_data_api_key_sealed or "", settings=settings)
        except (ProviderError, ValueError):
            raise ResearchUnavailable("The tenant YouTube Data API key could not be opened; set it again") from None
    if source == "server":
        return settings.youtube_data_api_key
    raise ResearchUnavailable("YouTube Data API is not configured; set a tenant key or VS_YOUTUBE_DATA_API_KEY")


def _day_limit(settings: Settings, tenant: Tenant) -> int:
    return {
        "free": settings.youtube_daily_quota_free,
        "pro": settings.youtube_daily_quota_pro,
        "business": settings.youtube_daily_quota_business,
    }[plan_for(tenant).name]


@contextmanager
def _storage() -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError):
        raise ResearchUnavailable("YouTube research storage is unavailable") from None


def _quota_path(settings: Settings, tenant_id: UUID, day: date) -> Path:
    return tenant_intel_dir(settings.data_dir, tenant_id, "youtube-quota", f"{day.isoformat()}.json")


def _read_usage(path: Path) -> _Usage:
    try:
        return _Usage.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return _Usage(used=0, reserved=0)


@contextmanager
def _locked_usage(path: Path) -> Iterator[_Usage]:
    with _storage():
        path.parent.mkdir(parents=True, exist_ok=True)
        # The lock stays on a separate inode because the data file is atomically replaced.
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            usage = _read_usage(path)
            yield usage
            with NamedTemporaryFile(mode="w", dir=path.parent, delete_on_close=False) as stream:
                stream.write(usage.model_dump_json())
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                Path(stream.name).replace(path)


def get_research_quota(db: Session, settings: Settings, tenant_id: UUID) -> ResearchQuota:
    tenant = _tenant(db, tenant_id)
    source = _key_source(settings, tenant)
    day = utcnow().date()
    limit = None if source == "tenant" else _day_limit(settings, tenant)
    with _storage():
        usage = _read_usage(_quota_path(settings, tenant_id, day))
    return ResearchQuota(
        utc_day=day,
        key_source=source,
        units_used=usage.used,
        units_reserved=usage.reserved,
        units_left=None if limit is None else max(0, limit - usage.used - usage.reserved),
        daily_limit=limit,
    )


@contextmanager
def _metered_provider(
    db: Session, settings: Settings, tenant_id: UUID, estimate: int
) -> Iterator[YouTubeDataApiOutlierProvider]:
    tenant = _tenant(db, tenant_id)
    source = _key_source(settings, tenant)
    key = _youtube_key(settings, tenant, source)
    try:
        with httpx.Client() as client:
            provider = YouTubeDataApiOutlierProvider(key, client=client, single_page=True)
            if source == "tenant":
                yield provider
                return

            now = utcnow()
            day = now.date()
            limit = _day_limit(settings, tenant)
            with _storage():
                path = _quota_path(settings, tenant_id, day)
            with _locked_usage(path) as usage:
                left = max(0, limit - usage.used - usage.reserved)
                if estimate > left:
                    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    raise ResearchQuotaExceeded(
                        f"This request needs up to {estimate} YouTube quota units; {left} left today",
                        retry_after_s=ceil((tomorrow - now).total_seconds()),
                    )
                usage.reserved += estimate
            try:
                yield provider
            finally:
                # Count even failed attempts. A worker that dies leaves its reservation held for the day.
                with _locked_usage(path) as usage:
                    usage.reserved -= estimate
                    usage.used += provider.quota_units_used
    except YouTubeQuotaExceededError:
        raise ResearchQuotaExceeded("The YouTube Data API project quota is exhausted") from None
    except YouTubeDataApiError as exc:
        raise ResearchUnavailable(str(exc)) from None


def _estimate_discovery_units(query_count: int, per_query: int) -> int:
    videos = query_count * per_query
    # One search page per query. In the worst case every result qualifies and has its own channel:
    # video details and channel details (batched), one recent-uploads page per channel, then upload stats (batched).
    return 100 * query_count + 2 * ceil(videos / 50) + videos + ceil(videos * _BASELINE_VIDEOS / 50)


def _channel_filters(
    db: Session, settings: Settings, tenant_id: UUID, channel_id: UUID | None
) -> tuple[list[str], set[str]]:
    if channel_id is None:
        return [], set()
    channel = db.scalar(
        select(ChannelProfile).where(ChannelProfile.id == channel_id, ChannelProfile.tenant_id == tenant_id)
    )
    if channel is None:
        raise ResearchNotFound("Channel profile not found")
    version_row = db.scalar(
        select(ChannelProfileVersion).where(
            ChannelProfileVersion.profile_id == channel.id,
            ChannelProfileVersion.version == channel.version,
        )
    )
    cfg = version_row.config if version_row is not None and isinstance(version_row.config, dict) else {}
    content = cfg.get("content") if isinstance(cfg.get("content"), dict) else {}
    raw_forbidden = content.get("forbidden_topics") or cfg.get("forbidden_topics") or []
    forbidden = [str(item).strip() for item in raw_forbidden if isinstance(item, str) and item.strip()]
    block_days = cfg.get("duplicate_topic_block_days")
    if not isinstance(block_days, int) or block_days < 0:
        block_days = 30
    with _storage():
        used = load_used_topics(Path(settings.data_dir), tenant_id, channel.slug)
    return forbidden, blocked_topics(used, block_days, utcnow())


def run_trend_research(db: Session, settings: Settings, tenant_id: UUID, request: TrendRequest) -> TrendReport:
    """Query the official YouTube Data API v3 and synthesize tenant-scoped topic suggestions with source shown."""
    forbidden, used_blocked = _channel_filters(db, settings, tenant_id, request.channel_id)
    queries = tuple(dict.fromkeys(request.queries))
    estimate = _estimate_discovery_units(len(queries), request.per_query)
    with _metered_provider(db, settings, tenant_id, estimate) as provider:
        outlier_report = discover_outliers(
            provider,
            queries,
            per_query=request.per_query,
            min_views=request.min_views,
            shorts=request.shorts,
            baseline_videos=_BASELINE_VIDEOS,
        )
    trend_report = suggest_topics_from_outliers(
        outlier_report,
        max_topics=request.max_topics,
        forbidden_topics=forbidden,
        used_topics=used_blocked,
        source_provider="youtube_data_api_v3",
        source_license="official_api",
        channel_id=request.channel_id,
    )
    trend_report = replace(trend_report, id=uuid4(), created_at=utcnow())
    with _storage():
        save_trend_report(Path(settings.data_dir), tenant_id, str(trend_report.id), trend_report)
    return trend_report


def _read_trend_report(settings: Settings, tenant_id: UUID, report_id: UUID, cutoff: datetime) -> TrendReport | None:
    slug = str(report_id)
    report = load_trend_report(Path(settings.data_dir), tenant_id, slug)
    if report is None or report.id != report_id or report.created_at is None or report.created_at.tzinfo is None:
        return None
    if report.created_at < cutoff:
        delete_trend_report(Path(settings.data_dir), tenant_id, slug)
        return None
    return report


def get_trend_report(settings: Settings, tenant_id: UUID, report_id: UUID) -> TrendReport:
    with _storage():
        report = _read_trend_report(settings, tenant_id, report_id, utcnow() - _REPORT_TTL)
    if report is None:
        raise ResearchNotFound("Trend report not found")
    return report


def list_trend_reports(settings: Settings, tenant_id: UUID) -> list[TrendReportSummary]:
    cutoff = utcnow() - _REPORT_TTL
    reports = []
    with _storage():
        root = tenant_intel_dir(Path(settings.data_dir), tenant_id, "trends")
        for path in root.glob("*"):
            try:
                report_id = UUID(path.name)
            except ValueError:
                continue
            if (report := _read_trend_report(settings, tenant_id, report_id, cutoff)) and report.created_at is not None:
                reports.append(
                    TrendReportSummary(
                        id=report_id,
                        created_at=report.created_at,
                        source_provider=report.source_provider,
                        source_license=report.source_license,
                        queries=report.queries,
                        channel_id=report.channel_id,
                        suggestion_count=len(report.suggestions),
                        quota_units_used=report.quota_units_used,
                    )
                )
    return sorted(reports, key=lambda report: report.created_at, reverse=True)


def remove_trend_report(settings: Settings, tenant_id: UUID, report_id: UUID) -> None:
    with _storage():
        report = _read_trend_report(settings, tenant_id, report_id, utcnow() - _REPORT_TTL)
        if report is None:
            raise ResearchNotFound("Trend report not found")
        delete_trend_report(Path(settings.data_dir), tenant_id, str(report_id))


def run_outlier_report(db: Session, settings: Settings, tenant_id: UUID, request: OutlierRequest) -> OutlierReport:
    queries = tuple(dict.fromkeys(request.queries))
    estimate = _estimate_discovery_units(len(queries), request.per_query)
    with _metered_provider(db, settings, tenant_id, estimate) as provider:
        report = discover_outliers(
            provider,
            queries,
            per_query=request.per_query,
            min_views=request.min_views,
            shorts=request.shorts,
            baseline_videos=_BASELINE_VIDEOS,
        )
    report = replace(report, id=uuid4(), created_at=utcnow())
    with _storage():
        save_outlier_report(Path(settings.data_dir), tenant_id, str(report.id), report)
    return report


def _read_report(settings: Settings, tenant_id: UUID, report_id: UUID, cutoff: datetime) -> OutlierReport | None:
    slug = str(report_id)
    report = load_outlier_report(Path(settings.data_dir), tenant_id, slug)
    if report is None or report.id != report_id or report.created_at is None or report.created_at.tzinfo is None:
        return None
    if report.created_at < cutoff:
        delete_outlier_report(Path(settings.data_dir), tenant_id, slug)
        return None
    return report


def get_outlier_report(settings: Settings, tenant_id: UUID, report_id: UUID) -> OutlierReport:
    with _storage():
        report = _read_report(settings, tenant_id, report_id, utcnow() - _REPORT_TTL)
    if report is None:
        raise ResearchNotFound("Outlier report not found")
    return report


def list_outlier_reports(settings: Settings, tenant_id: UUID) -> list[ReportSummary]:
    cutoff = utcnow() - _REPORT_TTL
    reports = []
    with _storage():
        root = tenant_intel_dir(Path(settings.data_dir), tenant_id, "outliers")
        for path in root.glob("*"):
            try:
                report_id = UUID(path.name)
            except ValueError:
                continue
            if (report := _read_report(settings, tenant_id, report_id, cutoff)) and report.created_at is not None:
                reports.append(
                    ReportSummary(
                        id=report_id,
                        created_at=report.created_at,
                        queries=report.queries,
                        candidate_count=len(report.candidates),
                        quota_units_used=report.quota_units_used,
                    )
                )
    return sorted(reports, key=lambda report: report.created_at, reverse=True)


def remove_outlier_report(settings: Settings, tenant_id: UUID, report_id: UUID) -> None:
    with _storage():
        report = _read_report(settings, tenant_id, report_id, utcnow() - _REPORT_TTL)
        if report is None:
            raise ResearchNotFound("Outlier report not found")
        delete_outlier_report(Path(settings.data_dir), tenant_id, str(report_id))


def inspect_reference_video(db: Session, settings: Settings, tenant_id: UUID, url_or_id: str) -> ReferenceMetadata:
    video_id = parse_video_id(url_or_id)
    with _metered_provider(db, settings, tenant_id, 2) as provider:
        items = provider.reference_items(video_id)
    if items is None:
        raise ResearchNotFound("YouTube video not found or unavailable")
    video, channel = items
    try:
        snippet = video["snippet"]
        stats = video.get("statistics", {})
        channel_stats = channel.get("statistics", {})
        subscribers = None if channel_stats.get("hiddenSubscriberCount") else channel_stats.get("subscriberCount")
        return ReferenceMetadata(
            video_id=video_id,
            title=snippet["title"],
            channel_id=snippet["channelId"],
            channel_title=snippet["channelTitle"],
            duration_s=parse_iso_duration(video["contentDetails"]["duration"]),
            views=stats.get("viewCount"),
            likes=stats.get("likeCount"),
            comments=stats.get("commentCount"),
            published_at=snippet["publishedAt"],
            tags=snippet.get("tags", []),
            category_id=snippet.get("categoryId"),
            chapters=parse_chapters(snippet.get("description", "")),
            channel_subscribers=subscribers,
            channel_video_count=channel_stats.get("videoCount"),
            quota_units_used=provider.quota_units_used,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ResearchUnavailable("YouTube Data API returned invalid video metadata") from None


@contextmanager
def _paid_provider(db: Session, settings: Settings, tenant_id: UUID, calls: int) -> Iterator[HttpIntelProvider]:
    try:
        url = urlsplit(settings.intel_api_base_url.strip())
    except ValueError:
        raise ResearchUnavailable("Paid intel is not available on this server") from None
    if (
        settings.intel_provider != "http"
        or not settings.intel_api_key.strip()
        or url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ResearchUnavailable("Paid intel is not available on this server")
    try:
        sealed = seal_tenant_api_key(tenant_id, settings.intel_api_key, settings=settings)
        spend_llm_call(db, tenant_id, "intel", count=calls, settings=settings)
        with httpx.Client(trust_env=False, transport=_paid_transport) as client:
            yield HttpIntelProvider(
                tenant_id=tenant_id,
                allow_paid=True,
                paid_suggest=True,
                sealed_api_key=sealed,
                api_base_url=settings.intel_api_base_url,
                settings=settings,
                client=client,
                timeout_s=10.0,
            )
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        raise ResearchUnavailable(
            "Paid intel is not available on this server for this account's remaining budget"
        ) from None
    except (ProviderError, ArithmeticError, ValueError):
        raise ResearchUnavailable("The paid intel provider could not complete this request") from None


def _redact_intel_text(settings: Settings, text: str) -> str:
    return text.replace(settings.intel_api_key.strip(), "[redacted]")[:200]


def measure_topic_demand(
    db: Session, settings: Settings, tenant_id: UUID, request: TopicDemandRequest
) -> list[TopicMeasurement]:
    topics = list(dict.fromkeys(request.topics))
    with _paid_provider(db, settings, tenant_id, len(topics)) as provider:
        measurements, _ = topic_demand.measure_topics(
            topics, provider=provider, geo=request.geo, timeframe=request.timeframe
        )
        result = []
        for topic, measured in measurements.items():
            interval = measured["granularity"]
            measured["granularity"] = _redact_intel_text(settings, interval) if isinstance(interval, str) else None
            result.append(TopicMeasurement(topic=_redact_intel_text(settings, topic), **measured))
        return result


def research_niche(db: Session, settings: Settings, tenant_id: UUID, request: NicheRequest) -> list[NicheCandidate]:
    channel = {
        "channel": {"niche": request.niche},
        "content": {"topic_themes": request.seeds, "forbidden_topics": request.forbidden_topics},
    }
    with _paid_provider(db, settings, tenant_id, len(set([request.niche, *request.seeds]))) as provider:
        ranked = niche_research.research_niche(channel, provider=provider, lang=request.language)
        return [NicheCandidate(topic=_redact_intel_text(settings, topic), score=score) for topic, score in ranked[:10]]


# ---------------------------------------------------------------------------
# Format cost envelopes & opportunity ranking (VS-15-008)
# ---------------------------------------------------------------------------


def _validated_format_name(raw_name: str) -> str:
    cleaned = (raw_name or "").strip()
    if not cleaned or len(cleaned) > 120 or not any(ch.isalnum() for ch in cleaned):
        raise ResearchInvalid("format_name must be 1-120 characters and contain at least one alphanumeric character")
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ResearchInvalid("format_name contains invalid path characters")
    return cleaned


def upsert_format_envelope(
    settings: Settings,
    tenant_id: UUID,
    format_name: str,
    request: FormatEnvelopeUpsertRequest,
) -> FormatCostEnvelope:
    """Create or update a tenant-scoped format cost envelope."""
    clean_format = _validated_format_name(format_name)
    try:
        envelope = FormatCostEnvelope(
            format=clean_format,
            programmatic_min_usd=request.programmatic_min_usd,
            programmatic_max_usd=request.programmatic_max_usd,
            generative_min_usd=request.generative_min_usd,
            generative_max_usd=request.generative_max_usd,
            preferred_mode=request.preferred_mode,
            max_budget_usd=request.max_budget_usd,
            updated_at=utcnow(),
        )
    except ValueError as exc:
        raise ResearchInvalid(str(exc)) from None
    with _storage():
        save_format_envelope(Path(settings.data_dir), tenant_id, envelope)
    return envelope


def list_format_envelopes(settings: Settings, tenant_id: UUID) -> list[FormatCostEnvelope]:
    """List all format cost envelopes declared by ``tenant_id``."""
    with _storage():
        envelopes = load_all_format_envelopes(Path(settings.data_dir), tenant_id)
    return sorted(envelopes.values(), key=lambda env: env.format.lower())


def get_format_envelope(settings: Settings, tenant_id: UUID, format_name: str) -> FormatCostEnvelope:
    """Read one format cost envelope for ``tenant_id``, raising 404 if absent or cross-tenant."""
    clean_format = _validated_format_name(format_name)
    with _storage():
        envelope = load_format_envelope(Path(settings.data_dir), tenant_id, clean_format)
    if envelope is None:
        raise ResearchNotFound("Format cost envelope not found")
    return envelope


def remove_format_envelope(settings: Settings, tenant_id: UUID, format_name: str) -> None:
    """Delete one format cost envelope for ``tenant_id``, raising 404 if absent or cross-tenant."""
    clean_format = _validated_format_name(format_name)
    with _storage():
        existed = delete_format_envelope(Path(settings.data_dir), tenant_id, clean_format)
    if not existed:
        raise ResearchNotFound("Format cost envelope not found")


def _channel_default_audience(db: Session, tenant_id: UUID, channel_id: UUID | None) -> str | None:
    if channel_id is None:
        return None
    channel = db.scalar(
        select(ChannelProfile).where(ChannelProfile.id == channel_id, ChannelProfile.tenant_id == tenant_id)
    )
    if channel is None:
        raise ResearchNotFound("Channel profile not found")
    version_row = db.scalar(
        select(ChannelProfileVersion).where(
            ChannelProfileVersion.profile_id == channel.id,
            ChannelProfileVersion.version == channel.version,
        )
    )
    cfg = version_row.config if version_row is not None and isinstance(version_row.config, dict) else {}
    audience = cfg.get("audience")
    if isinstance(audience, str) and audience.strip():
        return audience.strip()
    return None


def run_opportunity_ranking(
    db: Session,
    settings: Settings,
    tenant_id: UUID,
    request: RankOpportunitiesRequest,
) -> OpportunityReport:
    """Rank opportunity candidates for ``tenant_id`` and persist the tenant-scoped report."""
    default_audience = _channel_default_audience(db, tenant_id, request.channel_id)
    with _storage():
        envelopes = load_all_format_envelopes(Path(settings.data_dir), tenant_id)
    for inline in request.format_envelopes:
        envelopes[normalize_format_key(inline.format)] = inline

    provider = OfflineOpportunityProvider() if request.use_offline_provider else None
    now = utcnow()
    report = rank_opportunities(
        request.candidates,
        format_envelopes=envelopes,
        comparable_videos=request.comparable_videos,
        default_audience=default_audience,
        provider=provider,
        channel_id=request.channel_id,
        now=now,
    )
    persisted = report.model_copy(update={"id": uuid4(), "created_at": now})
    with _storage():
        save_opportunity_report(Path(settings.data_dir), tenant_id, str(persisted.id), persisted)
    return persisted


def _read_opportunity_report(
    settings: Settings, tenant_id: UUID, report_id: UUID, cutoff: datetime
) -> OpportunityReport | None:
    slug = str(report_id)
    report = load_opportunity_report(Path(settings.data_dir), tenant_id, slug)
    if report is None or report.id != report_id or report.created_at is None or report.created_at.tzinfo is None:
        return None
    if report.created_at < cutoff:
        delete_opportunity_report(Path(settings.data_dir), tenant_id, slug)
        return None
    return report


def get_opportunity_report(settings: Settings, tenant_id: UUID, report_id: UUID) -> OpportunityReport:
    with _storage():
        report = _read_opportunity_report(settings, tenant_id, report_id, utcnow() - _REPORT_TTL)
    if report is None:
        raise ResearchNotFound("Opportunity report not found")
    return report


def list_opportunity_reports(settings: Settings, tenant_id: UUID) -> list[OpportunityReportSummary]:
    cutoff = utcnow() - _REPORT_TTL
    summaries: list[OpportunityReportSummary] = []
    with _storage():
        root = tenant_intel_dir(Path(settings.data_dir), tenant_id, "opportunities")
        for path in root.glob("*"):
            try:
                report_id = UUID(path.name)
            except ValueError:
                continue
            if (
                report := _read_opportunity_report(settings, tenant_id, report_id, cutoff)
            ) and report.created_at is not None:
                summaries.append(
                    OpportunityReportSummary(
                        id=report_id,
                        created_at=report.created_at,
                        channel_id=report.channel_id,
                        provider=report.provider,
                        input_hash=report.input_hash,
                        ranked_count=len(report.ranked),
                        unranked_count=len(report.unranked),
                    )
                )
    return sorted(summaries, key=lambda item: item.created_at, reverse=True)


def remove_opportunity_report(settings: Settings, tenant_id: UUID, report_id: UUID) -> None:
    with _storage():
        report = _read_opportunity_report(settings, tenant_id, report_id, utcnow() - _REPORT_TTL)
        if report is None:
            raise ResearchNotFound("Opportunity report not found")
        delete_opportunity_report(Path(settings.data_dir), tenant_id, str(report_id))
