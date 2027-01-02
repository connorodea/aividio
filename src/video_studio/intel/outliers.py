"""Discover videos that outperform their channel's typical upload."""

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from typing import Any, Literal, Protocol, Self
from uuid import UUID

import httpx

from video_studio.intel.providers import _seed, tenant_intel_dir
from video_studio.providers.base import ProviderError

ShortsFilter = Literal["include", "exclude", "only"]
_API_URL = "https://www.googleapis.com/youtube/v3"
_PAGE_SIZE = 50
_DURATION = re.compile(
    r"P(?:(?P<days>[0-9]+)D)?(?:T(?=[0-9])"
    r"(?:(?P<hours>[0-9]+)H)?(?:(?P<minutes>[0-9]+)M)?"
    r"(?:(?P<seconds>[0-9]+(?:\.[0-9]+)?)S)?)?"
)


@dataclass(frozen=True)
class OutlierVideo:
    """Video metadata needed for scoring. Discovery fills in the matching query."""

    video_id: str
    title: str
    channel_id: str
    channel_title: str
    views: int
    duration_s: float
    published_at: str
    query: str = ""


@dataclass(frozen=True)
class ChannelBaseline:
    median_views: float | None = None
    subscribers: int | None = None


@dataclass(frozen=True, kw_only=True)
class OutlierCandidate(OutlierVideo):
    is_short: bool
    channel_subscribers: int | None
    channel_median_views: float | None
    outlier_score: float | None
    views_per_sub: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(**data)


@dataclass(frozen=True)
class OutlierReport:
    queries: tuple[str, ...]
    generated_at: str
    candidates: tuple[OutlierCandidate, ...]
    quota_units_used: int
    id: UUID | None = None
    created_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "queries": list(self.queries),
            "generated_at": self.generated_at,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "quota_units_used": self.quota_units_used,
        }
        if self.id is not None and self.created_at is not None:
            data.update(id=str(self.id), created_at=self.created_at.isoformat())
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            queries=tuple(data["queries"]),
            generated_at=data["generated_at"],
            candidates=tuple(OutlierCandidate.from_dict(item) for item in data["candidates"]),
            quota_units_used=data["quota_units_used"],
            id=UUID(data["id"]) if "id" in data else None,
            created_at=datetime.fromisoformat(data["created_at"]) if "created_at" in data else None,
        )


class OutlierProvider(Protocol):
    def search_videos(self, query: str, *, max_results: int, order: str) -> list[str]: ...

    def video_details(self, ids: Sequence[str]) -> Mapping[str, OutlierVideo]: ...

    def channel_baselines(self, channel_ids: Sequence[str], *, recent: int) -> Mapping[str, ChannelBaseline]: ...


