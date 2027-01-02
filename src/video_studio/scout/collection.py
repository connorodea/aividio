"""Opt-in public data adapters. No credentials or disk state in this module."""

from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, NonNegativeInt, model_validator

from video_studio.intel.outliers import YouTubeDataApiOutlierProvider


def month(index: int) -> str:
    year, offset = divmod(index, 12)
    return f"{year:04}{offset + 1:02}01"


class Interest(BaseModel):
    collected: date
    start: date
    views: list[NonNegativeInt] = Field(min_length=24, max_length=24)

    @model_validator(mode="after")
    def check_dates(self):
        index = self.start.year * 12 + self.start.month - 1
        if self.start.day != 1 or date.fromisoformat(month(index + 24)) > self.collected:
            raise ValueError("Expected 24 complete calendar months before collection")
        return self


def source(article: str, start: date) -> str:
    index = start.year * 12 + start.month - 1
    end = date.fromisoformat(month(index + 24)) - timedelta(days=1)
    return (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia.org/"
        f"all-access/user/{quote(article, safe='')}/monthly/{month(index)}/{end:%Y%m%d}"
    )


def collect(client: httpx.Client, article: str, start: date) -> Interest:
    index = start.year * 12 + start.month - 1
    today = datetime.now(UTC).date()
    if start.day != 1 or month(index + 24) > today.strftime("%Y%m%d"):
        raise ValueError("Select 24 completed months starting on day one")
    response = client.get(source(article, start))
    response.raise_for_status()
    rows = response.json()["items"]
    if [r["timestamp"] for r in rows] != [month(i) + "00" for i in range(index, index + 24)]:
        raise ValueError(f"Incomplete months for {article}")
    return Interest(start=start, collected=today, views=[r["views"] for r in rows])


def channel_sample(provider: YouTubeDataApiOutlierProvider, query: str, today: date) -> dict:
    """One relevance page. Channel creation is distinct from video upload date."""
    ids = provider.search_videos(query, max_results=25, order="relevance")
    videos = provider.video_details(ids).values()
    dates = provider.channel_creation_dates([v.channel_id for v in videos])
    rows = []
    for v in videos:
        created = dates.get(v.channel_id)
        age = (today - date.fromisoformat(created[:10])).days if created else None
        rows.append(
            dict(
                channel=v.channel_id,
                created=created,
                views=v.views,
                recent=None if age is None else 0 <= age <= 365,
                url=f"https://www.youtube.com/watch?v={v.video_id}",
            )
        )
    return dict(collected=today.isoformat(), query=query, videos=rows)
