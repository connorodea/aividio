"""Pull published post analytics from YouTube, TikTok, and Instagram into A/B experiments and stats.

Implements task 09-002:
- Multi-platform `PostMetricsProvider` clients (`YouTubePostMetricsClient`, `TikTokPostMetricsClient`,
  `InstagramPostMetricsClient`) guarded by `netguard.require_public_https`, strict host allowlists,
  `follow_redirects=False`, and full OAuth/token scrubbing on every error path.
- Durable SQLite WAL store (`ExperimentAnalyticsSyncStore`) where idempotent daily platform syncs
  (`source="auto_sync"`) coexist cleanly with user-recorded manual `Observation`s (`source="manual"`).
- Statistical A/B winner convergence (`summarize_experiment`) via `video_studio.experiments.summarize`
  plus unified multi-platform post + render stats rollups (`summarize_post_stats`) with honest CTR.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from video_studio import analytics, experiments
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.templates import TEMPLATES

PlatformId = Literal["youtube", "tiktok", "instagram"]
VALID_PLATFORMS: Final[tuple[PlatformId, ...]] = ("youtube", "tiktok", "instagram")

_BEARER_RE: Final[re.Pattern[str]] = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_SECRET_KV_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(access_token|refresh_token|api_key|client_secret|authorization)\b"
    r"(\s*[=:]\s*[\"']?)([A-Za-z0-9._~+/=-]{3,})([\"']?)"
)
_SAFE_EXTERNAL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SAFE_RESOURCE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def scrub_secrets(message: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Redact Bearer tokens, OAuth tokens, API keys, and caller-supplied secret values from `message`."""
    cleaned = str(message)
    for sec in extra_secrets:
        if isinstance(sec, str) and len(sec) >= 3:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1\2[REDACTED]\4", cleaned)
    return cleaned


class ExperimentSyncError(ValueError):
    """Validation or request error in experiment analytics sync (HTTP 422 by default)."""

    status_code: int = 422

    def __init__(self, message: str, *, extra_secrets: Iterable[str] = ()) -> None:
        sanitized = scrub_secrets(message, extra_secrets=extra_secrets)
        super().__init__(sanitized)
        self.status_code = type(self).status_code


class ExperimentSyncNotFoundError(ExperimentSyncError):
    """Raised with status 404 when an experiment or publication is missing or belongs to another tenant."""

    status_code: int = 404

    def __init__(self, message: str = "experiment or publication not found") -> None:
        super().__init__(message)
        self.status_code = 404


class PlatformMetricsAuthError(ExperimentSyncError):
    """Raised with status 502 when an upstream platform metrics API rejects credentials or fails."""

    status_code: int = 502

    def __init__(self, message: str, *, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__(message, extra_secrets=extra_secrets)
        self.status_code = 502


class PlatformNotConfiguredError(ExperimentSyncError):
    """Raised with status 501 when credentials for a platform metrics provider are not configured."""

    status_code: int = 501

    def __init__(self, message: str = "platform analytics credentials are not configured") -> None:
        super().__init__(message)
        self.status_code = 501


# --- Validation Helpers --------------------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not tenant_id or len(tenant_id) > 128:
        raise ExperimentSyncError("invalid tenant_id")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in tenant_id):
        raise ExperimentSyncError("invalid tenant_id")
    if "/" in tenant_id or "\\" in tenant_id or ".." in tenant_id or "\x00" in tenant_id:
        raise ExperimentSyncError("invalid tenant_id")
    return tenant_id


def _validate_resource_id(value: str, *, field_name: str, not_found_on_bad: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "/" in value
        or "\\" in value
        or ".." in value
        or "\x00" in value
        or not _SAFE_RESOURCE_ID_RE.match(value)
    ):
        if not_found_on_bad:
            raise ExperimentSyncNotFoundError()
        raise ExperimentSyncError(f"invalid {field_name}")
    return value


def _validate_external_post_id(external_post_id: str) -> str:
    if not isinstance(external_post_id, str) or not _SAFE_EXTERNAL_ID_RE.match(external_post_id):
        raise ExperimentSyncError("invalid external_post_id")
    return external_post_id


def _validate_platform(platform: str) -> PlatformId:
    if platform not in VALID_PLATFORMS:
        raise ExperimentSyncError(f"unsupported platform; expected one of {', '.join(VALID_PLATFORMS)}")
    return platform  # type: ignore[return-value]


