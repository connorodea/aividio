"""Job-linked YouTube Analytics v2 ingestion, durable SQLite store, and format-separated summaries (VS-12-007).

Invariants enforced across ingestion, persistence, and reporting:
1. Every ingested video record links back to its tenant-scoped `Publication`, `ChannelProfile`, and optional `Job`,
   enforcing 404 (`PublicationTargetNotFoundError`) on missing or cross-tenant IDs.
2. Core per-video metrics and `elapsedVideoTimeRatio` retention curves are parsed dynamically by `columnHeaders` name
   (never positional index), with graceful `None` fallback when retention curves are unavailable.
3. Explicit `METRIC_DEFINITIONS`, `schema_version`, `period_start`, `period_end`, and UTC `retrieved_at` are stored
   alongside every record, and re-ingesting the same `(tenant_id, external_video_id, period_start, period_end)` window
   updates metrics in-place while preserving `record_id` (idempotent).
4. **No Fake CTR & Format Separation:** Shorts never carry thumbnail impressions or CTR (`None`), long-form never
   fabricates CTR from `views / impressions` or defaults missing CTR to `0.0`, and `summarize_analytics` keeps
   `shorts` and `long_form` strictly separated.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

import httpx
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import ChannelProfile, Job, Publication, PublicationState, YouTubeVideoAnalytics, utcnow
from video_studio.youtube import VideoMeta, classify

VideoFormat = Literal["short", "long_form"]

SCHEMA_VERSION: Final = "youtube_analytics.v1"
YOUTUBE_ANALYTICS_REPORTS_URL: Final = "https://youtubeanalytics.googleapis.com/v2/reports"
ELIGIBLE_PUBLICATION_STATES: Final = frozenset(
    {
        PublicationState.PROCESSING,
        PublicationState.SCHEDULED,
        PublicationState.PUBLISHED,
    }
)
_CORE_METRICS: Final = (
    "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,"
    "subscribersGained,subscribersLost,likes,comments,shares"
)
_IMPRESSION_METRICS: Final = "videoThumbnailImpressions,videoThumbnailImpressionsClickRate"
_RETENTION_METRICS: Final = "audienceWatchRatio,relativeRetentionPerformance"
_RETRYABLE_STATUSES: Final = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_403_REASONS: Final = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"})

_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_GOOGLE_TOKEN_RE = re.compile(r"\bya29\.[A-Za-z0-9._-]+")
_QUERY_TOKEN_RE = re.compile(r"(access_token=)[^&\s]+", re.IGNORECASE)


def _scrub_secrets(text: str, *secrets: str) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _GOOGLE_TOKEN_RE.sub("[REDACTED]", cleaned)
    return _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)


class PublicationTargetNotFoundError(LookupError):
    """Requested `publication_id` or `job_id` does not exist for the caller's `tenant_id`."""


