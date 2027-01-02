"""Synthetic network fixtures. No model or credentials required."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from video_studio.intel.outliers import YouTubeDataApiOutlierProvider
from video_studio.scout.discovery import MiniLM, Plan, Scan, Video, economics, research, shortlist, youtube
from video_studio.scout.interface import app_for, dashboard


def encode(texts):
    return np.array([[0.0, 1.0] if t == "Unrelated" else [1.0, 0.0] for t in texts])


def fake(request):
    if request.url.host == "itunes.apple.com":
        return httpx.Response(
            200,
            json={
                "results": [
                    dict(
                        trackId=i,
                        trackName="Urban gardening",
                        artistName=str(i),
                        price=price,
                        currency="USD",
                        trackViewUrl=f"https://example.org/{i}",
                        genres=[genre],
                    )
                    for i, (price, genre) in enumerate(
                        [(1, "Nonfiction"), (2, "Crafts"), (0, "Crafts"), (5, "Fantasy")]
                    )
                ]
            },
        )
    assert request.url.params["search"] == '"urban gardening"'
    return httpx.Response(
        200,
        json={
            "data": [
                dict(
                    name=name,
                    channel={"url": str(i)},
                    views=i * 100,
                    publishedAt=datetime.now(UTC).isoformat(),
                    url=f"https://example.org/v{i}",
                )
                for i, name in enumerate(["Balcony", "Planters", "Soil", "Unrelated"])
            ]
        },
    )


@pytest.fixture
def scan():
    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        return research("gardening", 5, c, encode)


def test_discover_replay_and_filter(scan):
    rows = shortlist([scan], encode, Plan())
    r = rows[0]
    assert len(rows) == 1 and r["name"] == "urban gardening"
    assert r["authors"] == 2 and r["qualified"]
    assert r["channels"] == 3 and r["median"] == 100
    assert r["entrant_median"] is None and r["prior"] == 0
    assert shortlist([Scan.model_validate_json(scan.model_dump_json())], encode, Plan()) == rows
    assert not shortlist([scan], encode, Plan(min_views=101))[0]["qualified"]
    assert not shortlist([scan], encode, Plan(budget=1))[0]["qualified"]


def test_scoring_independent_of_views_and_revenue(scan):
    original = shortlist([scan], encode, Plan())[0]
    scan.videos["urban gardening"] = []
    row = shortlist([scan], encode, Plan(receipts=1000))[0]
    assert original["score"] == row["score"]
    assert not row["qualified"] and row["median"] is None and row["gaps"]
    assert economics(2, Plan()) == {"cost": 688, "profit": -688, "margin": None}
    assert economics(2, Plan(receipts=1000))["margin"] == 31.2


def test_youtube_creation_fixture(scan):
    def handler(r):
        assert r.headers["X-Goog-Api-Key"] == "fixture"
        items = {
            "search": [{"id": {"videoId": "v"}}],
            "videos": [
                dict(
                    id="v",
                    statistics={"viewCount": "231"},
                    contentDetails={"duration": "PT1M"},
                    snippet=dict(channelId="abc", publishedAt=scan.collected.isoformat(), title="Urban gardening"),
                )
            ],
            "channels": [dict(id="abc", snippet={"publishedAt": (scan.collected - timedelta(days=30)).isoformat()})],
        }
        return httpx.Response(200, json={"items": items[r.url.path.split("/")[-1]]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = YouTubeDataApiOutlierProvider("fixture", client=client, single_page=True)
        scan.videos["urban gardening"] = youtube(provider, "urban gardening")
        assert shortlist([scan], encode, Plan())[0]["entrant_median"] == 231
        assert provider.quota_units_used == 102


def test_web_live_offline_and_escaping():
    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        web = TestClient(app_for([], Plan(), c, encode, 5), base_url="http://localhost")
        assert web.post("/research", json={"topic": "gardening"}).json()[0]["qualified"]
        assert web.post("/research", json={"topic": "..."}).status_code == 422
        assert web.get("/", headers={"host": "other.example"}).status_code == 400
    offline = TestClient(app_for([], Plan(), None, encode, 5), base_url="http://localhost")
    assert offline.post("/research", json={"topic": "gardening"}).status_code == 403
    assert "</script><img" not in dashboard([{"name": "</script><img"}], Plan())
    with pytest.raises(ValueError):
        Video(title="x", channel="y", published=datetime.now(UTC), views=1, url="javascript:alert(1)")


def test_missing_model_never_fetches(tmp_path: Path):
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    with pytest.raises(ValueError, match="--live"):
        MiniLM(tmp_path)
