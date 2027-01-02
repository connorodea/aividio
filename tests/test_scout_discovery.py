"""Synthetic YouTube responses only. No credentials or network access."""

import csv
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from video_studio.intel.outliers import YouTubeDataApiOutlierProvider
from video_studio.scout.discovery import MiniLM, Plan, Scan, economics, research, shortlist
from video_studio.scout.interface import app_for, dashboard
from video_studio.scout.youtube import Chart, Live


def encode(texts):
    return np.array([[0.0, 1.0] if t == "Unrelated" else [1.0, 0.0] for t in texts])


@pytest.fixture
def chart(tmp_path):
    path = tmp_path / "chart.csv"
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "video_id,title,publishedAt,channelId,channelTitle,trending_date,tags,view_count,description".split(",")
        )
        for i, desc in enumerate(["Sponsored by Example", "Affiliate links", "No mention", "Sponsored by other"]):
            for day in [24, 20]:
                w.writerow(
                    [
                        f"video{i:06d}",
                        f"Urban gardening {i}" if i != 3 else "Unrelated",
                        "2024-01-01T00:00:00Z",
                        f"channel{i}",
                        "Example",
                        f"2024-01-{day}",
                        "urban gardening",
                        1000 + i * day,
                        desc,
                    ]
                )
    return Chart(path, date(2024, 1, 1), date(2024, 1, 31))


def test_chart_replay_and_filter(chart):
    scan = research("gardening", 5, chart, encode)
    assert scan.collected == date(2024, 1, 24)
    assert "Sponsored by Example" not in scan.model_dump_json()
    rows = shortlist([scan], encode, Plan())
    r = rows[0]
    assert len(rows) == 1 and r["name"] == "urban gardening"
    assert r["disclosing_channels"] == 2 and r["qualified"]
    assert r["channels"] == 3 and r["median"] == 1024
    assert r["affiliate_mentions"] == r["sponsor_mentions"] == 1
    assert r["entrant_median"] is None and r["prior"] == 0
    assert r["videos"][0]["url"].startswith("https://www.youtube.com/watch?v=")
    assert shortlist([Scan.model_validate_json(scan.model_dump_json()), scan], encode, Plan()) == rows
    assert not shortlist([scan], encode, Plan(min_views=1025))[0]["qualified"]
    assert not shortlist([scan], encode, Plan(budget=1))[0]["qualified"]
    with pytest.raises(ValueError, match="chart changed"):
        Chart(Path("unused"), date(2024, 1, 1), date(2026, 12, 30))


def test_disclosures_not_views_drive_commercial_evidence(chart):
    scan = research("gardening", 5, chart, encode)
    original = shortlist([scan], encode, Plan())[0]
    for v in scan.videos["urban gardening"]:
        v.views = 0
    row = shortlist([scan], encode, Plan(receipts=1000))[0]
    assert original["score"] == row["score"]
    assert not row["qualified"] and row["median"] == 0 and row["gaps"]
    for v in scan.videos["urban gardening"]:
        v.affiliate = v.sponsor = False
        v.views = 100000
    assert shortlist([scan], encode, Plan())[0]["score"] == 0
    assert economics(2, Plan()) == {"cost": 688, "profit": -688, "margin": None}
    assert economics(2, Plan(receipts=1000))["margin"] == 31.2


def test_youtube_web_search():
    now = datetime.now(UTC)

    def handler(r):
        assert r.url.host == "www.googleapis.com"
        assert r.headers["X-Goog-Api-Key"] == "fixture"
        items = {
            "search": [{"id": {"videoId": "abcdefghijk"}}],
            "videos": [
                dict(
                    id="abcdefghijk",
                    statistics={"viewCount": "231"},
                    contentDetails={"duration": "PT1M"},
                    snippet=dict(
                        channelId="abc",
                        publishedAt=now.isoformat(),
                        title="Urban gardening",
                        description="Paid partnership with Acme",
                        tags=["urban gardening"],
                    ),
                )
            ],
            "channels": [dict(id="abc", snippet={"publishedAt": (now - timedelta(days=30)).isoformat()})],
        }
        return httpx.Response(200, json={"items": items[r.url.path.split("/")[-1]]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = YouTubeDataApiOutlierProvider("fixture", client=client, single_page=True)
        web = TestClient(app_for([], Plan(), Live(provider), encode, 5), base_url="http://localhost")
        r = web.post("/research", json={"topic": "gardening"}).json()[0]
        assert r["entrant_median"] == 231 and r["source"] == "YouTube Data API"
        assert r["sponsor_mentions"] == 1
        assert provider.quota_units_used == 102


def test_web_archive_offline_and_escaping(chart):
    web = TestClient(app_for([], Plan(), chart, encode, 5), base_url="http://localhost")
    assert web.post("/research", json={"topic": "gardening"}).json()[0]["qualified"]
    assert web.post("/research", json={"topic": "missing"}).status_code == 422
    assert web.get("/", headers={"host": "other.example"}).status_code == 400
    offline = TestClient(app_for([], Plan(), None, encode, 5), base_url="http://localhost")
    assert offline.post("/research", json={"topic": "gardening"}).status_code == 403
    assert "</script><img" not in dashboard([{"name": "</script><img"}], Plan())


def test_missing_model_never_fetches(tmp_path: Path):
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    with pytest.raises(ValueError, match="--live"):
        MiniLM(tmp_path)
