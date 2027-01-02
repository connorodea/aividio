"""YouTube-only evidence from Intel's API client or dated US chart exports."""

import csv
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from video_studio.intel.niche_research import normalize_topic
from video_studio.intel.outliers import YouTubeDataApiOutlierProvider


class Video(BaseModel):
    video_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{11}$")
    title: str
    channel: str = Field(min_length=1)
    channel_title: str
    views: int = Field(ge=0)
    published: AwareDatetime
    observed: date
    created: AwareDatetime | None = None
    tags: list[str]
    sponsor: bool
    affiliate: bool

    def evidence(self):
        return dict(
            **self.model_dump(mode="json", exclude={"tags"}), url=f"https://www.youtube.com/watch?v={self.video_id}"
        )


class Suggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str
    refs: list[int]
    rationale: str
    format: str
    workflow: str
    effort: Literal["light", "standard", "intensive"]
    offer: str
    sponsors: str
    risk: str


class Scan(BaseModel):
    model: str = "Legacy scan"
    suggestions: dict[str, Suggestion] = Field(default_factory=dict)
    seed: str
    collected: date
    source: Literal["YouTube Data API", "YouTube US chart"]
    videos: dict[str, list[Video]]


def signals(description: str, tags: list[str]) -> dict:
    """Literal disclosure phrases are hints. Never store full descriptions."""
    return dict(
        sponsor=bool(
            re.search(r"\b(?:sponsored by|for sponsoring (?:this|today)|paid partnership with)\b", description, re.I)
        ),
        affiliate=bool(
            re.search(r"\b(?:affiliate links?|affiliate commission|earn a commission)\b", description, re.I)
        ),
        tags=list(dict.fromkeys(normalize_topic(t) for t in tags if t and t != "[None]"))[:40],
    )


class Live:
    source = "YouTube Data API"

    def __init__(self, provider: YouTubeDataApiOutlierProvider):
        self.provider = provider

    @property
    def collected(self):
        return datetime.now(UTC).date()

    def search(self, seed: str) -> list[Video]:
        ids = self.provider.search_videos(seed, max_results=50, order="relevance")
        metadata = self.provider.video_metadata(ids)
        dates = self.provider.channel_creation_dates([v.channel_id for v, _ in metadata.values()])
        return [
            Video(
                video_id=v.video_id,
                title=v.title,
                channel=v.channel_id,
                channel_title=v.channel_title,
                views=v.views,
                published=v.published_at,
                created=dates.get(v.channel_id),
                observed=self.collected,
                **signals(snippet.get("description") or "", snippet.get("tags") or []),
            )
            for v, snippet in metadata.values()
        ]


class Chart:
    """Keep the last observation per video within a single chart regime."""

    source = "YouTube US chart"

    def __init__(self, path: Path, start: date, end: date):
        if start > end or not (end <= date(2024, 4, 15) or start >= date(2026, 12, 5)):
            raise ValueError("Choose dates through 2024-04-15 or from 2026-12-05. The chart changed.")
        newest = {}
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                observed = date.fromisoformat(row["trending_date"][:10])
                if not start <= observed <= end:
                    continue
                key = row["video_id"]
                if key not in newest or observed > newest[key][0]:
                    newest[key] = (observed, row)
        if not newest:
            raise ValueError("No chart observations in this period")
        self.collected = max(d for d, _ in newest.values())
        self.index = []
        for observed, r in newest.values():
            v = Video(
                video_id=r["video_id"],
                title=r["title"],
                channel=r["channelId"],
                channel_title=r["channelTitle"],
                views=r["view_count"],
                published=r["publishedAt"],
                observed=observed,
                **signals(r["description"], r["tags"].split("|")),
            )
            self.index.append((" " + " | ".join([normalize_topic(v.title), *v.tags]) + " ", v))

    def search(self, seed: str) -> list[Video]:
        term = f" {normalize_topic(seed)} "
        return [v for text, v in self.index if term in text]