def parse_iso_duration(value: str) -> float:
    """Convert YouTube's ISO-8601 day/time durations to seconds."""
    match = _DURATION.fullmatch(value)
    if not match or not any(match.groups()):
        raise ValueError("invalid ISO-8601 video duration")
    days, hours, minutes, seconds = (float(part or 0) for part in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _matches_filters(video: OutlierVideo, min_views: int, shorts: ShortsFilter) -> bool:
    return video.views >= min_views and (shorts == "include" or (video.duration_s <= 180) == (shorts == "only"))


def _ratio(views: int, denominator: float | None) -> float | None:
    return views / denominator if denominator is not None and denominator > 0 else None


def score_outliers(
    videos: Iterable[OutlierVideo],
    channel_baselines: Mapping[str, ChannelBaseline | None],
    *,
    min_views: int,
    shorts: ShortsFilter,
) -> list[OutlierCandidate]:
    """Rank eligible videos by outlier score, preserving input order at ties."""
    candidates: dict[str, OutlierCandidate] = {}
    for video in videos:
        if video.video_id in candidates or not _matches_filters(video, min_views, shorts):
            continue
        baseline = channel_baselines.get(video.channel_id) or ChannelBaseline()
        candidates[video.video_id] = OutlierCandidate(
            **asdict(video),
            is_short=video.duration_s <= 180,
            channel_subscribers=baseline.subscribers,
            channel_median_views=baseline.median_views,
            outlier_score=_ratio(video.views, baseline.median_views),
            views_per_sub=_ratio(video.views, baseline.subscribers),
        )
    return sorted(
        candidates.values(),
        key=lambda candidate: candidate.outlier_score if candidate.outlier_score is not None else -1.0,
        reverse=True,
    )


class OfflineOutlierProvider:
    """Produce repeatable synthetic search results using the intel provider's hash seed."""

    def __init__(self) -> None:
        self._videos: dict[str, OutlierVideo] = {}

    def search_videos(self, query: str, *, max_results: int, order: str) -> list[str]:
        videos = []
        for index in range(max_results):
            seed = _seed(f"{query}:{index}")
            channel = index % 5 + 1
            video = OutlierVideo(
                video_id=f"offline-{seed:016x}",
                title=f"{query.title()} · Format study {index + 1}",
                channel_id=f"offline-{_seed(f'{query}:channel:{channel}'):016x}",
                channel_title=f"Offline Channel {channel}",
                views=100_000 + seed % 2_400_000,
                duration_s=30 + seed % 151 if index % 2 == 0 else 181 + seed % 900,
                published_at=(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=seed % 180)).isoformat(),
            )
            videos.append(video)
            self._videos[video.video_id] = video
        if order == "viewCount":
            videos.sort(key=lambda video: video.views, reverse=True)
        return [video.video_id for video in videos]

    def video_details(self, ids: Sequence[str]) -> Mapping[str, OutlierVideo]:
        return {video_id: self._videos[video_id] for video_id in ids if video_id in self._videos}

    def channel_baselines(self, channel_ids: Sequence[str], *, recent: int) -> Mapping[str, ChannelBaseline]:
        baselines = {}
        for channel_id in channel_ids:
            views = [5_000 + _seed(f"{channel_id}:{index}") % 100_000 for index in range(recent)]
            baselines[channel_id] = ChannelBaseline(
                median_views=median(views) if views else None,
                subscribers=1_000 + _seed(channel_id) % 250_000,
            )
        return baselines


class YouTubeDataApiError(ProviderError):
    """The YouTube Data API request failed."""


class YouTubeQuotaExceededError(YouTubeDataApiError):
    """The YouTube Data API project exhausted its quota."""


class YouTubeInvalidKeyError(YouTubeDataApiError):
    """The YouTube Data API key is missing or invalid."""


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    if type(value) is int and value >= 0:
        return value
    return None


