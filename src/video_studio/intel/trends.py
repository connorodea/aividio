"""Topic and trend suggestion synthesis from official/licensed data sources (VS-09-008).

Builds concrete, ranked video topic ideas from official data sources (e.g., YouTube Data API v3
search & outlier discovery) with explicit source attribution on every suggestion and strict
tenant-scoped persistence under ``<data_dir>/tenants/<tenant_id>/intel/trends/``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal, Self
from uuid import UUID

from video_studio.intel.niche_research import is_forbidden, normalize_topic
from video_studio.intel.outliers import OutlierCandidate, OutlierReport
from video_studio.intel.providers import tenant_intel_dir

SourceProvider = Literal["youtube_data_api_v3", "offline"]
SourceLicense = Literal["official_api", "offline_fixture"]

_BRACKET_NOISE = re.compile(r"\s*(?:\[[^\]]{1,40}\]|\([^)]{1,40}\))\s*")
_WHITESPACE = re.compile(r"\s+")
_YOUTUBE_WATCH_URL = "https://www.youtube.com/watch?v="


@dataclass(frozen=True)
class TopicSource:
    """Explicit attribution for the official/licensed data source behind a topic suggestion."""

    provider: SourceProvider
    license_type: SourceLicense
    query: str
    video_id: str
    video_url: str
    title: str
    channel_id: str
    channel_title: str
    published_at: str
    views: int
    duration_s: float
    is_short: bool
    outlier_score: float | None
    views_per_sub: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            provider=data["provider"],
            license_type=data["license_type"],
            query=data["query"],
            video_id=data["video_id"],
            video_url=data["video_url"],
            title=data["title"],
            channel_id=data["channel_id"],
            channel_title=data["channel_title"],
            published_at=data["published_at"],
            views=int(data["views"]),
            duration_s=float(data["duration_s"]),
            is_short=bool(data["is_short"]),
            outlier_score=float(data["outlier_score"]) if data.get("outlier_score") is not None else None,
            views_per_sub=float(data["views_per_sub"]) if data.get("views_per_sub") is not None else None,
        )


@dataclass(frozen=True)
class TopicSuggestion:
    """A suggested video topic derived from an official/licensed data source."""

    topic: str
    angle: str
    score: float
    source: TopicSource

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "angle": self.angle,
            "score": self.score,
            "source": self.source.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            topic=str(data["topic"]),
            angle=str(data["angle"]),
            score=float(data["score"]),
            source=TopicSource.from_dict(data["source"]),
        )


@dataclass(frozen=True)
class TrendReport:
    """Persisted tenant-scoped trend and topic suggestion report."""

    queries: tuple[str, ...]
    generated_at: str
    source_provider: SourceProvider
    source_license: SourceLicense
    suggestions: tuple[TopicSuggestion, ...]
    quota_units_used: int
    channel_id: UUID | None = None
    id: UUID | None = None
    created_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "queries": list(self.queries),
            "generated_at": self.generated_at,
            "source_provider": self.source_provider,
            "source_license": self.source_license,
            "channel_id": str(self.channel_id) if self.channel_id is not None else None,
            "suggestions": [item.to_dict() for item in self.suggestions],
            "quota_units_used": self.quota_units_used,
        }
        if self.id is not None:
            data["id"] = str(self.id)
        if self.created_at is not None:
            data["created_at"] = self.created_at.isoformat()
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            id=UUID(data["id"]) if data.get("id") is not None else None,
            created_at=datetime.fromisoformat(data["created_at"]) if data.get("created_at") is not None else None,
            queries=tuple(data["queries"]),
            generated_at=str(data["generated_at"]),
            source_provider=data["source_provider"],
            source_license=data["source_license"],
            channel_id=UUID(data["channel_id"]) if data.get("channel_id") is not None else None,
            suggestions=tuple(TopicSuggestion.from_dict(item) for item in data["suggestions"]),
            quota_units_used=int(data["quota_units_used"]),
        )


def derive_topic_title(raw_title: str, fallback_query: str) -> str:
    """Clean an official source video title into a concise topic idea without copying bracket noise."""
    cleaned = _BRACKET_NOISE.sub(" ", raw_title)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip(" -|:\u00b7\u2014\u2013")
    if len(cleaned) < 3:
        cleaned = _WHITESPACE.sub(" ", raw_title).strip()
    if len(cleaned) < 3:
        cleaned = _WHITESPACE.sub(" ", fallback_query).strip()
    return cleaned[:200]


def _format_angle(candidate: OutlierCandidate) -> str:
    fmt = "Short-form" if candidate.is_short else "Long-form"
    if candidate.outlier_score is not None and candidate.outlier_score > 0:
        return f"{fmt} breakout ({candidate.outlier_score:.1f}x channel median views)"
    if candidate.views_per_sub is not None and candidate.views_per_sub > 0:
        return f"{fmt} high reach ({candidate.views_per_sub:.1f}x views per subscriber)"
    return f"{fmt} topic ({candidate.views:,} observed views)"


def _relative_score(
    candidate: OutlierCandidate,
    *,
    max_outlier: float,
    max_vps: float,
    max_views: float,
) -> float:
    """Compute a 0..100 score strictly relative to the observed result batch."""
    parts: list[float] = []
    if max_outlier > 0 and candidate.outlier_score is not None:
        parts.append(min(1.0, candidate.outlier_score / max_outlier))
    if max_vps > 0 and candidate.views_per_sub is not None:
        parts.append(min(1.0, candidate.views_per_sub / max_vps))
    if max_views > 0:
        parts.append(min(1.0, candidate.views / max_views))
    if not parts:
        return 0.0
    return round((sum(parts) / len(parts)) * 100.0, 2)


def suggest_topics_from_outliers(
    report: OutlierReport,
    *,
    max_topics: int = 10,
    forbidden_topics: Sequence[str] = (),
    used_topics: set[str] | None = None,
    source_provider: SourceProvider = "youtube_data_api_v3",
    source_license: SourceLicense = "official_api",
    channel_id: UUID | None = None,
) -> TrendReport:
    """Turn an official YouTube Data API outlier report into deduplicated topic suggestions with source attribution."""
    if max_topics < 1:
        raise ValueError("max_topics must be positive")
    blocked = {normalize_topic(item) for item in (used_topics or set()) if item}
    eligible: list[tuple[str, OutlierCandidate]] = []
    seen_topics: set[str] = set()
    for candidate in report.candidates:
        topic = derive_topic_title(candidate.title, candidate.query)
        norm = normalize_topic(topic)
        if not norm or norm in seen_topics or norm in blocked:
            continue
        if forbidden_topics and is_forbidden(topic, forbidden_topics):
            continue
        seen_topics.add(norm)
        eligible.append((topic, candidate))

    max_outlier = max((c.outlier_score or 0.0 for _, c in eligible), default=0.0)
    max_vps = max((c.views_per_sub or 0.0 for _, c in eligible), default=0.0)
    max_views = float(max((c.views for _, c in eligible), default=0))

    suggestions = [
        TopicSuggestion(
            topic=topic,
            angle=_format_angle(candidate),
            score=_relative_score(candidate, max_outlier=max_outlier, max_vps=max_vps, max_views=max_views),
            source=TopicSource(
                provider=source_provider,
                license_type=source_license,
                query=candidate.query,
                video_id=candidate.video_id,
                video_url=f"{_YOUTUBE_WATCH_URL}{candidate.video_id}",
                title=candidate.title,
                channel_id=candidate.channel_id,
                channel_title=candidate.channel_title,
                published_at=candidate.published_at,
                views=candidate.views,
                duration_s=candidate.duration_s,
                is_short=candidate.is_short,
                outlier_score=candidate.outlier_score,
                views_per_sub=candidate.views_per_sub,
            ),
        )
        for topic, candidate in eligible
    ]
    suggestions.sort(key=lambda item: (-item.score, item.topic.lower()))
    return TrendReport(
        queries=report.queries,
        generated_at=report.generated_at or datetime.now(UTC).isoformat(),
        source_provider=source_provider,
        source_license=source_license,
        channel_id=channel_id,
        suggestions=tuple(suggestions[:max_topics]),
        quota_units_used=report.quota_units_used,
    )


def _trend_report_path(data_dir: Path, tenant_id: UUID, slug: str) -> Path:
    path = tenant_intel_dir(data_dir, tenant_id, "trends", slug) / "trends.json"
    tenant_root = Path(data_dir).resolve() / "tenants" / str(UUID(str(tenant_id))) / "intel"
    if not path.resolve().is_relative_to(tenant_root):
        raise ValueError("resolved trend report path escapes tenant intel directory")
    return path


def save_trend_report(data_dir: Path, tenant_id: UUID, slug: str, report: TrendReport) -> Path:
    """Atomically write the trend report into the tenant's intel/trends directory."""
    path = _trend_report_path(data_dir, tenant_id, slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False) as stream:
        json.dump(report.to_dict(), stream, indent=2, ensure_ascii=False)
        stream.close()
        Path(stream.name).replace(path)
    return path


def load_trend_report(data_dir: Path, tenant_id: UUID, slug: str) -> TrendReport | None:
    """Read only the requested tenant's trend report, returning None if absent or invalid."""
    path = _trend_report_path(data_dir, tenant_id, slug)
    try:
        return TrendReport.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


def delete_trend_report(data_dir: Path, tenant_id: UUID, slug: str) -> bool:
    """Delete a tenant-scoped trend report if present. Returns True if a report file existed."""
    path = _trend_report_path(data_dir, tenant_id, slug)
    existed = path.exists()
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass
    return existed