def _validate_non_neg_int(val: Any, *, field_name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ExperimentSyncError(f"{field_name} must be a non-negative integer")
    return val


def _validate_non_neg_float(val: Any, *, field_name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, int | float) or not math.isfinite(val) or float(val) < 0.0:
        raise ExperimentSyncError(f"{field_name} must be a finite non-negative number")
    return float(val)


def _validate_date_range(start_date: date, end_date: date) -> None:
    if not isinstance(start_date, date) or isinstance(start_date, datetime):
        raise ExperimentSyncError("start_date must be a date")
    if not isinstance(end_date, date) or isinstance(end_date, datetime):
        raise ExperimentSyncError("end_date must be a date")
    if start_date > end_date:
        raise ExperimentSyncError("start_date must be <= end_date")


def _extract_secret_values(credentials: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(credentials, Mapping):
        return []
    out: list[str] = []
    for v in credentials.values():
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
    return out


def _require_access_token(platform: PlatformId, credentials: Mapping[str, Any] | None) -> str:
    if not isinstance(credentials, Mapping):
        raise PlatformNotConfiguredError(f"{platform} analytics credentials are not configured")
    for key in ("access_token", "bearer_token", "token"):
        raw = credentials.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    raise PlatformNotConfiguredError(f"{platform} access token is not configured")


# --- Domain Models & Provider Protocol -----------------------------------------------------------------------


@dataclass(frozen=True)
class DailyPostMetrics:
    """Normalized daily metrics for a single published post on YouTube, TikTok, or Instagram."""

    metric_date: date
    views: int
    watch_seconds: float
    likes: int
    comments: int = 0
    shares: int = 0
    impressions: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.metric_date, date) or isinstance(self.metric_date, datetime):
            raise ExperimentSyncError("metric_date must be a date instance")
        _validate_non_neg_int(self.views, field_name="views")
        object.__setattr__(
            self, "watch_seconds", _validate_non_neg_float(self.watch_seconds, field_name="watch_seconds")
        )
        _validate_non_neg_int(self.likes, field_name="likes")
        _validate_non_neg_int(self.comments, field_name="comments")
        _validate_non_neg_int(self.shares, field_name="shares")
        if self.impressions is not None:
            _validate_non_neg_int(self.impressions, field_name="impressions")

    @property
    def ctr(self) -> float | None:
        """Honest CTR: computed ONLY when real `impressions` was reported and > 0; never fabricated."""
        if self.impressions is None or self.impressions <= 0:
            return None
        return self.views / self.impressions

    @property
    def avg_watch_s(self) -> float | None:
        return self.watch_seconds / self.views if self.views > 0 else None

    @property
    def engagement_rate(self) -> float | None:
        return (self.likes + self.comments + self.shares) / self.views if self.views > 0 else None


@dataclass(frozen=True)
class ExperimentRecord:
    experiment_id: str
    tenant_id: str
    name: str
    variants: tuple[experiments.Variant, ...]
    created_at: str


@dataclass(frozen=True)
class PublicationBinding:
    publication_id: str
    tenant_id: str
    platform: PlatformId
    external_post_id: str
    experiment_id: str | None = None
    variant_key: str | None = None
    job_id: str | None = None
    title: str = ""
    published_at: str | None = None
    last_synced_at: str | None = None
    last_sync_error: str | None = None


@dataclass(frozen=True)
class SyncPostOutcome:
    publication_id: str
    ok: bool
    synced_days: int
    error: str | None = None


@runtime_checkable
class PostMetricsProvider(Protocol):
    platform: PlatformId

    def fetch_daily_metrics(
        self,
        external_post_id: str,
        *,
        start_date: date,
        end_date: date,
        credentials: Mapping[str, Any] | None = None,
    ) -> list[DailyPostMetrics]: ...


# --- Guarded HTTP Helper & Multi-Platform Clients ------------------------------------------------------------


def _guarded_http_request(
    *,
    method: str,
    url: str,
    allowed_hosts: frozenset[str],
    headers: Mapping[str, str],
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 20.0,
    secrets: Iterable[str] = (),
) -> httpx.Response:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in allowed_hosts:
        raise ExperimentSyncError(
            f"refusing untrusted analytics endpoint host {host!r}",
            extra_secrets=secrets,
        )
    try:
        netguard.require_public_https(url)
    except ProviderError as exc:
        raise ExperimentSyncError(str(exc), extra_secrets=secrets) from exc

    try:
        with httpx.Client(
            transport=transport,
            follow_redirects=False,
            timeout=timeout_s,
        ) as client:
            resp = client.request(
                method,
                url,
                headers=dict(headers),
                params=dict(params) if params else None,
                json=dict(json_body) if json_body is not None else None,
            )
    except httpx.HTTPError as exc:
        raise PlatformMetricsAuthError(
            f"analytics transport failure: {exc}",
            extra_secrets=secrets,
        ) from exc

    if 300 <= resp.status_code < 400:
        raise PlatformMetricsAuthError(
            f"refusing HTTP {resp.status_code} redirect from analytics endpoint",
            extra_secrets=secrets,
        )
    return resp


class YouTubePostMetricsClient:
    """YouTube Analytics API v2 daily video metrics client with dynamic column mapping and SSRF guards."""

    platform: PlatformId = "youtube"
    ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({"youtubeanalytics.googleapis.com", "www.googleapis.com"})
    PRIMARY_METRICS: Final[str] = "views,estimatedMinutesWatched,likes,comments,shares,impressions"
    FALLBACK_METRICS: Final[str] = "views,estimatedMinutesWatched,likes,comments,shares"

    def __init__(
        self,
        *,
        base_url: str = "https://youtubeanalytics.googleapis.com/v2/reports",
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._base_url = base_url
        self._transport = transport
        self._timeout_s = timeout_s

    def fetch_daily_metrics(
        self,
        external_post_id: str,
        *,
        start_date: date,
        end_date: date,
        credentials: Mapping[str, Any] | None = None,
    ) -> list[DailyPostMetrics]:
        clean_id = _validate_external_post_id(external_post_id)
        _validate_date_range(start_date, end_date)
        secrets = _extract_secret_values(credentials)
        token = _require_access_token("youtube", credentials)

        channel_ids = (
            str(credentials["channel_id_filter"])
            if isinstance(credentials, Mapping) and credentials.get("channel_id_filter")
            else "channel==MINE"
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        base_params = {
            "ids": channel_ids,
            "startDate": start_date.isoformat(),
            "endDate": end_date.isoformat(),
            "dimensions": "day",
            "filters": f"video=={clean_id}",
        }

        resp = _guarded_http_request(
            method="GET",
            url=self._base_url,
            allowed_hosts=self.ALLOWED_HOSTS,
            headers=headers,
            params={**base_params, "metrics": self.PRIMARY_METRICS},
            transport=self._transport,
            timeout_s=self._timeout_s,
            secrets=secrets,
        )
        if resp.status_code == 400:
            # Retry without thumbnail impressions when the YouTube report rejects that metric combination.
            resp = _guarded_http_request(
                method="GET",
                url=self._base_url,
                allowed_hosts=self.ALLOWED_HOSTS,
                headers=headers,
                params={**base_params, "metrics": self.FALLBACK_METRICS},
                transport=self._transport,
                timeout_s=self._timeout_s,
                secrets=secrets,
            )

        if resp.status_code != 200:
            snippet = resp.text[:300]
            raise PlatformMetricsAuthError(
                f"YouTube Analytics returned HTTP {resp.status_code}: {snippet}",
                extra_secrets=secrets,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise PlatformMetricsAuthError(
                "YouTube Analytics returned invalid JSON",
                extra_secrets=secrets,
            ) from exc

        col_headers = payload.get("columnHeaders") or []
        col_index: dict[str, int] = {}
        for idx, hdr in enumerate(col_headers):
            if isinstance(hdr, Mapping) and isinstance(hdr.get("name"), str):
                col_index[hdr["name"]] = idx

        raw_rows = payload.get("rows") or []
        if not raw_rows:
            return []
        if "day" not in col_index:
            raise PlatformMetricsAuthError(
                "YouTube Analytics response omitted required day column",
                extra_secrets=secrets,
            )

        results: list[DailyPostMetrics] = []
        for row in raw_rows:
            if not isinstance(row, list) or len(row) <= col_index["day"]:
                raise PlatformMetricsAuthError(
                    "YouTube Analytics returned malformed row",
                    extra_secrets=secrets,
                )

            def cell(name: str, default: Any = None, _r: list[Any] = row) -> Any:
                pos = col_index.get(name)
                if pos is None or pos >= len(_r):
                    return default
                return _r[pos]

            try:
                day_val = date.fromisoformat(str(cell("day"))[:10])
                views_val = int(cell("views", 0) or 0)
                if "estimatedMinutesWatched" in col_index and cell("estimatedMinutesWatched") is not None:
                    watch_s = float(cell("estimatedMinutesWatched")) * 60.0
                elif "watchSeconds" in col_index and cell("watchSeconds") is not None:
                    watch_s = float(cell("watchSeconds"))
                else:
                    watch_s = 0.0
                likes_val = int(cell("likes", 0) or 0)
                comments_val = int(cell("comments", 0) or 0)
                shares_val = int(cell("shares", 0) or 0)

                imp_raw = cell("impressions")
                if imp_raw is None:
                    imp_raw = cell("videoThumbnailImpressions")
                imp_val = int(imp_raw) if imp_raw is not None else None
            except (ValueError, TypeError) as exc:
                raise PlatformMetricsAuthError(
                    f"YouTube Analytics row parse error: {exc}",
                    extra_secrets=secrets,
                ) from exc

            if start_date <= day_val <= end_date:
                results.append(
                    DailyPostMetrics(
                        metric_date=day_val,
                        views=views_val,
                        watch_seconds=watch_s,
                        likes=likes_val,
                        comments=comments_val,
                        shares=shares_val,
                        impressions=imp_val,
                    )
                )

        results.sort(key=lambda m: m.metric_date)
        return results


class TikTokPostMetricsClient:
    """Normalized TikTok video analytics adapter over `open.tiktokapis.com`."""

    platform: PlatformId = "tiktok"
    ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({"open.tiktokapis.com"})

    def __init__(
        self,
        *,
        endpoint_url: str = "https://open.tiktokapis.com/v2/video/query/",
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._endpoint_url = endpoint_url
        self._transport = transport
        self._timeout_s = timeout_s

    def fetch_daily_metrics(
        self,
        external_post_id: str,
        *,
        start_date: date,
        end_date: date,
        credentials: Mapping[str, Any] | None = None,
    ) -> list[DailyPostMetrics]:
        clean_id = _validate_external_post_id(external_post_id)
        _validate_date_range(start_date, end_date)
        secrets = _extract_secret_values(credentials)
        token = _require_access_token("tiktok", credentials)

        resp = _guarded_http_request(
            method="POST",
            url=self._endpoint_url,
            allowed_hosts=self.ALLOWED_HOSTS,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            params={
                "fields": ("id,view_count,like_count,comment_count,share_count,total_time_watched,average_time_watched")
            },
            json_body={
                "filters": {"video_ids": [clean_id]},
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
            transport=self._transport,
            timeout_s=self._timeout_s,
            secrets=secrets,
        )

        if resp.status_code != 200:
            raise PlatformMetricsAuthError(
                f"TikTok Analytics returned HTTP {resp.status_code}: {resp.text[:300]}",
                extra_secrets=secrets,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise PlatformMetricsAuthError("TikTok Analytics returned invalid JSON", extra_secrets=secrets) from exc

        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, Mapping):
            return []

        results: list[DailyPostMetrics] = []
        daily_list = data.get("daily_metrics") or data.get("metrics")
        if isinstance(daily_list, list):
            for entry in daily_list:
                if not isinstance(entry, Mapping):
                    continue
                raw_date = entry.get("date") or entry.get("metric_date")
                if not raw_date:
                    continue
                day_val = date.fromisoformat(str(raw_date)[:10])
                if not (start_date <= day_val <= end_date):
                    continue
                views_val = int(entry.get("views", entry.get("view_count", 0)) or 0)
                if entry.get("watch_seconds") is not None:
                    watch_s = float(entry["watch_seconds"])
                elif entry.get("total_time_watched") is not None:
                    watch_s = float(entry["total_time_watched"])
                elif entry.get("average_time_watched") is not None:
                    watch_s = float(entry["average_time_watched"]) * views_val
                else:
                    watch_s = 0.0
                imp_raw = entry.get("impressions", entry.get("impression_count"))
                results.append(
                    DailyPostMetrics(
                        metric_date=day_val,
                        views=views_val,
                        watch_seconds=watch_s,
                        likes=int(entry.get("likes", entry.get("like_count", 0)) or 0),
                        comments=int(entry.get("comments", entry.get("comment_count", 0)) or 0),
                        shares=int(entry.get("shares", entry.get("share_count", 0)) or 0),
                        impressions=int(imp_raw) if imp_raw is not None else None,
                    )
                )
            results.sort(key=lambda m: m.metric_date)
            return results

        videos = data.get("videos")
        if isinstance(videos, list) and videos:
            v0 = videos[0]
            if isinstance(v0, Mapping):
                views_val = int(v0.get("view_count", v0.get("views", 0)) or 0)
                if v0.get("total_time_watched") is not None:
                    watch_s = float(v0["total_time_watched"])
                elif v0.get("average_time_watched") is not None:
                    watch_s = float(v0["average_time_watched"]) * views_val
                else:
                    watch_s = 0.0
                imp_raw = v0.get("impressions", v0.get("impression_count"))
                results.append(
                    DailyPostMetrics(
                        metric_date=end_date,
                        views=views_val,
                        watch_seconds=watch_s,
                        likes=int(v0.get("like_count", v0.get("likes", 0)) or 0),
                        comments=int(v0.get("comment_count", v0.get("comments", 0)) or 0),
                        shares=int(v0.get("share_count", v0.get("shares", 0)) or 0),
                        impressions=int(imp_raw) if imp_raw is not None else None,
                    )
                )
        return results


class InstagramPostMetricsClient:
    """Normalized Instagram Graph API Reels/media insights adapter over `graph.facebook.com`."""

    platform: PlatformId = "instagram"
    ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({"graph.facebook.com"})

    def __init__(
        self,
        *,
        base_url: str = "https://graph.facebook.com/v21.0",
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._timeout_s = timeout_s

    def fetch_daily_metrics(
        self,
        external_post_id: str,
        *,
        start_date: date,
        end_date: date,
        credentials: Mapping[str, Any] | None = None,
    ) -> list[DailyPostMetrics]:
        clean_id = _validate_external_post_id(external_post_id)
        _validate_date_range(start_date, end_date)
        secrets = _extract_secret_values(credentials)
        token = _require_access_token("instagram", credentials)

        url = f"{self._base_url}/{clean_id}/insights"
        resp = _guarded_http_request(
            method="GET",
            url=url,
            allowed_hosts=self.ALLOWED_HOSTS,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params={
                "metric": "views,likes,comments,shares,ig_reels_video_view_total_time,impressions",
                "since": start_date.isoformat(),
                "until": end_date.isoformat(),
            },
            transport=self._transport,
            timeout_s=self._timeout_s,
            secrets=secrets,
        )

        if resp.status_code != 200:
            raise PlatformMetricsAuthError(
                f"Instagram Insights returned HTTP {resp.status_code}: {resp.text[:300]}",
                extra_secrets=secrets,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise PlatformMetricsAuthError(
                "Instagram Insights returned invalid JSON",
                extra_secrets=secrets,
            ) from exc

        entries = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(entries, list):
            return []

        by_day: dict[date, dict[str, Any]] = {}
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            metric_name = str(item.get("name") or "")
            values = item.get("values")
            if not isinstance(values, list):
                continue
            for val_entry in values:
                if not isinstance(val_entry, Mapping):
                    continue
                end_time_raw = val_entry.get("end_time")
                day_val = date.fromisoformat(str(end_time_raw)[:10]) if end_time_raw else end_date
                if not (start_date <= day_val <= end_date):
                    continue
                bucket = by_day.setdefault(
                    day_val,
                    {
                        "views": 0,
                        "watch_seconds": 0.0,
                        "likes": 0,
                        "comments": 0,
                        "shares": 0,
                        "impressions": None,
                    },
                )
                raw_v = val_entry.get("value")
                if raw_v is None:
                    continue
                if metric_name in ("views", "plays"):
                    bucket["views"] = int(raw_v)
                elif metric_name == "ig_reels_video_view_total_time":
                    # Instagram Graph API reports total Reel watch time in milliseconds.
                    bucket["watch_seconds"] = float(raw_v) / 1000.0
                elif metric_name == "watch_seconds":
                    bucket["watch_seconds"] = float(raw_v)
                elif metric_name == "likes":
                    bucket["likes"] = int(raw_v)
                elif metric_name == "comments":
                    bucket["comments"] = int(raw_v)
                elif metric_name == "shares":
                    bucket["shares"] = int(raw_v)
                elif metric_name == "impressions":
                    bucket["impressions"] = int(raw_v)

        return [
            DailyPostMetrics(
                metric_date=d,
                views=vals["views"],
                watch_seconds=vals["watch_seconds"],
                likes=vals["likes"],
                comments=vals["comments"],
                shares=vals["shares"],
                impressions=vals["impressions"],
            )
            for d, vals in sorted(by_day.items())
        ]


# --- Durable SQLite WAL Experiment & Post Analytics Store ----------------------------------------------------


class ExperimentAnalyticsSyncStore:
    """Tenant-isolated SQLite WAL store unifying manual experiment observations and synced post metrics."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        providers: Mapping[PlatformId, PostMetricsProvider] | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._providers: dict[PlatformId, PostMetricsProvider] = (
            dict(providers)
            if providers is not None
            else {
                "youtube": YouTubePostMetricsClient(),
                "tiktok": TikTokPostMetricsClient(),
                "instagram": InstagramPostMetricsClient(),
            }
        )
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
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

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sync_experiments (
                    experiment_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    variants_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sync_experiments_tenant
                    ON sync_experiments (tenant_id);

                CREATE TABLE IF NOT EXISTS sync_publications (
                    publication_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    experiment_id TEXT,
                    variant_key TEXT,
                    platform TEXT NOT NULL,
                    external_post_id TEXT NOT NULL,
                    job_id TEXT,
                    title TEXT NOT NULL DEFAULT '',
                    published_at TEXT,
                    last_synced_at TEXT,
                    last_sync_error TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (experiment_id) REFERENCES sync_experiments (experiment_id)
                );
                CREATE INDEX IF NOT EXISTS idx_sync_publications_tenant_exp
                    ON sync_publications (tenant_id, experiment_id);

                CREATE TABLE IF NOT EXISTS sync_manual_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    variant_key TEXT NOT NULL,
                    impressions INTEGER NOT NULL,
                    views INTEGER NOT NULL,
                    watch_seconds REAL NOT NULL,
                    likes INTEGER NOT NULL,
                    source TEXT NOT NULL DEFAULT 'manual',
                    note TEXT NOT NULL DEFAULT '',
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY (experiment_id) REFERENCES sync_experiments (experiment_id)
                );
                CREATE INDEX IF NOT EXISTS idx_sync_manual_obs_tenant_exp
                    ON sync_manual_observations (tenant_id, experiment_id);

                CREATE TABLE IF NOT EXISTS sync_daily_post_metrics (
                    tenant_id TEXT NOT NULL,
                    publication_id TEXT NOT NULL,
                    metric_date TEXT NOT NULL,
                    views INTEGER NOT NULL,
                    watch_seconds REAL NOT NULL,
                    likes INTEGER NOT NULL,
                    comments INTEGER NOT NULL,
                    shares INTEGER NOT NULL,
                    impressions INTEGER,
                    source TEXT NOT NULL DEFAULT 'auto_sync',
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, publication_id, metric_date),
                    FOREIGN KEY (publication_id) REFERENCES sync_publications (publication_id)
                );
                CREATE INDEX IF NOT EXISTS idx_sync_daily_metrics_tenant_date
                    ON sync_daily_post_metrics (tenant_id, metric_date);
                """
            )

    def _fetch_owned_experiment(self, conn: sqlite3.Connection, tenant_id: str, experiment_id: str) -> ExperimentRecord:
        clean_id = _validate_resource_id(experiment_id, field_name="experiment_id", not_found_on_bad=True)
        row = conn.execute(
            "SELECT * FROM sync_experiments WHERE experiment_id = ?",
            (clean_id,),
        ).fetchone()
        if row is None or row["tenant_id"] != tenant_id:
            raise ExperimentSyncNotFoundError("experiment not found")
        raw_variants = json.loads(row["variants_json"])
        variants = tuple(experiments.Variant(key=v["key"], template=v["template"]) for v in raw_variants)
        return ExperimentRecord(
            experiment_id=row["experiment_id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            variants=variants,
            created_at=row["created_at"],
        )

    def _row_to_publication(self, row: sqlite3.Row) -> PublicationBinding:
        return PublicationBinding(
            publication_id=row["publication_id"],
            tenant_id=row["tenant_id"],
            platform=row["platform"],
            external_post_id=row["external_post_id"],
            experiment_id=row["experiment_id"],
            variant_key=row["variant_key"],
            job_id=row["job_id"],
            title=row["title"],
            published_at=row["published_at"],
            last_synced_at=row["last_synced_at"],
            last_sync_error=row["last_sync_error"],
        )

    def create_experiment(
        self,
        tenant_id: str,
        *,
        name: str,
        templates: list[str],
        valid_templates: Iterable[str] | None = None,
        experiment_id: str | None = None,
    ) -> ExperimentRecord:
        clean_tenant = _validate_tenant_id(tenant_id)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ExperimentSyncError("experiment name must be 1..120 non-blank characters")
        clean_name = name.strip()

        allowed = list(valid_templates) if valid_templates is not None else list(TEMPLATES.keys())
        try:
            planned = experiments.plan_variants(list(templates), allowed)
        except ValueError as exc:
            raise ExperimentSyncError(str(exc)) from exc

        exp_id = (
            _validate_resource_id(experiment_id, field_name="experiment_id")
            if experiment_id is not None
            else f"exp-{uuid.uuid4().hex[:12]}"
        )
        created_at = _utc_now_iso()
        variants_json = json.dumps([{"key": v.key, "template": v.template} for v in planned])

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT tenant_id FROM sync_experiments WHERE experiment_id = ?",
                (exp_id,),
            ).fetchone()
            if existing is not None:
                if existing["tenant_id"] != clean_tenant:
                    raise ExperimentSyncNotFoundError("experiment not found")
                raise ExperimentSyncError(f"experiment_id {exp_id!r} already exists")

            conn.execute(
                """
                INSERT INTO sync_experiments (experiment_id, tenant_id, name, variants_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (exp_id, clean_tenant, clean_name, variants_json, created_at),
            )

        return ExperimentRecord(
            experiment_id=exp_id,
            tenant_id=clean_tenant,
            name=clean_name,
            variants=tuple(planned),
            created_at=created_at,
        )

    def get_experiment(self, tenant_id: str, experiment_id: str) -> ExperimentRecord:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as conn:
            return self._fetch_owned_experiment(conn, clean_tenant, experiment_id)

    def bind_variant_publication(
        self,
        tenant_id: str,
        experiment_id: str,
        *,
        variant_key: str,
        publication_id: str,
        platform: PlatformId | str,
        external_post_id: str,
        job_id: str | None = None,
        title: str = "",
        published_at: str | None = None,
    ) -> PublicationBinding:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_pub_id = _validate_resource_id(publication_id, field_name="publication_id")
        clean_platform = _validate_platform(platform)
        clean_ext_id = _validate_external_post_id(external_post_id)

        with self._connect() as conn:
            exp = self._fetch_owned_experiment(conn, clean_tenant, experiment_id)
            valid_keys = {v.key for v in exp.variants}
            if variant_key not in valid_keys:
                raise ExperimentSyncError(
                    f"unknown variant_key {variant_key!r}; valid keys: {', '.join(sorted(valid_keys))}"
                )

            existing_pub = conn.execute(
                "SELECT * FROM sync_publications WHERE publication_id = ?",
                (clean_pub_id,),
            ).fetchone()
            if existing_pub is not None:
                if existing_pub["tenant_id"] != clean_tenant:
                    raise ExperimentSyncNotFoundError("publication not found")
                if existing_pub["experiment_id"] is not None and (
                    existing_pub["experiment_id"] != exp.experiment_id or existing_pub["variant_key"] != variant_key
                ):
                    raise ExperimentSyncError("publication is already bound to a different experiment or variant")

            conflict = conn.execute(
                """
                SELECT publication_id, variant_key FROM sync_publications
                WHERE tenant_id = ? AND experiment_id = ? AND platform = ? AND external_post_id = ?
                """,
                (clean_tenant, exp.experiment_id, clean_platform, clean_ext_id),
            ).fetchone()
            if conflict is not None and (
                conflict["variant_key"] != variant_key or conflict["publication_id"] != clean_pub_id
            ):
                raise ExperimentSyncError("external_post_id is already bound to another variant in this experiment")

            now_iso = _utc_now_iso()
            if existing_pub is None:
                conn.execute(
                    """
                    INSERT INTO sync_publications (
                        publication_id, tenant_id, experiment_id, variant_key, platform,
                        external_post_id, job_id, title, published_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_pub_id,
                        clean_tenant,
                        exp.experiment_id,
                        variant_key,
                        clean_platform,
                        clean_ext_id,
                        job_id,
                        title,
                        published_at,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE sync_publications
                    SET experiment_id = ?, variant_key = ?, platform = ?, external_post_id = ?,
                        job_id = ?, title = ?, published_at = ?
                    WHERE publication_id = ? AND tenant_id = ?
                    """,
                    (
                        exp.experiment_id,
                        variant_key,
                        clean_platform,
                        clean_ext_id,
                        job_id,
                        title,
                        published_at,
                        clean_pub_id,
                        clean_tenant,
                    ),
                )

            row = conn.execute(
                "SELECT * FROM sync_publications WHERE publication_id = ?",
                (clean_pub_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_publication(row)

    def register_published_post(
        self,
        tenant_id: str,
        *,
        publication_id: str,
        platform: PlatformId | str,
        external_post_id: str,
        job_id: str | None = None,
        title: str = "",
        published_at: str | None = None,
    ) -> PublicationBinding:
        """Register a standalone (non-experiment) published post for tenant-wide stats tracking."""
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_pub_id = _validate_resource_id(publication_id, field_name="publication_id")
        clean_platform = _validate_platform(platform)
        clean_ext_id = _validate_external_post_id(external_post_id)

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM sync_publications WHERE publication_id = ?",
                (clean_pub_id,),
            ).fetchone()
            if existing is not None:
                if existing["tenant_id"] != clean_tenant:
                    raise ExperimentSyncNotFoundError("publication not found")
                conn.execute(
                    """
                    UPDATE sync_publications
                    SET platform = ?, external_post_id = ?, job_id = ?, title = ?, published_at = ?
                    WHERE publication_id = ? AND tenant_id = ?
                    """,
                    (
                        clean_platform,
                        clean_ext_id,
                        job_id,
                        title,
                        published_at,
                        clean_pub_id,
                        clean_tenant,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO sync_publications (
                        publication_id, tenant_id, experiment_id, variant_key, platform,
                        external_post_id, job_id, title, published_at, created_at
                    ) VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_pub_id,
                        clean_tenant,
                        clean_platform,
                        clean_ext_id,
                        job_id,
                        title,
                        published_at,
                        _utc_now_iso(),
                    ),
                )

            row = conn.execute(
                "SELECT * FROM sync_publications WHERE publication_id = ?",
                (clean_pub_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_publication(row)

    def get_publication(self, tenant_id: str, publication_id: str) -> PublicationBinding:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_pub_id = _validate_resource_id(publication_id, field_name="publication_id", not_found_on_bad=True)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_publications WHERE publication_id = ?",
                (clean_pub_id,),
            ).fetchone()
            if row is None or row["tenant_id"] != clean_tenant:
                raise ExperimentSyncNotFoundError("publication not found")
            return self._row_to_publication(row)

    def record_manual_observation(
        self,
        tenant_id: str,
        experiment_id: str,
        observation: experiments.Observation,
        *,
        recorded_at: datetime | None = None,
        note: str = "",
    ) -> None:
        clean_tenant = _validate_tenant_id(tenant_id)
        if not isinstance(observation, experiments.Observation):
            raise ExperimentSyncError("observation must be an experiments.Observation instance")

        rec_iso = (
            recorded_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if recorded_at is not None and recorded_at.tzinfo is not None
            else _utc_now_iso()
        )
        with self._connect() as conn:
            exp = self._fetch_owned_experiment(conn, clean_tenant, experiment_id)
            try:
                experiments._validate_observations(list(exp.variants), [observation])
            except ValueError as exc:
                raise ExperimentSyncError(str(exc)) from exc

            conn.execute(
                """
                INSERT INTO sync_manual_observations (
                    tenant_id, experiment_id, variant_key, impressions, views,
                    watch_seconds, likes, source, note, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?)
                """,
                (
                    clean_tenant,
                    exp.experiment_id,
                    observation.variant,
                    observation.impressions,
                    observation.views,
                    float(observation.watch_seconds),
                    observation.likes,
                    note[:300],
                    rec_iso,
                ),
            )

    def _sync_publications_list(
        self,
        tenant_id: str,
        pubs: list[PublicationBinding],
        *,
        start_date: date,
        end_date: date,
        credentials_by_platform: Mapping[str, Mapping[str, Any]] | None,
        partial_ok: bool,
    ) -> list[SyncPostOutcome]:
        _validate_date_range(start_date, end_date)
        creds_map = credentials_by_platform or {}
        all_secrets: list[str] = []
        for sub in creds_map.values():
            all_secrets.extend(_extract_secret_values(sub))

        outcomes: list[SyncPostOutcome] = []
        for pub in pubs:
            provider = self._providers.get(pub.platform)
            if provider is None:
                err = PlatformNotConfiguredError(f"no provider registered for {pub.platform}")
                if not partial_ok:
                    raise err
                outcomes.append(
                    SyncPostOutcome(publication_id=pub.publication_id, ok=False, synced_days=0, error=str(err))
                )
                continue

            plat_creds = creds_map.get(pub.platform)
            try:
                daily_rows = provider.fetch_daily_metrics(
                    pub.external_post_id,
                    start_date=start_date,
                    end_date=end_date,
                    credentials=plat_creds,
                )
            except ExperimentSyncError as exc:
                sanitized_msg = scrub_secrets(str(exc), extra_secrets=all_secrets)
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE sync_publications SET last_sync_error = ? WHERE publication_id = ? AND tenant_id = ?",
                        (sanitized_msg, pub.publication_id, tenant_id),
                    )
                if not partial_ok:
                    raise
                outcomes.append(
                    SyncPostOutcome(
                        publication_id=pub.publication_id,
                        ok=False,
                        synced_days=0,
                        error=sanitized_msg,
                    )
                )
                continue

            now_iso = _utc_now_iso()
            with self._connect() as conn:
                for dm in daily_rows:
                    conn.execute(
                        """
                        INSERT INTO sync_daily_post_metrics (
                            tenant_id, publication_id, metric_date, views, watch_seconds,
                            likes, comments, shares, impressions, source, synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'auto_sync', ?)
                        ON CONFLICT(tenant_id, publication_id, metric_date) DO UPDATE SET
                            views = excluded.views,
                            watch_seconds = excluded.watch_seconds,
                            likes = excluded.likes,
                            comments = excluded.comments,
                            shares = excluded.shares,
                            impressions = excluded.impressions,
                            source = 'auto_sync',
                            synced_at = excluded.synced_at
                        """,
                        (
                            tenant_id,
                            pub.publication_id,
                            dm.metric_date.isoformat(),
                            dm.views,
                            dm.watch_seconds,
                            dm.likes,
                            dm.comments,
                            dm.shares,
                            dm.impressions,
                            now_iso,
                        ),
                    )
                conn.execute(
                    """
                    UPDATE sync_publications
                    SET last_synced_at = ?, last_sync_error = NULL
                    WHERE publication_id = ? AND tenant_id = ?
                    """,
                    (now_iso, pub.publication_id, tenant_id),
                )

            outcomes.append(
                SyncPostOutcome(
                    publication_id=pub.publication_id,
                    ok=True,
                    synced_days=len(daily_rows),
                    error=None,
                )
            )
        return outcomes

    def sync_experiment_metrics(
        self,
        tenant_id: str,
        experiment_id: str,
        *,
        start_date: date,
        end_date: date,
        credentials_by_platform: Mapping[str, Mapping[str, Any]] | None = None,
        partial_ok: bool = True,
    ) -> list[SyncPostOutcome]:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as conn:
            exp = self._fetch_owned_experiment(conn, clean_tenant, experiment_id)
            rows = conn.execute(
                """
                SELECT * FROM sync_publications
                WHERE tenant_id = ? AND experiment_id = ?
                ORDER BY publication_id ASC
                """,
                (clean_tenant, exp.experiment_id),
            ).fetchall()
            pubs = [self._row_to_publication(r) for r in rows]

        return self._sync_publications_list(
            clean_tenant,
            pubs,
            start_date=start_date,
            end_date=end_date,
            credentials_by_platform=credentials_by_platform,
            partial_ok=partial_ok,
        )

    def sync_tenant_posts(
        self,
        tenant_id: str,
        *,
        start_date: date,
        end_date: date,
        credentials_by_platform: Mapping[str, Mapping[str, Any]] | None = None,
        partial_ok: bool = True,
    ) -> list[SyncPostOutcome]:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sync_publications
                WHERE tenant_id = ?
                ORDER BY publication_id ASC
                """,
                (clean_tenant,),
            ).fetchall()
            pubs = [self._row_to_publication(r) for r in rows]

        return self._sync_publications_list(
            clean_tenant,
            pubs,
            start_date=start_date,
            end_date=end_date,
            credentials_by_platform=credentials_by_platform,
            partial_ok=partial_ok,
        )

    def summarize_experiment(self, tenant_id: str, experiment_id: str) -> dict[str, Any]:
        """Combine manual and auto-synced observations and compute A/B winner via `experiments.summarize`."""
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as conn:
            exp = self._fetch_owned_experiment(conn, clean_tenant, experiment_id)

            manual_rows = conn.execute(
                """
                SELECT variant_key, impressions, views, watch_seconds, likes
                FROM sync_manual_observations
                WHERE tenant_id = ? AND experiment_id = ?
                ORDER BY id ASC
                """,
                (clean_tenant, exp.experiment_id),
            ).fetchall()

            pub_rows = conn.execute(
                """
                SELECT * FROM sync_publications
                WHERE tenant_id = ? AND experiment_id = ?
                ORDER BY publication_id ASC
                """,
                (clean_tenant, exp.experiment_id),
            ).fetchall()

            synced_rows = conn.execute(
                """
                SELECT p.publication_id, p.variant_key, p.platform,
                       m.metric_date, m.views, m.watch_seconds, m.likes,
                       m.comments, m.shares, m.impressions
                FROM sync_daily_post_metrics m
                JOIN sync_publications p
                  ON p.tenant_id = m.tenant_id AND p.publication_id = m.publication_id
                WHERE m.tenant_id = ? AND p.experiment_id = ?
                ORDER BY m.metric_date ASC, p.publication_id ASC
                """,
                (clean_tenant, exp.experiment_id),
            ).fetchall()

        manual_obs = [
            experiments.Observation(
                variant=r["variant_key"],
                impressions=int(r["impressions"]),
                views=int(r["views"]),
                watch_seconds=float(r["watch_seconds"]),
                likes=int(r["likes"]),
            )
            for r in manual_rows
        ]

        auto_obs: list[experiments.Observation] = []
        clamped_anomalies_count = 0

        raw_totals: dict[str, Any] = {
            "views": 0,
            "watch_seconds": 0.0,
            "likes": 0,
            "comments": 0,
            "shares": 0,
            "impressions": None,
            "by_variant": {
                v.key: {
                    "views": 0,
                    "watch_seconds": 0.0,
                    "likes": 0,
                    "comments": 0,
                    "shares": 0,
                    "impressions": None,
                }
                for v in exp.variants
            },
        }
        per_pub_acc: dict[str, dict[str, Any]] = {
            r["publication_id"]: {
                "publication_id": r["publication_id"],
                "variant_key": r["variant_key"],
                "platform": r["platform"],
                "external_post_id": r["external_post_id"],
                "job_id": r["job_id"],
                "title": r["title"],
                "views": 0,
                "watch_seconds": 0.0,
                "likes": 0,
                "comments": 0,
                "shares": 0,
                "impressions": None,
                "last_synced_at": r["last_synced_at"],
                "last_sync_error": r["last_sync_error"],
            }
            for r in pub_rows
        }

        for r in synced_rows:
            v_key = r["variant_key"]
            views = int(r["views"])
            watch_s = float(r["watch_seconds"])
            likes = int(r["likes"])
            comments = int(r["comments"])
            shares = int(r["shares"])
            imp = int(r["impressions"]) if r["impressions"] is not None else None

            raw_totals["views"] += views
            raw_totals["watch_seconds"] = round(raw_totals["watch_seconds"] + watch_s, 3)
            raw_totals["likes"] += likes
            raw_totals["comments"] += comments
            raw_totals["shares"] += shares
            if imp is not None:
                raw_totals["impressions"] = (raw_totals["impressions"] or 0) + imp

            if v_key in raw_totals["by_variant"]:
                vb = raw_totals["by_variant"][v_key]
                vb["views"] += views
                vb["watch_seconds"] = round(vb["watch_seconds"] + watch_s, 3)
                vb["likes"] += likes
                vb["comments"] += comments
                vb["shares"] += shares
                if imp is not None:
                    vb["impressions"] = (vb["impressions"] or 0) + imp

            pb = per_pub_acc[r["publication_id"]]
            pb["views"] += views
            pb["watch_seconds"] = round(pb["watch_seconds"] + watch_s, 3)
            pb["likes"] += likes
            pb["comments"] += comments
            pb["shares"] += shares
            if imp is not None:
                pb["impressions"] = (pb["impressions"] or 0) + imp

            if imp is not None and v_key is not None:
                eff_imp = max(imp, views)
                eff_likes = min(likes, views)
                if eff_imp != imp or eff_likes != likes:
                    clamped_anomalies_count += 1
                auto_obs.append(
                    experiments.Observation(
                        variant=v_key,
                        impressions=eff_imp,
                        views=views,
                        watch_seconds=watch_s,
                        likes=eff_likes,
                    )
                )

        combined = [*manual_obs, *auto_obs]
        exp_rollup = experiments.summarize(list(exp.variants), combined)

        return {
            "experiment_id": exp.experiment_id,
            "name": exp.name,
            "winner": exp_rollup["winner"],
            "z": exp_rollup.get("z"),
            "p": exp_rollup.get("p"),
            "reason": exp_rollup["reason"],
            "variants": exp_rollup["variants"],
            "manual_observation_count": len(manual_obs),
            "auto_sync_observation_count": len(auto_obs),
            "clamped_anomalies_count": clamped_anomalies_count,
            "synced_post_totals": raw_totals,
            "publications": list(per_pub_acc.values()),
        }

    def summarize_post_stats(
        self,
        tenant_id: str,
        *,
        now: datetime,
        days: int = 30,
        job_rows: Iterable[analytics.JobRow] | None = None,
    ) -> dict[str, Any]:
        """Build unified Stats Page payload combining `analytics.summarize` and synced multi-platform posts."""
        clean_tenant = _validate_tenant_id(tenant_id)
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ExperimentSyncError("now must be a timezone-aware datetime")
        if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 3660:
            raise ExperimentSyncError("days must be an integer between 1 and 3660")

        jobs_payload = analytics.summarize(job_rows, now, days=days) if job_rows is not None else None

        end_d = now.date()
        start_d = end_d - timedelta(days=days)

        with self._connect() as conn:
            pub_rows = conn.execute(
                """
                SELECT * FROM sync_publications
                WHERE tenant_id = ?
                ORDER BY publication_id ASC
                """,
                (clean_tenant,),
            ).fetchall()

            metric_rows = conn.execute(
                """
                SELECT m.publication_id, p.platform, m.metric_date,
                       m.views, m.watch_seconds, m.likes, m.comments, m.shares, m.impressions
                FROM sync_daily_post_metrics m
                JOIN sync_publications p
                  ON p.tenant_id = m.tenant_id AND p.publication_id = m.publication_id
                WHERE m.tenant_id = ? AND m.metric_date >= ? AND m.metric_date <= ?
                ORDER BY m.metric_date ASC, m.publication_id ASC
                """,
                (clean_tenant, start_d.isoformat(), end_d.isoformat()),
            ).fetchall()

        def _empty_acc() -> dict[str, Any]:
            return {
                "views": 0,
                "watch_seconds": 0.0,
                "likes": 0,
                "comments": 0,
                "shares": 0,
                "impressions": None,
                "_imp_backed_views": 0,
            }

        def _finalize_acc(acc: Mapping[str, Any]) -> dict[str, Any]:
            v = int(acc["views"])
            ws = round(float(acc["watch_seconds"]), 3)
            lk = int(acc["likes"])
            cm = int(acc["comments"])
            sh = int(acc["shares"])
            imp = acc["impressions"]
            imp_views = int(acc["_imp_backed_views"])
            return {
                "views": v,
                "watch_seconds": ws,
                "avg_watch_s": (ws / v) if v > 0 else None,
                "likes": lk,
                "comments": cm,
                "shares": sh,
                "impressions": imp,
                "ctr": (imp_views / imp) if (imp is not None and imp > 0) else None,
                "engagement_rate": ((lk + cm + sh) / v) if v > 0 else None,
            }

        per_post_acc: dict[str, dict[str, Any]] = {r["publication_id"]: _empty_acc() for r in pub_rows}
        by_plat_acc: dict[str, dict[str, Any]] = {p: _empty_acc() for p in VALID_PLATFORMS}
        totals_acc = _empty_acc()

        daily_buckets: dict[str, dict[str, Any]] = {}
        for offset in range(days):
            day_iso = (now - timedelta(days=days - 1 - offset)).date().isoformat()
            daily_buckets[day_iso] = _empty_acc()

        for mr in metric_rows:
            pub_id = mr["publication_id"]
            plat = mr["platform"]
            d_iso = mr["metric_date"]
            views = int(mr["views"])
            ws = float(mr["watch_seconds"])
            lk = int(mr["likes"])
            cm = int(mr["comments"])
            sh = int(mr["shares"])
            imp = int(mr["impressions"]) if mr["impressions"] is not None else None

            targets = [totals_acc, by_plat_acc[plat]]
            if pub_id in per_post_acc:
                targets.append(per_post_acc[pub_id])
            if d_iso in daily_buckets:
                targets.append(daily_buckets[d_iso])

            for acc in targets:
                acc["views"] += views
                acc["watch_seconds"] += ws
                acc["likes"] += lk
                acc["comments"] += cm
                acc["shares"] += sh
                if imp is not None:
                    acc["impressions"] = (acc["impressions"] or 0) + imp
                    acc["_imp_backed_views"] += views

        posts_list: list[dict[str, Any]] = []
        for r in pub_rows:
            pid = r["publication_id"]
            posts_list.append(
                {
                    "publication_id": pid,
                    "platform": r["platform"],
                    "external_post_id": r["external_post_id"],
                    "job_id": r["job_id"],
                    "experiment_id": r["experiment_id"],
                    "variant_key": r["variant_key"],
                    "title": r["title"],
                    **_finalize_acc(per_post_acc[pid]),
                }
            )

        return {
            "window_days": days,
            "jobs": jobs_payload,
            "posts": posts_list,
            "totals": _finalize_acc(totals_acc),
            "by_platform": {p: _finalize_acc(by_plat_acc[p]) for p in VALID_PLATFORMS},
            "daily": [{"date": d_iso, **_finalize_acc(acc)} for d_iso, acc in sorted(daily_buckets.items())],
        }


YOUTUBE_OAUTH_TOKEN_URL: Final[str] = "https://oauth2.googleapis.com/token"  # noqa: S105
YOUTUBE_OAUTH_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({"oauth2.googleapis.com"})


def refresh_youtube_access_token(
    authorized_user: Mapping[str, Any],
    *,
    token_url: str = YOUTUBE_OAUTH_TOKEN_URL,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 20.0,
) -> str:
    """Exchange a tenant's YouTube OAuth authorized-user credential for a fresh access token.

    Enforces `netguard.require_public_https`, strict host allowlist (`oauth2.googleapis.com`),
    `follow_redirects=False`, and scrubs all client secrets / refresh tokens / access tokens from errors.
    """
    secrets = _extract_secret_values(authorized_user)
    client_id = str(authorized_user.get("client_id") or "").strip()
    client_secret = str(authorized_user.get("client_secret") or "").strip()
    refresh_token = str(authorized_user.get("refresh_token") or "").strip()
    if not (client_id and client_secret and refresh_token):
        raise PlatformNotConfiguredError(
            "YouTube channel credential is missing client_id, client_secret, or refresh_token"
        )

    parts = urlsplit(token_url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in YOUTUBE_OAUTH_ALLOWED_HOSTS:
        raise ExperimentSyncError(f"refusing untrusted OAuth token endpoint host {host!r}", extra_secrets=secrets)
    try:
        netguard.require_public_https(token_url)
    except ProviderError as exc:
        raise ExperimentSyncError(str(exc), extra_secrets=secrets) from exc

    try:
        with httpx.Client(transport=transport, follow_redirects=False, timeout=timeout_s) as client:
            resp = client.post(
                token_url,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise PlatformMetricsAuthError(f"YouTube OAuth token refresh failed: {exc}", extra_secrets=secrets) from exc

    if 300 <= resp.status_code < 400:
        raise PlatformMetricsAuthError(
            f"refusing HTTP {resp.status_code} redirect from YouTube OAuth token endpoint",
            extra_secrets=secrets,
        )
    if resp.status_code != 200:
        raise PlatformMetricsAuthError(
            f"YouTube OAuth token refresh returned HTTP {resp.status_code}: {resp.text[:300]}",
            extra_secrets=secrets,
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise PlatformMetricsAuthError(
            "YouTube OAuth token endpoint returned invalid JSON", extra_secrets=secrets
        ) from exc
    access_token = payload.get("access_token") if isinstance(payload, Mapping) else None
    if not isinstance(access_token, str) or not access_token.strip():
        raise PlatformMetricsAuthError("YouTube OAuth token response omitted access_token", extra_secrets=secrets)
    return access_token.strip()


__all__ = [
    "DailyPostMetrics",
    "ExperimentAnalyticsSyncStore",
    "ExperimentRecord",
    "ExperimentSyncError",
    "ExperimentSyncNotFoundError",
    "InstagramPostMetricsClient",
    "PlatformId",
    "PlatformMetricsAuthError",
    "PlatformNotConfiguredError",
    "PostMetricsProvider",
    "PublicationBinding",
    "SyncPostOutcome",
    "TikTokPostMetricsClient",
    "VALID_PLATFORMS",
    "YOUTUBE_OAUTH_ALLOWED_HOSTS",
    "YOUTUBE_OAUTH_TOKEN_URL",
    "YouTubePostMetricsClient",
    "refresh_youtube_access_token",
    "scrub_secrets",
]