class YouTubeAnalyticsError(RuntimeError):
    """Sanitized failure from the YouTube Analytics v2 API (never embeds OAuth tokens)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reason: str | None = None,
        retryable: bool = False,
        scrub_tokens: Sequence[str] = (),
    ) -> None:
        safe_msg = _scrub_secrets(message, *scrub_tokens)
        super().__init__(safe_msg)
        self.status_code = status_code
        self.reason = reason
        self.retryable = retryable


class YouTubeCredentialNotConfiguredError(YouTubeAnalyticsError):
    """Channel profile has no connected YouTube OAuth credential for Analytics v2 ingestion."""


@dataclass(frozen=True, slots=True)
class MetricDefinition:
    """Canonical schema definition for a stored YouTube Analytics metric."""

    name: str
    youtube_metric: str
    unit: str
    aggregation: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "youtube_metric": self.youtube_metric,
            "unit": self.unit,
            "aggregation": self.aggregation,
            "description": self.description,
        }


METRIC_DEFINITIONS: Final[dict[str, MetricDefinition]] = {
    "views": MetricDefinition(
        name="views",
        youtube_metric="views",
        unit="count",
        aggregation="sum",
        description="Legitimate video views counted by YouTube Analytics during [period_start, period_end].",
    ),
    "watch_time_minutes": MetricDefinition(
        name="watch_time_minutes",
        youtube_metric="estimatedMinutesWatched",
        unit="minutes",
        aggregation="sum",
        description="Estimated total minutes of video playback time during [period_start, period_end].",
    ),
    "avg_view_duration_seconds": MetricDefinition(
        name="avg_view_duration_seconds",
        youtube_metric="averageViewDuration",
        unit="seconds",
        aggregation="weighted_mean",
        description="Average playback duration in seconds per view within the window.",
    ),
    "avg_view_percentage": MetricDefinition(
        name="avg_view_percentage",
        youtube_metric="averageViewPercentage",
        unit="percent",
        aggregation="weighted_mean",
        description="Average percentage of the video watched per view (0-100+).",
    ),
    "subscribers_gained": MetricDefinition(
        name="subscribers_gained",
        youtube_metric="subscribersGained",
        unit="count",
        aggregation="sum",
        description="Channel subscriptions attributed to this video during the window.",
    ),
    "subscribers_lost": MetricDefinition(
        name="subscribers_lost",
        youtube_metric="subscribersLost",
        unit="count",
        aggregation="sum",
        description="Channel unsubscribes attributed to this video during the window.",
    ),
    "likes": MetricDefinition(
        name="likes",
        youtube_metric="likes",
        unit="count",
        aggregation="sum",
        description="Net likes added on the video during the window, when returned.",
    ),
    "comments": MetricDefinition(
        name="comments",
        youtube_metric="comments",
        unit="count",
        aggregation="sum",
        description="Comments added on the video during the window, when returned.",
    ),
    "shares": MetricDefinition(
        name="shares",
        youtube_metric="shares",
        unit="count",
        aggregation="sum",
        description="Shares recorded for the video during the window, when returned.",
    ),
    "impressions": MetricDefinition(
        name="impressions",
        youtube_metric="videoThumbnailImpressions",
        unit="count",
        aggregation="sum",
        description="Registered YouTube thumbnail impressions (long-form only; None for Shorts or when omitted).",
    ),
    "impressions_ctr": MetricDefinition(
        name="impressions_ctr",
        youtube_metric="videoThumbnailImpressionsClickRate",
        unit="percent",
        aggregation="weighted_mean",
        description=(
            "YouTube thumbnail click-through percentage (0-100) reported directly by YouTube when "
            "videoThumbnailImpressions > 0 on long-form videos; never synthesized."
        ),
    ),
    "audience_watch_ratio": MetricDefinition(
        name="audience_watch_ratio",
        youtube_metric="audienceWatchRatio",
        unit="ratio",
        aggregation="point_series",
        description="Watch ratio at each elapsedVideoTimeRatio bucket along the video timeline.",
    ),
    "relative_retention_performance": MetricDefinition(
        name="relative_retention_performance",
        youtube_metric="relativeRetentionPerformance",
        unit="ratio",
        aggregation="point_series",
        description="Retention percentile/ratio relative to YouTube videos of similar length (0.0-1.0).",
    ),
}


def metric_definitions_snapshot() -> dict[str, dict[str, str]]:
    """Return a JSON-serializable copy of `METRIC_DEFINITIONS`."""
    return {key: definition.to_dict() for key, definition in METRIC_DEFINITIONS.items()}


# ---------------------------------------------------------------------------
# 1. Production Publication / Job Resolution & Format Classification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PublicationTarget:
    """Resolved link between a YouTube `external_video_id` and its production `Publication` / `Job`."""

    tenant_id: uuid.UUID
    publication_id: uuid.UUID
    job_id: uuid.UUID | None
    channel_profile_id: uuid.UUID
    youtube_channel_id: str | None
    external_video_id: str
    video_format: VideoFormat


def _extract_duration_ms(job_result: Mapping[str, Any]) -> int | None:
    raw_ms = job_result.get("duration_ms")
    if isinstance(raw_ms, (int, float)) and raw_ms > 0:
        return int(round(raw_ms))
    for sec_key in ("duration_seconds", "duration_s"):
        raw_s = job_result.get(sec_key)
        if isinstance(raw_s, (int, float)) and raw_s > 0:
            return int(round(float(raw_s) * 1000))
    return None


def classify_publication_format(
    publication_meta: Mapping[str, Any] | None,
    job_result: Mapping[str, Any] | None = None,
) -> VideoFormat:
    """Classify a published video as `'short'` or `'long_form'` using rendered geometry + metadata."""
    if job_result is not None:
        width = job_result.get("width")
        height = job_result.get("height")
        duration_ms = _extract_duration_ms(job_result)
        if isinstance(width, int) and width > 0 and isinstance(height, int) and height > 0:
            if duration_ms is not None:
                yt_kind = classify(VideoMeta(width=width, height=height, duration_ms=duration_ms))
                return "short" if yt_kind == "short" else "long_form"
            if width >= height:
                return "long_form"

    meta_kind = str((publication_meta or {}).get("kind") or "").strip().lower()
    if meta_kind == "short":
        return "short"
    return "long_form"


def resolve_publication_targets(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    publication_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    channel_profile_id: uuid.UUID | None = None,
) -> list[PublicationTarget]:
    """Resolve eligible published/scheduled/processing YouTube `Publication` rows for `tenant_id`."""
    if publication_id is not None:
        pub_row = session.execute(
            select(Publication.id, Publication.platform).where(
                Publication.id == publication_id, Publication.tenant_id == tenant_id
            )
        ).first()
        if pub_row is None:
            raise PublicationTargetNotFoundError(f"Publication {publication_id} not found")
        if pub_row[1] != "youtube":
            raise ValueError(f"Publication {publication_id} is on platform {pub_row[1]!r}, expected 'youtube'")

    if job_id is not None:
        exists_job = session.execute(
            select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id)
        ).scalar_one_or_none()
        if exists_job is None:
            raise PublicationTargetNotFoundError(f"Job {job_id} not found")

    if channel_profile_id is not None:
        exists_channel = session.execute(
            select(ChannelProfile.id).where(
                ChannelProfile.id == channel_profile_id, ChannelProfile.tenant_id == tenant_id
            )
        ).scalar_one_or_none()
        if exists_channel is None:
            raise PublicationTargetNotFoundError(f"Channel profile {channel_profile_id} not found")

    stmt = (
        select(Publication, ChannelProfile, Job)
        .join(
            ChannelProfile,
            and_(
                ChannelProfile.id == Publication.channel_profile_id,
                ChannelProfile.tenant_id == tenant_id,
            ),
        )
        .outerjoin(
            Job,
            and_(
                Job.id == Publication.job_id,
                Job.tenant_id == tenant_id,
            ),
        )
        .where(
            Publication.tenant_id == tenant_id,
            Publication.platform == "youtube",
            Publication.state.in_(ELIGIBLE_PUBLICATION_STATES),
            Publication.external_video_id.is_not(None),
        )
    )
    if publication_id is not None:
        stmt = stmt.where(Publication.id == publication_id)
    if job_id is not None:
        stmt = stmt.where(Publication.job_id == job_id)
    if channel_profile_id is not None:
        stmt = stmt.where(Publication.channel_profile_id == channel_profile_id)
    stmt = stmt.order_by(Publication.created_at.asc(), Publication.id.asc())

    targets: list[PublicationTarget] = []
    for pub, channel, job in session.execute(stmt).all():
        ext_id = (pub.external_video_id or "").strip()
        if not ext_id:
            continue
        video_format = classify_publication_format(pub.meta, job.result if job is not None else None)
        targets.append(
            PublicationTarget(
                tenant_id=tenant_id,
                publication_id=pub.id,
                job_id=job.id if job is not None else pub.job_id,
                channel_profile_id=pub.channel_profile_id,
                youtube_channel_id=channel.youtube_channel_id,
                external_video_id=ext_id,
                video_format=video_format,
            )
        )
    return targets


# ---------------------------------------------------------------------------
# 2. YouTube Analytics API v2 Client
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RetentionPoint:
    """Audience retention sample at one `elapsedVideoTimeRatio` bucket in [0.0, 1.0]."""

    elapsed_ratio: float
    audience_watch_ratio: float
    relative_retention_performance: float | None = None

    def __post_init__(self) -> None:
        if not 0.0 <= self.elapsed_ratio <= 1.0:
            raise ValueError(f"elapsed_ratio must be in [0.0, 1.0], got {self.elapsed_ratio}")
        if self.audience_watch_ratio < 0.0:
            raise ValueError(f"audience_watch_ratio must be >= 0.0, got {self.audience_watch_ratio}")

    def to_dict(self) -> dict[str, float | None]:
        return {
            "elapsed_ratio": self.elapsed_ratio,
            "audience_watch_ratio": self.audience_watch_ratio,
            "relative_retention_performance": self.relative_retention_performance,
        }


@dataclass(frozen=True, slots=True)
class RawVideoMetrics:
    """Raw single-video metrics parsed from YouTube Analytics v2 before format sanitization."""

    views: int = 0
    watch_time_minutes: float = 0.0
    avg_view_duration_seconds: float = 0.0
    avg_view_percentage: float | None = None
    subscribers_gained: int = 0
    subscribers_lost: int = 0
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    impressions: int | None = None
    impressions_ctr: float | None = None


def _parse_api_error(resp: httpx.Response, token: str) -> YouTubeAnalyticsError:
    reason: str | None = None
    detail = f"HTTP {resp.status_code}"
    try:
        payload = resp.json()
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            err_obj = payload["error"]
            msg = err_obj.get("message")
            if isinstance(msg, str) and msg.strip():
                detail = msg.strip()
            errors_list = err_obj.get("errors")
            if isinstance(errors_list, list) and errors_list and isinstance(errors_list[0], dict):
                raw_reason = errors_list[0].get("reason")
                if isinstance(raw_reason, str) and raw_reason.strip():
                    reason = raw_reason.strip()
    except ValueError:
        pass

    retryable = resp.status_code in _RETRYABLE_STATUSES or (
        resp.status_code == 403 and reason in _RETRYABLE_403_REASONS
    )
    return YouTubeAnalyticsError(
        f"YouTube Analytics v2 request failed (HTTP {resp.status_code}): {detail}",
        status_code=resp.status_code,
        reason=reason,
        retryable=retryable,
        scrub_tokens=(token,),
    )


def _header_index_map(payload: Mapping[str, Any]) -> list[str]:
    headers = payload.get("columnHeaders")
    if not isinstance(headers, list):
        raise YouTubeAnalyticsError("YouTube Analytics response missing columnHeaders list", retryable=False)
    names: list[str] = []
    for item in headers:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise YouTubeAnalyticsError("Malformed columnHeaders entry in YouTube Analytics response", retryable=False)
        names.append(item["name"])
    return names


class YouTubeAnalyticsClient:
    """Thin, token-scrubbing HTTP client for YouTube Analytics API v2 (`v2/reports`)."""

    def __init__(
        self,
        token_provider: Callable[[], str] | str | Any,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 15.0,
        base_url: str = YOUTUBE_ANALYTICS_REPORTS_URL,
    ) -> None:
        if timeout_s <= 0.0 or timeout_s > 60.0:
            raise ValueError("timeout_s must satisfy 0 < timeout_s <= 60.0")
        self._token_provider = token_provider
        self._transport = transport
        self._timeout_s = timeout_s
        self._base_url = base_url

    def _get_access_token(self) -> str:
        if isinstance(self._token_provider, str):
            tok = self._token_provider.strip()
        elif callable(self._token_provider):
            tok = str(self._token_provider() or "").strip()
        elif hasattr(self._token_provider, "token"):
            tok = str(self._token_provider.token or "").strip()
        else:
            raise YouTubeAnalyticsError("Unsupported token_provider for YouTubeAnalyticsClient", retryable=False)
        if not tok:
            raise YouTubeAnalyticsError("Empty OAuth access token for YouTube Analytics", retryable=False)
        return tok

    def _query(self, params: Mapping[str, str]) -> dict[str, Any]:
        token = self._get_access_token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            with httpx.Client(transport=self._transport, follow_redirects=False, timeout=self._timeout_s) as client:
                resp = client.get(self._base_url, params=params, headers=headers)
        except httpx.TimeoutException as exc:
            raise YouTubeAnalyticsError(
                f"YouTube Analytics request timed out ({type(exc).__name__})",
                retryable=True,
                scrub_tokens=(token,),
            ) from None
        except httpx.RequestError as exc:
            raise YouTubeAnalyticsError(
                f"YouTube Analytics transport error ({type(exc).__name__})",
                retryable=True,
                scrub_tokens=(token,),
            ) from None

        if resp.status_code != 200:
            raise _parse_api_error(resp, token)

        try:
            data = resp.json()
        except ValueError:
            raise YouTubeAnalyticsError(
                "YouTube Analytics returned invalid JSON",
                status_code=resp.status_code,
                retryable=True,
                scrub_tokens=(token,),
            ) from None
        if not isinstance(data, dict):
            raise YouTubeAnalyticsError("YouTube Analytics response root must be a JSON object", retryable=False)
        return data

    def fetch_video_metrics(
        self,
        external_video_id: str,
        *,
        period_start: date,
        period_end: date,
        channel_id: str | None = None,
        include_impressions: bool = True,
    ) -> RawVideoMetrics:
        vid = external_video_id.strip()
        if not vid:
            raise ValueError("external_video_id must not be empty")
        if period_start > period_end:
            raise ValueError("period_start must be <= period_end")

        ids_val = f"channel=={channel_id.strip()}" if channel_id and channel_id.strip() else "channel==MINE"
        metrics_str = f"{_CORE_METRICS},{_IMPRESSION_METRICS}" if include_impressions else _CORE_METRICS
        params = {
            "ids": ids_val,
            "startDate": period_start.isoformat(),
            "endDate": period_end.isoformat(),
            "dimensions": "video",
            "filters": f"video=={vid}",
            "metrics": metrics_str,
        }
        try:
            payload = self._query(params)
        except YouTubeAnalyticsError as exc:
            if include_impressions and exc.status_code == 400:
                payload = self._query({**params, "metrics": _CORE_METRICS})
            else:
                raise

        rows = payload.get("rows") or []
        if not rows:
            return RawVideoMetrics()

        header_names = _header_index_map(payload)
        selected_row = rows[0]
        if "video" in header_names:
            vid_idx = header_names.index("video")
            for candidate_row in rows:
                if isinstance(candidate_row, list) and len(candidate_row) > vid_idx and candidate_row[vid_idx] == vid:
                    selected_row = candidate_row
                    break

        mapped = dict(zip(header_names, selected_row, strict=False))

        def _opt_int(key: str) -> int | None:
            val = mapped.get(key)
            return int(val) if val is not None else None

        def _opt_float(key: str) -> float | None:
            val = mapped.get(key)
            return float(val) if val is not None else None

        return RawVideoMetrics(
            views=int(mapped.get("views") or 0),
            watch_time_minutes=float(mapped.get("estimatedMinutesWatched") or 0.0),
            avg_view_duration_seconds=float(mapped.get("averageViewDuration") or 0.0),
            avg_view_percentage=_opt_float("averageViewPercentage"),
            subscribers_gained=int(mapped.get("subscribersGained") or 0),
            subscribers_lost=int(mapped.get("subscribersLost") or 0),
            likes=_opt_int("likes"),
            comments=_opt_int("comments"),
            shares=_opt_int("shares"),
            impressions=_opt_int("videoThumbnailImpressions"),
            impressions_ctr=_opt_float("videoThumbnailImpressionsClickRate"),
        )

    def fetch_retention_curve(
        self,
        external_video_id: str,
        *,
        period_start: date,
        period_end: date,
        channel_id: str | None = None,
    ) -> tuple[RetentionPoint, ...] | None:
        vid = external_video_id.strip()
        if not vid:
            raise ValueError("external_video_id must not be empty")
        if period_start > period_end:
            raise ValueError("period_start must be <= period_end")

        ids_val = f"channel=={channel_id.strip()}" if channel_id and channel_id.strip() else "channel==MINE"
        params = {
            "ids": ids_val,
            "startDate": period_start.isoformat(),
            "endDate": period_end.isoformat(),
            "dimensions": "elapsedVideoTimeRatio",
            "filters": f"video=={vid}",
            "metrics": _RETENTION_METRICS,
        }
        try:
            payload = self._query(params)
        except YouTubeAnalyticsError as exc:
            if exc.status_code in {400, 403} and not exc.retryable:
                return None
            raise

        rows = payload.get("rows") or []
        if not rows:
            return None

        header_names = _header_index_map(payload)
        points: list[RetentionPoint] = []
        for row in rows:
            if not isinstance(row, list):
                continue
            mapped = dict(zip(header_names, row, strict=False))
            ratio_raw = mapped.get("elapsedVideoTimeRatio")
            watch_raw = mapped.get("audienceWatchRatio")
            if ratio_raw is None or watch_raw is None:
                continue
            rel_raw = mapped.get("relativeRetentionPerformance")
            points.append(
                RetentionPoint(
                    elapsed_ratio=float(ratio_raw),
                    audience_watch_ratio=float(watch_raw),
                    relative_retention_performance=float(rel_raw) if rel_raw is not None else None,
                )
            )
        if not points:
            return None
        points.sort(key=lambda pt: pt.elapsed_ratio)
        return tuple(points)


# ---------------------------------------------------------------------------
# 3. Validated Record & No-Fake-CTR Sanitizer
# ---------------------------------------------------------------------------


def sanitize_thumbnail_ctr(
    video_format: VideoFormat,
    impressions: int | None,
    impressions_ctr: float | None,
) -> tuple[int | None, float | None]:
    """Enforce the strict No-Fake-CTR rule before constructing a `VideoAnalyticsRecord`.

    - Shorts (`video_format == 'short'`) NEVER carry thumbnail impressions or CTR (`(None, None)`).
    - Long-form videos keep `impressions_ctr` ONLY when `impressions > 0` AND YouTube explicitly supplied
      `videoThumbnailImpressionsClickRate`; missing CTR is NEVER synthesized as `0.0` or `views / impressions`.
    """
    if video_format == "short":
        return None, None
    if impressions is None:
        return None, None
    if impressions < 0:
        raise ValueError(f"impressions must be >= 0, got {impressions}")
    if impressions == 0 or impressions_ctr is None:
        return impressions, None
    if not 0.0 <= impressions_ctr <= 100.0:
        raise ValueError(f"impressions_ctr must be in [0.0, 100.0], got {impressions_ctr}")
    return impressions, float(impressions_ctr)


@dataclass(frozen=True)
class VideoAnalyticsRecord:
    """Immutable, job-linked YouTube Analytics snapshot for one `(tenant, video, period_start..period_end)`."""

    record_id: str
    tenant_id: uuid.UUID
    external_video_id: str
    publication_id: uuid.UUID | None
    job_id: uuid.UUID | None
    channel_profile_id: uuid.UUID | None
    video_format: VideoFormat
    period_start: date
    period_end: date
    retrieved_at: datetime
    views: int
    watch_time_minutes: float
    avg_view_duration_seconds: float
    avg_view_percentage: float | None = None
    subscribers_gained: int = 0
    subscribers_lost: int = 0
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    impressions: int | None = None
    impressions_ctr: float | None = None
    retention_curve: tuple[RetentionPoint, ...] | None = None
    schema_version: str = SCHEMA_VERSION
    metric_definitions: dict[str, dict[str, str]] = field(default_factory=metric_definitions_snapshot)

    def __post_init__(self) -> None:
        if not self.record_id.strip():
            raise ValueError("record_id must not be empty")
        if not self.external_video_id.strip():
            raise ValueError("external_video_id must not be empty")
        if self.video_format not in ("short", "long_form"):
            raise ValueError(f"video_format must be 'short' or 'long_form', got {self.video_format!r}")
        if self.period_start > self.period_end:
            raise ValueError("period_start must be <= period_end")
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        object.__setattr__(self, "retrieved_at", self.retrieved_at.astimezone(UTC))

        if self.views < 0:
            raise ValueError("views must be >= 0")
        if self.watch_time_minutes < 0.0:
            raise ValueError("watch_time_minutes must be >= 0.0")
        if self.avg_view_duration_seconds < 0.0:
            raise ValueError("avg_view_duration_seconds must be >= 0.0")
        if self.avg_view_percentage is not None and self.avg_view_percentage < 0.0:
            raise ValueError("avg_view_percentage must be >= 0.0")
        if self.subscribers_gained < 0 or self.subscribers_lost < 0:
            raise ValueError("subscriber counts must be >= 0")
        for opt_name in ("likes", "comments", "shares", "impressions"):
            opt_val = getattr(self, opt_name)
            if opt_val is not None and opt_val < 0:
                raise ValueError(f"{opt_name} must be >= 0 when present")

        if self.video_format == "short" and self.impressions_ctr is not None:
            raise ValueError("short videos must not carry thumbnail impressions_ctr")
        if self.impressions_ctr is not None and (self.impressions is None or self.impressions <= 0):
            raise ValueError("impressions_ctr requires positive impressions (> 0)")
        if self.impressions_ctr is not None and not 0.0 <= self.impressions_ctr <= 100.0:
            raise ValueError(f"impressions_ctr must be in [0.0, 100.0], got {self.impressions_ctr}")

        if self.retention_curve is not None:
            object.__setattr__(self, "retention_curve", tuple(self.retention_curve))
        if not self.metric_definitions:
            raise ValueError("metric_definitions must not be empty")


# ---------------------------------------------------------------------------
# 4. Idempotent SQLite Store, Tenant Orchestrator & Separated Summaries
# ---------------------------------------------------------------------------

_DDL = """
CREATE TABLE IF NOT EXISTS youtube_video_analytics (
    record_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    external_video_id TEXT NOT NULL,
    publication_id TEXT,
    job_id TEXT,
    channel_profile_id TEXT,
    video_format TEXT NOT NULL CHECK (video_format IN ('short', 'long_form')),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    views INTEGER NOT NULL CHECK (views >= 0),
    watch_time_minutes REAL NOT NULL CHECK (watch_time_minutes >= 0),
    avg_view_duration_seconds REAL NOT NULL CHECK (avg_view_duration_seconds >= 0),
    avg_view_percentage REAL,
    subscribers_gained INTEGER NOT NULL CHECK (subscribers_gained >= 0),
    subscribers_lost INTEGER NOT NULL CHECK (subscribers_lost >= 0),
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    impressions INTEGER CHECK (impressions IS NULL OR impressions >= 0),
    impressions_ctr REAL CHECK (
        impressions_ctr IS NULL
        OR (video_format = 'long_form' AND impressions > 0 AND impressions_ctr >= 0.0 AND impressions_ctr <= 100.0)
    ),
    retention_curve_json TEXT,
    schema_version TEXT NOT NULL,
    metric_definitions_json TEXT NOT NULL,
    UNIQUE (tenant_id, external_video_id, period_start, period_end)
);
CREATE INDEX IF NOT EXISTS ix_yt_analytics_tenant_job
    ON youtube_video_analytics (tenant_id, job_id);