class YouTubeDataApiOutlierProvider:
    """Fetch public metadata from the official YouTube Data API v3."""

    def __init__(
        self,
        api_key: str,
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 15.0,
        single_page: bool = False,
    ) -> None:
        self._api_key = api_key.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self._api_key):
            raise YouTubeInvalidKeyError("YouTube Data API key is missing or invalid", retryable=False)
        self._client = client
        self._timeout_s = timeout_s
        self._single_page = single_page
        self.quota_units_used = 0

    def _get(self, resource: str, params: Mapping[str, str | int]) -> dict[str, Any]:
        get = self._client.get if self._client is not None else httpx.get
        self.quota_units_used += 100 if resource == "search" else 1
        try:
            response = get(
                f"{_API_URL}/{resource}",
                params=params,
                headers={"X-Goog-Api-Key": self._api_key},
                timeout=self._timeout_s,
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise YouTubeDataApiError("YouTube Data API request timed out", retryable=True) from None
        except httpx.HTTPError:
            raise YouTubeDataApiError("YouTube Data API transport failed", retryable=True) from None

        try:
            body = response.json()
        except ValueError:
            body = None
        status = response.status_code
        if status in (400, 403):
            error = _object(_object(body).get("error"))
            reasons = {
                _object(detail).get("reason")
                for field in ("errors", "details")
                if isinstance(error.get(field), list)
                for detail in error[field]
                if isinstance(_object(detail).get("reason"), str)
            }
            if status == 403 and reasons & {"quotaExceeded", "dailyLimitExceeded"}:
                raise YouTubeQuotaExceededError("YouTube Data API quota exceeded", retryable=False)
            if status == 400 and reasons & {"keyInvalid", "API_KEY_INVALID"}:
                raise YouTubeInvalidKeyError("YouTube Data API key is invalid", retryable=False)
        if not response.is_success:
            raise YouTubeDataApiError(
                f"YouTube Data API returned HTTP {status}", retryable=status == 429 or status >= 500
            )
        if not isinstance(body, dict) or not isinstance(body.get("items", []), list):
            raise YouTubeDataApiError("YouTube Data API returned an invalid response", retryable=False)
        return body

    def _paged_ids(
        self,
        resource: str,
        params: dict[str, str | int],
        limit: int,
        extract_id: Callable[[dict[str, Any]], Any],
    ) -> list[str]:
        ids: dict[str, None] = {}
        seen_tokens: set[str] = set()
        while len(ids) < limit:
            params["maxResults"] = min(_PAGE_SIZE, limit - len(ids))
            page = self._get(resource, params)
            for item in page.get("items", []):
                item_id = extract_id(_object(item))
                if isinstance(item_id, str) and item_id:
                    ids[item_id] = None
            token = page.get("nextPageToken")
            if self._single_page or not isinstance(token, str) or not token or token in seen_tokens:
                break
            seen_tokens.add(token)
            params["pageToken"] = token
        return list(ids)[:limit]

    def _by_ids(self, resource: str, part: str, ids: Sequence[str]) -> Iterator[dict[str, Any]]:
        for batch in batched(dict.fromkeys(ids), _PAGE_SIZE, strict=False):
            remaining = set(batch)
            page = self._get(resource, {"part": part, "id": ",".join(batch)})
            for item in page.get("items", []):
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] in remaining:
                    remaining.remove(item["id"])
                    yield item

    def channel_creation_dates(self, ids: Sequence[str]) -> dict[str, str]:
        """Return public channel creation timestamps, omitting unavailable metadata."""
        return {
            item["id"]: created
            for item in self._by_ids("channels", "snippet", ids)
            if isinstance(created := _object(item.get("snippet")).get("publishedAt"), str)
        }

    def reference_items(self, video_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Read the requested video's metadata and, if available, its channel statistics."""
        video = next(self._by_ids("videos", "contentDetails,statistics,snippet", [video_id]), None)
        if video is None:
            return None
        channel_id = _object(video.get("snippet")).get("channelId")
        channel = (
            next(self._by_ids("channels", "statistics", [channel_id]), {})
            if isinstance(channel_id, str) and channel_id
            else {}
        )
        return video, channel

    def search_videos(self, query: str, *, max_results: int, order: str) -> list[str]:
        return self._paged_ids(
            "search",
            {"part": "snippet", "type": "video", "q": query, "order": order},
            max_results,
            lambda item: _object(item.get("id")).get("videoId"),
        )

    def video_details(self, ids: Sequence[str]) -> Mapping[str, OutlierVideo]:
        return {key: value[0] for key, value in self.video_metadata(ids).items()}

    def video_metadata(self, ids: Sequence[str]) -> dict[str, tuple[OutlierVideo, dict[str, Any]]]:
        """Return snippets alongside validated details without repeating the videos.list call."""
        details = {}
        for item in self._by_ids("videos", "contentDetails,statistics,snippet", ids):
            snippet = _object(item.get("snippet"))
            duration = _object(item.get("contentDetails")).get("duration")
            views = _count(_object(item.get("statistics")).get("viewCount"))
            channel_id = snippet.get("channelId")
            if views is None or not isinstance(duration, str) or not isinstance(channel_id, str) or not channel_id:
                continue
            try:
                duration_s = parse_iso_duration(duration)
            except ValueError:
                continue
            video = OutlierVideo(
                video_id=item["id"],
                title=snippet.get("title", ""),
                channel_id=channel_id,
                channel_title=snippet.get("channelTitle", ""),
                views=views,
                duration_s=duration_s,
                published_at=snippet.get("publishedAt", ""),
            )
            details[item["id"]] = (video, snippet)
        return details

    def channel_baselines(self, channel_ids: Sequence[str], *, recent: int) -> Mapping[str, ChannelBaseline]:
        uploads: dict[str, list[str]] = {}
        subscribers: dict[str, int | None] = {}
        for item in self._by_ids("channels", "statistics,contentDetails", channel_ids):
            channel_id = item["id"]
            stats = _object(item.get("statistics"))
            if not stats.get("hiddenSubscriberCount"):
                subscribers[channel_id] = _count(stats.get("subscriberCount"))
            playlist_id = _object(_object(item.get("contentDetails")).get("relatedPlaylists")).get("uploads")
            if isinstance(playlist_id, str) and playlist_id:
                uploads[channel_id] = self._paged_ids(
                    "playlistItems",
                    {"part": "contentDetails", "playlistId": playlist_id},
                    recent,
                    lambda entry: _object(entry.get("contentDetails")).get("videoId"),
                )

        ids = [video_id for channel_uploads in uploads.values() for video_id in channel_uploads]
        views = {}
        for item in self._by_ids("videos", "statistics", ids):
            if (count := _count(_object(item.get("statistics")).get("viewCount"))) is not None:
                views[item["id"]] = count
        baselines = {}
        for channel_id in channel_ids:
            counts = [views[video_id] for video_id in uploads.get(channel_id, []) if video_id in views]
            baselines[channel_id] = ChannelBaseline(
                median_views=median(counts) if counts else None,
                subscribers=subscribers.get(channel_id),
            )
        return baselines


def discover_outliers(
    provider: OutlierProvider,
    queries: Sequence[str],
    *,
    per_query: int = 25,
    min_views: int = 100_000,
    shorts: ShortsFilter = "include",
    baseline_videos: int = 30,
) -> OutlierReport:
    """Search each query, fetch baselines for qualifying videos, and rank the results."""
    if per_query < 1 or baseline_videos < 1 or min_views < 0:
        raise ValueError("per-query and baseline-videos must be positive, and min-views must be non-negative")
    if shorts not in ("include", "exclude", "only"):
        raise ValueError("shorts must be include, exclude, or only")
    cleaned = tuple(dict.fromkeys(query.strip() for query in queries))
    if not cleaned or "" in cleaned:
        raise ValueError("provide at least one non-empty query")

    quota_before = getattr(provider, "quota_units_used", 0)
    query_by_id: dict[str, str] = {}
    for query in cleaned:
        for video_id in provider.search_videos(query, max_results=per_query, order="viewCount"):
            query_by_id.setdefault(video_id, query)
    details = provider.video_details(list(query_by_id)) if query_by_id else {}
    videos = [
        replace(video, query=query)
        for video_id, query in query_by_id.items()
        if (video := details.get(video_id)) is not None and _matches_filters(video, min_views, shorts)
    ]
    channel_ids = list(dict.fromkeys(video.channel_id for video in videos))
    baselines = provider.channel_baselines(channel_ids, recent=baseline_videos) if channel_ids else {}
    return OutlierReport(
        queries=cleaned,
        generated_at=datetime.now(UTC).isoformat(),
        candidates=tuple(score_outliers(videos, baselines, min_views=min_views, shorts=shorts)),
        quota_units_used=getattr(provider, "quota_units_used", 0) - quota_before,
    )


def _report_path(data_dir: Path, tenant_id: UUID, slug: str) -> Path:
    path = tenant_intel_dir(data_dir, tenant_id, "outliers", slug) / "outliers.json"
    tenant_root = Path(data_dir).resolve() / "tenants" / str(UUID(str(tenant_id))) / "intel"
    if not path.resolve().is_relative_to(tenant_root):
        raise ValueError("resolved outlier report path escapes tenant intel directory")
    return path


def save_outlier_report(data_dir: Path, tenant_id: UUID, slug: str, report: OutlierReport) -> Path:
    """Atomically replace the report in the tenant's outliers directory."""
    path = _report_path(data_dir, tenant_id, slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False) as stream:
        json.dump(report.to_dict(), stream, indent=2, ensure_ascii=False)
        stream.close()
        Path(stream.name).replace(path)
    return path


def load_outlier_report(data_dir: Path, tenant_id: UUID, slug: str) -> OutlierReport | None:
    """Read only the requested tenant's report, if present."""
    path = _report_path(data_dir, tenant_id, slug)
    try:
        return OutlierReport.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


def delete_outlier_report(data_dir: Path, tenant_id: UUID, slug: str) -> None:
    path = _report_path(data_dir, tenant_id, slug)
    path.unlink(missing_ok=True)
    with suppress(OSError):
        path.parent.rmdir()  # Keep other files in the directory, if present.