CREATE INDEX IF NOT EXISTS ix_yt_analytics_tenant_format
    ON youtube_video_analytics (tenant_id, video_format);
"""


def _row_to_record(row: sqlite3.Row) -> VideoAnalyticsRecord:
    retention_raw = row["retention_curve_json"]
    retention: tuple[RetentionPoint, ...] | None = None
    if retention_raw is not None:
        parsed_pts = json.loads(retention_raw)
        retention = tuple(
            RetentionPoint(
                elapsed_ratio=float(pt["elapsed_ratio"]),
                audience_watch_ratio=float(pt["audience_watch_ratio"]),
                relative_retention_performance=(
                    float(pt["relative_retention_performance"])
                    if pt.get("relative_retention_performance") is not None
                    else None
                ),
            )
            for pt in parsed_pts
        )
    return VideoAnalyticsRecord(
        record_id=row["record_id"],
        tenant_id=uuid.UUID(row["tenant_id"]),
        external_video_id=row["external_video_id"],
        publication_id=uuid.UUID(row["publication_id"]) if row["publication_id"] else None,
        job_id=uuid.UUID(row["job_id"]) if row["job_id"] else None,
        channel_profile_id=uuid.UUID(row["channel_profile_id"]) if row["channel_profile_id"] else None,
        video_format=row["video_format"],
        period_start=date.fromisoformat(row["period_start"]),
        period_end=date.fromisoformat(row["period_end"]),
        retrieved_at=datetime.fromisoformat(row["retrieved_at"]),
        views=int(row["views"]),
        watch_time_minutes=float(row["watch_time_minutes"]),
        avg_view_duration_seconds=float(row["avg_view_duration_seconds"]),
        avg_view_percentage=float(row["avg_view_percentage"]) if row["avg_view_percentage"] is not None else None,
        subscribers_gained=int(row["subscribers_gained"]),
        subscribers_lost=int(row["subscribers_lost"]),
        likes=int(row["likes"]) if row["likes"] is not None else None,
        comments=int(row["comments"]) if row["comments"] is not None else None,
        shares=int(row["shares"]) if row["shares"] is not None else None,
        impressions=int(row["impressions"]) if row["impressions"] is not None else None,
        impressions_ctr=float(row["impressions_ctr"]) if row["impressions_ctr"] is not None else None,
        retention_curve=retention,
        schema_version=row["schema_version"],
        metric_definitions=json.loads(row["metric_definitions_json"]),
    )


class YouTubeAnalyticsStore:
    """Tenant-isolated SQLite store for job-linked YouTube Analytics snapshots."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_DDL)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert(self, record: VideoAnalyticsRecord) -> VideoAnalyticsRecord:
        """Insert or update `(tenant_id, external_video_id, period_start, period_end)` preserving `record_id`."""
        retention_json = (
            json.dumps([pt.to_dict() for pt in record.retention_curve], separators=(",", ":"))
            if record.retention_curve is not None
            else None
        )
        defs_json = json.dumps(record.metric_definitions, sort_keys=True, separators=(",", ":"))

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO youtube_video_analytics (
                    record_id, tenant_id, external_video_id, publication_id, job_id, channel_profile_id,
                    video_format, period_start, period_end, retrieved_at, views, watch_time_minutes,
                    avg_view_duration_seconds, avg_view_percentage, subscribers_gained, subscribers_lost,
                    likes, comments, shares, impressions, impressions_ctr, retention_curve_json,
                    schema_version, metric_definitions_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, external_video_id, period_start, period_end) DO UPDATE SET
                    publication_id = excluded.publication_id,
                    job_id = excluded.job_id,
                    channel_profile_id = excluded.channel_profile_id,
                    video_format = excluded.video_format,
                    retrieved_at = excluded.retrieved_at,
                    views = excluded.views,
                    watch_time_minutes = excluded.watch_time_minutes,
                    avg_view_duration_seconds = excluded.avg_view_duration_seconds,
                    avg_view_percentage = excluded.avg_view_percentage,
                    subscribers_gained = excluded.subscribers_gained,
                    subscribers_lost = excluded.subscribers_lost,
                    likes = excluded.likes,
                    comments = excluded.comments,
                    shares = excluded.shares,
                    impressions = excluded.impressions,
                    impressions_ctr = excluded.impressions_ctr,
                    retention_curve_json = excluded.retention_curve_json,
                    schema_version = excluded.schema_version,
                    metric_definitions_json = excluded.metric_definitions_json
                """,
                (
                    record.record_id,
                    str(record.tenant_id),
                    record.external_video_id,
                    str(record.publication_id) if record.publication_id else None,
                    str(record.job_id) if record.job_id else None,
                    str(record.channel_profile_id) if record.channel_profile_id else None,
                    record.video_format,
                    record.period_start.isoformat(),
                    record.period_end.isoformat(),
                    record.retrieved_at.isoformat(),
                    record.views,
                    record.watch_time_minutes,
                    record.avg_view_duration_seconds,
                    record.avg_view_percentage,
                    record.subscribers_gained,
                    record.subscribers_lost,
                    record.likes,
                    record.comments,
                    record.shares,
                    record.impressions,
                    record.impressions_ctr,
                    retention_json,
                    record.schema_version,
                    defs_json,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM youtube_video_analytics
                WHERE tenant_id = ? AND external_video_id = ? AND period_start = ? AND period_end = ?
                """,
                (
                    str(record.tenant_id),
                    record.external_video_id,
                    record.period_start.isoformat(),
                    record.period_end.isoformat(),
                ),
            ).fetchone()
        if row is None:
            raise RuntimeError("Upserted analytics row missing immediately after commit")
        return _row_to_record(row)

    def get_for_video(
        self,
        tenant_id: uuid.UUID,
        external_video_id: str,
        *,
        period_start: date,
        period_end: date,
    ) -> VideoAnalyticsRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM youtube_video_analytics
                WHERE tenant_id = ? AND external_video_id = ? AND period_start = ? AND period_end = ?
                """,
                (str(tenant_id), external_video_id, period_start.isoformat(), period_end.isoformat()),
            ).fetchone()
        return _row_to_record(row) if row is not None else None

    def list_for_job(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> list[VideoAnalyticsRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM youtube_video_analytics
                WHERE tenant_id = ? AND job_id = ?
                ORDER BY period_start ASC, period_end ASC, external_video_id ASC
                """,
                (str(tenant_id), str(job_id)),
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def list_for_tenant(
        self,
        tenant_id: uuid.UUID,
        *,
        video_format: VideoFormat | None = None,
    ) -> list[VideoAnalyticsRecord]:
        with self._connect() as conn:
            if video_format is None:
                rows = conn.execute(
                    """
                    SELECT * FROM youtube_video_analytics
                    WHERE tenant_id = ?
                    ORDER BY period_start ASC, period_end ASC, external_video_id ASC
                    """,
                    (str(tenant_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM youtube_video_analytics
                    WHERE tenant_id = ? AND video_format = ?
                    ORDER BY period_start ASC, period_end ASC, external_video_id ASC
                    """,
                    (str(tenant_id), video_format),
                ).fetchall()
        return [_row_to_record(r) for r in rows]


def ingest_for_tenant(
    session: Session,
    *,
    store: YouTubeAnalyticsStore,
    client: YouTubeAnalyticsClient,
    tenant_id: uuid.UUID,
    period_start: date,
    period_end: date,
    publication_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    retrieved_at: datetime | None = None,
) -> list[VideoAnalyticsRecord]:
    """Resolve production targets for `tenant_id`, fetch YouTube Analytics v2 reports, and upsert idempotently."""
    if period_start > period_end:
        raise ValueError("period_start must be <= period_end")
    ts = retrieved_at if retrieved_at is not None else datetime.now(UTC)
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("retrieved_at must be timezone-aware")

    targets = resolve_publication_targets(
        session,
        tenant_id=tenant_id,
        publication_id=publication_id,
        job_id=job_id,
    )
    stored: list[VideoAnalyticsRecord] = []
    for target in targets:
        raw = client.fetch_video_metrics(
            target.external_video_id,
            period_start=period_start,
            period_end=period_end,
            channel_id=target.youtube_channel_id,
            include_impressions=(target.video_format == "long_form"),
        )
        retention = client.fetch_retention_curve(
            target.external_video_id,
            period_start=period_start,
            period_end=period_end,
            channel_id=target.youtube_channel_id,
        )
        impressions, impressions_ctr = sanitize_thumbnail_ctr(
            target.video_format,
            raw.impressions,
            raw.impressions_ctr,
        )
        candidate = VideoAnalyticsRecord(
            record_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            external_video_id=target.external_video_id,
            publication_id=target.publication_id,
            job_id=target.job_id,
            channel_profile_id=target.channel_profile_id,
            video_format=target.video_format,
            period_start=period_start,
            period_end=period_end,
            retrieved_at=ts,
            views=raw.views,
            watch_time_minutes=raw.watch_time_minutes,
            avg_view_duration_seconds=raw.avg_view_duration_seconds,
            avg_view_percentage=raw.avg_view_percentage,
            subscribers_gained=raw.subscribers_gained,
            subscribers_lost=raw.subscribers_lost,
            likes=raw.likes,
            comments=raw.comments,
            shares=raw.shares,
            impressions=impressions,
            impressions_ctr=impressions_ctr,
            retention_curve=retention,
        )
        stored.append(store.upsert(candidate))
    return stored


@dataclass(frozen=True, slots=True)
class FormatAnalyticsBucket:
    """Aggregated analytics for a single `VideoFormat` (`'short'` OR `'long_form'`, never blended)."""

    video_format: VideoFormat
    video_count: int
    total_views: int
    total_watch_time_minutes: float
    weighted_avg_view_duration_seconds: float
    total_subscribers_gained: int
    total_subscribers_lost: int
    net_subscribers_gained: int
    videos_with_retention: int
    total_impressions: int | None
    weighted_impressions_ctr: float | None


@dataclass(frozen=True, slots=True)
class SeparatedAnalyticsReport:
    """Tenant analytics report keeping `shorts` and `long_form` strictly separated."""

    tenant_id: uuid.UUID
    shorts: FormatAnalyticsBucket
    long_form: FormatAnalyticsBucket


def _build_format_bucket(
    video_format: VideoFormat,
    records: Sequence[VideoAnalyticsRecord],
) -> FormatAnalyticsBucket:
    total_views = sum(r.views for r in records)
    total_watch = round(sum(r.watch_time_minutes for r in records), 4)
    weighted_avd = (
        round(sum(r.views * r.avg_view_duration_seconds for r in records) / total_views, 4) if total_views > 0 else 0.0
    )
    subs_gained = sum(r.subscribers_gained for r in records)
    subs_lost = sum(r.subscribers_lost for r in records)
    with_retention = sum(1 for r in records if r.retention_curve)

    if video_format == "short":
        return FormatAnalyticsBucket(
            video_format="short",
            video_count=len(records),
            total_views=total_views,
            total_watch_time_minutes=total_watch,
            weighted_avg_view_duration_seconds=weighted_avd,
            total_subscribers_gained=subs_gained,
            total_subscribers_lost=subs_lost,
            net_subscribers_gained=subs_gained - subs_lost,
            videos_with_retention=with_retention,
            total_impressions=None,
            weighted_impressions_ctr=None,
        )

    imp_records = [r for r in records if r.impressions is not None]
    total_impressions = sum(r.impressions for r in imp_records if r.impressions is not None) if imp_records else None

    ctr_records = [
        r for r in records if r.impressions is not None and r.impressions > 0 and r.impressions_ctr is not None
    ]
    weighted_ctr: float | None = None
    if ctr_records:
        imp_weight = sum(r.impressions for r in ctr_records if r.impressions is not None)
        if imp_weight > 0:
            weighted_ctr = round(
                sum((r.impressions or 0) * (r.impressions_ctr or 0.0) for r in ctr_records) / imp_weight,
                4,
            )

    return FormatAnalyticsBucket(
        video_format="long_form",
        video_count=len(records),
        total_views=total_views,
        total_watch_time_minutes=total_watch,
        weighted_avg_view_duration_seconds=weighted_avd,
        total_subscribers_gained=subs_gained,
        total_subscribers_lost=subs_lost,
        net_subscribers_gained=subs_gained - subs_lost,
        videos_with_retention=with_retention,
        total_impressions=total_impressions,
        weighted_impressions_ctr=weighted_ctr,
    )


def summarize_analytics(
    records: Sequence[VideoAnalyticsRecord],
    *,
    tenant_id: uuid.UUID,
) -> SeparatedAnalyticsReport:
    """Summarize `records` for `tenant_id` into strictly separated `shorts` and `long_form` buckets."""
    for rec in records:
        if rec.tenant_id != tenant_id:
            raise ValueError(f"Record {rec.record_id} belongs to a different tenant_id")

    shorts = [r for r in records if r.video_format == "short"]
    long_form = [r for r in records if r.video_format == "long_form"]
    return SeparatedAnalyticsReport(
        tenant_id=tenant_id,
        shorts=_build_format_bucket("short", shorts),
        long_form=_build_format_bucket("long_form", long_form),
    )


# ---------------------------------------------------------------------------
# 5. Serialization & Postgres-Backed Service Layer (HTTP / GraphQL / MCP / CLI)
# ---------------------------------------------------------------------------


def record_to_dict(record: VideoAnalyticsRecord) -> dict[str, Any]:
    """Serialize a `VideoAnalyticsRecord` into the canonical JSON API shape."""
    return {
        "record_id": record.record_id,
        "tenant_id": str(record.tenant_id),
        "external_video_id": record.external_video_id,
        "publication_id": str(record.publication_id) if record.publication_id is not None else None,
        "job_id": str(record.job_id) if record.job_id is not None else None,
        "channel_profile_id": str(record.channel_profile_id) if record.channel_profile_id is not None else None,
        "video_format": record.video_format,
        "period_start": record.period_start.isoformat(),
        "period_end": record.period_end.isoformat(),
        "retrieved_at": record.retrieved_at.astimezone(UTC).isoformat(),
        "views": record.views,
        "watch_time_minutes": record.watch_time_minutes,
        "avg_view_duration_seconds": record.avg_view_duration_seconds,
        "avg_view_percentage": record.avg_view_percentage,
        "subscribers_gained": record.subscribers_gained,
        "subscribers_lost": record.subscribers_lost,
        "net_subscribers_gained": record.subscribers_gained - record.subscribers_lost,
        "likes": record.likes,
        "comments": record.comments,
        "shares": record.shares,
        "impressions": record.impressions,
        "impressions_ctr": record.impressions_ctr,
        "retention_available": bool(record.retention_curve),
        "retention_curve": [pt.to_dict() for pt in record.retention_curve]
        if record.retention_curve is not None
        else None,
        "schema_version": record.schema_version,
        "metric_definitions": dict(record.metric_definitions),
    }


def bucket_to_dict(bucket: FormatAnalyticsBucket) -> dict[str, Any]:
    """Serialize one `FormatAnalyticsBucket` (`short` or `long_form`)."""
    return {
        "video_format": bucket.video_format,
        "video_count": bucket.video_count,
        "total_views": bucket.total_views,
        "total_watch_time_minutes": bucket.total_watch_time_minutes,
        "weighted_avg_view_duration_seconds": bucket.weighted_avg_view_duration_seconds,
        "total_subscribers_gained": bucket.total_subscribers_gained,
        "total_subscribers_lost": bucket.total_subscribers_lost,
        "net_subscribers_gained": bucket.net_subscribers_gained,
        "videos_with_retention": bucket.videos_with_retention,
        "total_impressions": bucket.total_impressions,
        "weighted_impressions_ctr": bucket.weighted_impressions_ctr,
    }


def report_to_dict(report: SeparatedAnalyticsReport) -> dict[str, Any]:
    """Serialize a `SeparatedAnalyticsReport` with strictly separated `shorts` and `long_form` buckets."""
    return {
        "tenant_id": str(report.tenant_id),
        "shorts": bucket_to_dict(report.shorts),
        "long_form": bucket_to_dict(report.long_form),
        "schema_version": SCHEMA_VERSION,
        "metric_definitions": metric_definitions_snapshot(),
    }


def _orm_to_record(row: YouTubeVideoAnalytics) -> VideoAnalyticsRecord:
    retention: tuple[RetentionPoint, ...] | None = None
    if row.retention_curve is not None:
        retention = tuple(
            RetentionPoint(
                elapsed_ratio=float(pt["elapsed_ratio"]),
                audience_watch_ratio=float(pt["audience_watch_ratio"]),
                relative_retention_performance=(
                    float(pt["relative_retention_performance"])
                    if pt.get("relative_retention_performance") is not None
                    else None
                ),
            )
            for pt in row.retention_curve
        )
    retrieved = row.retrieved_at
    if retrieved.tzinfo is None:
        retrieved = retrieved.replace(tzinfo=UTC)
    return VideoAnalyticsRecord(
        record_id=str(row.id),
        tenant_id=row.tenant_id,
        external_video_id=row.external_video_id,
        publication_id=row.publication_id,
        job_id=row.job_id,
        channel_profile_id=row.channel_profile_id,
        video_format=row.video_format,  # type: ignore[arg-type]
        period_start=row.period_start,
        period_end=row.period_end,
        retrieved_at=retrieved,
        views=int(row.views),
        watch_time_minutes=float(row.watch_time_minutes),
        avg_view_duration_seconds=float(row.avg_view_duration_seconds),
        avg_view_percentage=float(row.avg_view_percentage) if row.avg_view_percentage is not None else None,
        subscribers_gained=int(row.subscribers_gained),
        subscribers_lost=int(row.subscribers_lost),
        likes=int(row.likes) if row.likes is not None else None,
        comments=int(row.comments) if row.comments is not None else None,
        shares=int(row.shares) if row.shares is not None else None,
        impressions=int(row.impressions) if row.impressions is not None else None,
        impressions_ctr=float(row.impressions_ctr) if row.impressions_ctr is not None else None,
        retention_curve=retention,
        schema_version=row.schema_version,
        metric_definitions=dict(row.metric_definitions),
    )


def upsert_db_record(db: Session, record: VideoAnalyticsRecord) -> VideoAnalyticsRecord:
    """Idempotently upsert `record` by `(tenant_id, external_video_id, period_start, period_end)` preserving `id`."""
    impressions, impressions_ctr = sanitize_thumbnail_ctr(
        record.video_format,
        record.impressions,
        record.impressions_ctr,
    )
    retention_payload = [pt.to_dict() for pt in record.retention_curve] if record.retention_curve is not None else None
    now = utcnow()
    existing = db.execute(
        select(YouTubeVideoAnalytics).where(
            YouTubeVideoAnalytics.tenant_id == record.tenant_id,
            YouTubeVideoAnalytics.external_video_id == record.external_video_id,
            YouTubeVideoAnalytics.period_start == record.period_start,
            YouTubeVideoAnalytics.period_end == record.period_end,
        )
    ).scalar_one_or_none()

    if existing is None:
        row = YouTubeVideoAnalytics(
            id=uuid.UUID(record.record_id),
            tenant_id=record.tenant_id,
            external_video_id=record.external_video_id,
            publication_id=record.publication_id,
            job_id=record.job_id,
            channel_profile_id=record.channel_profile_id,
            video_format=record.video_format,
            period_start=record.period_start,
            period_end=record.period_end,
            retrieved_at=record.retrieved_at.astimezone(UTC),
            views=record.views,
            watch_time_minutes=record.watch_time_minutes,
            avg_view_duration_seconds=record.avg_view_duration_seconds,
            avg_view_percentage=record.avg_view_percentage,
            subscribers_gained=record.subscribers_gained,
            subscribers_lost=record.subscribers_lost,
            likes=record.likes,
            comments=record.comments,
            shares=record.shares,
            impressions=impressions,
            impressions_ctr=impressions_ctr,
            retention_curve=retention_payload,
            schema_version=record.schema_version,
            metric_definitions=dict(record.metric_definitions),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        return _orm_to_record(row)

    existing.publication_id = record.publication_id
    existing.job_id = record.job_id
    existing.channel_profile_id = record.channel_profile_id
    existing.video_format = record.video_format
    existing.retrieved_at = record.retrieved_at.astimezone(UTC)
    existing.views = record.views
    existing.watch_time_minutes = record.watch_time_minutes
    existing.avg_view_duration_seconds = record.avg_view_duration_seconds
    existing.avg_view_percentage = record.avg_view_percentage
    existing.subscribers_gained = record.subscribers_gained
    existing.subscribers_lost = record.subscribers_lost
    existing.likes = record.likes
    existing.comments = record.comments
    existing.shares = record.shares
    existing.impressions = impressions
    existing.impressions_ctr = impressions_ctr
    existing.retention_curve = retention_payload
    existing.schema_version = record.schema_version
    existing.metric_definitions = dict(record.metric_definitions)
    existing.updated_at = now
    db.flush()
    return _orm_to_record(existing)


def list_db_records(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    video_format: VideoFormat | None = None,
    job_id: uuid.UUID | None = None,
    publication_id: uuid.UUID | None = None,
    channel_profile_id: uuid.UUID | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    limit: int = 100,
) -> list[VideoAnalyticsRecord]:
    """List tenant-owned YouTube Analytics records with optional filters."""
    if video_format is not None and video_format not in ("short", "long_form"):
        raise ValueError(f"video_format must be 'short' or 'long_form', got {video_format!r}")
    if not 1 <= limit <= 500:
        raise ValueError(f"limit must be between 1 and 500, got {limit}")
    if period_start is not None and period_end is not None and period_start > period_end:
        raise ValueError("period_start must be <= period_end")
    stmt = select(YouTubeVideoAnalytics).where(YouTubeVideoAnalytics.tenant_id == tenant_id)
    if video_format is not None:
        stmt = stmt.where(YouTubeVideoAnalytics.video_format == video_format)
    if job_id is not None:
        stmt = stmt.where(YouTubeVideoAnalytics.job_id == job_id)
    if publication_id is not None:
        stmt = stmt.where(YouTubeVideoAnalytics.publication_id == publication_id)
    if channel_profile_id is not None:
        stmt = stmt.where(YouTubeVideoAnalytics.channel_profile_id == channel_profile_id)
    if period_start is not None:
        stmt = stmt.where(YouTubeVideoAnalytics.period_end >= period_start)
    if period_end is not None:
        stmt = stmt.where(YouTubeVideoAnalytics.period_start <= period_end)
    stmt = stmt.order_by(
        YouTubeVideoAnalytics.period_end.desc(),
        YouTubeVideoAnalytics.period_start.desc(),
        YouTubeVideoAnalytics.external_video_id.asc(),
    ).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_orm_to_record(r) for r in rows]


def get_db_record(db: Session, *, tenant_id: uuid.UUID, record_id: uuid.UUID) -> VideoAnalyticsRecord:
    """Fetch one tenant-owned YouTube Analytics record by ID, raising 404 on missing or cross-tenant."""
    row = db.execute(
        select(YouTubeVideoAnalytics).where(
            YouTubeVideoAnalytics.id == record_id,
            YouTubeVideoAnalytics.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise PublicationTargetNotFoundError(f"YouTube analytics record {record_id} not found")
    return _orm_to_record(row)


def list_db_records_for_job(db: Session, *, tenant_id: uuid.UUID, job_id: uuid.UUID) -> list[VideoAnalyticsRecord]:
    """Fetch all YouTube Analytics records linked to one tenant-owned production `Job` (404 cross-tenant)."""
    exists_job = db.execute(select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id)).scalar_one_or_none()
    if exists_job is None:
        raise PublicationTargetNotFoundError(f"Job {job_id} not found")
    return list_db_records(db, tenant_id=tenant_id, job_id=job_id, limit=500)


def _has_youtube_channel_credential(db: Session, tenant_id: uuid.UUID, channel_profile_id: uuid.UUID) -> bool:
    profile = db.execute(
        select(ChannelProfile).where(
            ChannelProfile.id == channel_profile_id,
            ChannelProfile.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    return bool(
        profile is not None
        and profile.credential_sealed
        and profile.credential_channel_id == profile.youtube_channel_id
    )


def _resolve_youtube_access_token(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    channel_profile_id: uuid.UUID,
    *,
    token_cache: dict[uuid.UUID, str],
    token_transport: httpx.BaseTransport | None = None,
) -> str:
    if channel_profile_id in token_cache:
        return token_cache[channel_profile_id]

    from video_studio import channels
    from video_studio.experiment_analytics_sync import (
        PlatformMetricsAuthError,
        PlatformNotConfiguredError,
        refresh_youtube_access_token,
    )
    from video_studio.tenant_secrets import SecretError

    profile = db.execute(
        select(ChannelProfile).where(
            ChannelProfile.id == channel_profile_id,
            ChannelProfile.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if profile is None or not profile.credential_sealed:
        raise YouTubeCredentialNotConfiguredError(
            "YouTube channel profile has no connected OAuth credential; bind it via `video-studio channels credential`"
        )
    try:
        authorized_user = channels.open_credential(settings.signing_secret, profile)
    except (channels.ChannelError, SecretError) as exc:
        raise YouTubeCredentialNotConfiguredError(str(exc)) from exc

    direct_token = authorized_user.get("access_token")
    if isinstance(direct_token, str) and direct_token.strip() and not authorized_user.get("force_refresh"):
        token = direct_token.strip()
    else:
        try:
            token = refresh_youtube_access_token(authorized_user, transport=token_transport)
        except PlatformNotConfiguredError as exc:
            raise YouTubeCredentialNotConfiguredError(str(exc)) from exc
        except PlatformMetricsAuthError as exc:
            raise YouTubeAnalyticsError(str(exc), status_code=401, reason="authError", retryable=False) from exc

    token_cache[channel_profile_id] = token
    return token


def _resolve_period_window(
    *,
    start_date: date | None,
    end_date: date | None,
    days: int = 28,
    now: datetime | None = None,
) -> tuple[date, date]:
    current = now or utcnow()
    end = end_date or current.date()
    start = start_date or (end - timedelta(days=days))
    if start > end:
        raise ValueError("start_date must be <= end_date")
    if (end - start).days > 3660:
        raise ValueError("date range cannot exceed 3660 days")
    return start, end


def ingest_for_tenant_db(
    db: Session,
    settings: Settings,
    *,
    tenant_id: uuid.UUID,
    start_date: date | None = None,
    end_date: date | None = None,
    days: int = 28,
    publication_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    channel_profile_id: uuid.UUID | None = None,
    include_retention: bool = True,
    approve_live_pull: bool = False,
    dry_run: bool = False,
    partial_ok: bool = True,
    client_factory: Callable[[str], YouTubeAnalyticsClient] | None = None,
    token_transport: httpx.BaseTransport | None = None,
    retrieved_at: datetime | None = None,
) -> dict[str, Any]:
    """Resolve YouTube publications for `tenant_id`, fetch YouTube Analytics v2 metrics, and upsert into Postgres."""
    ts = retrieved_at if retrieved_at is not None else utcnow()
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("retrieved_at must be timezone-aware")
    ts = ts.astimezone(UTC)

    period_start, period_end = _resolve_period_window(start_date=start_date, end_date=end_date, days=days, now=ts)
    targets = resolve_publication_targets(
        db,
        tenant_id=tenant_id,
        publication_id=publication_id,
        job_id=job_id,
        channel_profile_id=channel_profile_id,
    )

    preview_targets = [
        {
            "publication_id": str(t.publication_id),
            "job_id": str(t.job_id) if t.job_id is not None else None,
            "channel_profile_id": str(t.channel_profile_id),
            "youtube_channel_id": t.youtube_channel_id,
            "external_video_id": t.external_video_id,
            "video_format": t.video_format,
            "credential_configured": _has_youtube_channel_credential(db, tenant_id, t.channel_profile_id),
        }
        for t in targets
    ]
    if dry_run:
        empty_report = summarize_analytics([], tenant_id=tenant_id)
        return {
            "dry_run": True,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "retrieved_at": ts.isoformat(),
            "targeted_count": len(preview_targets),
            "ingested_count": 0,
            "failed_count": 0,
            "targets": preview_targets,
            "outcomes": [],
            "records": [],
            "summary": report_to_dict(empty_report),
            "schema_version": SCHEMA_VERSION,
            "metric_definitions": metric_definitions_snapshot(),
        }

    if not approve_live_pull:
        raise ValueError(
            "explicit approval required: set approve_live_pull=true (or dry_run=true to preview) "
            "before calling YouTube Analytics API v2"
        )

    make_client = client_factory or (lambda tok: YouTubeAnalyticsClient(tok))
    token_cache: dict[uuid.UUID, str] = {}
    stored_records: list[VideoAnalyticsRecord] = []
    outcomes: list[dict[str, Any]] = []
    failed_count = 0

    for target in targets:
        try:
            access_token = _resolve_youtube_access_token(
                db,
                settings,
                tenant_id,
                target.channel_profile_id,
                token_cache=token_cache,
                token_transport=token_transport,
            )
            yt_client = make_client(access_token)
            raw = yt_client.fetch_video_metrics(
                target.external_video_id,
                period_start=period_start,
                period_end=period_end,
                channel_id=target.youtube_channel_id,
                include_impressions=(target.video_format == "long_form"),
            )
            retention = (
                yt_client.fetch_retention_curve(
                    target.external_video_id,
                    period_start=period_start,
                    period_end=period_end,
                    channel_id=target.youtube_channel_id,
                )
                if include_retention
                else None
            )
            impressions, impressions_ctr = sanitize_thumbnail_ctr(
                target.video_format,
                raw.impressions,
                raw.impressions_ctr,
            )
            candidate = VideoAnalyticsRecord(
                record_id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                external_video_id=target.external_video_id,
                publication_id=target.publication_id,
                job_id=target.job_id,
                channel_profile_id=target.channel_profile_id,
                video_format=target.video_format,
                period_start=period_start,
                period_end=period_end,
                retrieved_at=ts,
                views=raw.views,
                watch_time_minutes=raw.watch_time_minutes,
                avg_view_duration_seconds=raw.avg_view_duration_seconds,
                avg_view_percentage=raw.avg_view_percentage,
                subscribers_gained=raw.subscribers_gained,
                subscribers_lost=raw.subscribers_lost,
                likes=raw.likes,
                comments=raw.comments,
                shares=raw.shares,
                impressions=impressions,
                impressions_ctr=impressions_ctr,
                retention_curve=retention,
            )
            saved = upsert_db_record(db, candidate)
            stored_records.append(saved)
            outcomes.append(
                {
                    "publication_id": str(target.publication_id),
                    "job_id": str(target.job_id) if target.job_id is not None else None,
                    "external_video_id": target.external_video_id,
                    "video_format": target.video_format,
                    "record_id": saved.record_id,
                    "ok": True,
                    "retention_available": bool(saved.retention_curve),
                    "error": None,
                }
            )
        except YouTubeAnalyticsError as exc:
            if not partial_ok:
                raise
            failed_count += 1
            outcomes.append(
                {
                    "publication_id": str(target.publication_id),
                    "job_id": str(target.job_id) if target.job_id is not None else None,
                    "external_video_id": target.external_video_id,
                    "video_format": target.video_format,
                    "record_id": None,
                    "ok": False,
                    "retention_available": False,
                    "error": _scrub_secrets(str(exc)),
                }
            )

    summary = summarize_analytics(stored_records, tenant_id=tenant_id)
    return {
        "dry_run": False,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "retrieved_at": ts.isoformat(),
        "targeted_count": len(targets),
        "ingested_count": len(stored_records),
        "failed_count": failed_count,
        "targets": [],
        "outcomes": outcomes,
        "records": [record_to_dict(r) for r in stored_records],
        "summary": report_to_dict(summary),
        "schema_version": SCHEMA_VERSION,
        "metric_definitions": metric_definitions_snapshot(),
    }
