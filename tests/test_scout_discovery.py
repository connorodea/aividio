"""Synthetic OpenAI and YouTube responses only. No credentials or network access."""

import csv
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from video_studio.scout.discovery import GPT, GPTError, Plan, Scan, economics, research, shortlist
from video_studio.scout.interface import app_for, dashboard
from video_studio.scout.youtube import Chart, Live


def suggestion(refs):
    return dict(
        name="urban gardening",
        refs=refs,
        rationale="For small-space growers",
        format="Diagrams",
        workflow="Animate a planting plan",
        effort="standard",
        offer="Planner",
        sponsors="Garden stores",
        risk="Seasonal interest",
    )


def response(*ideas):
    output = [
        {"type": "reasoning"},
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"niches": ideas})}]},
    ]
    return httpx.Response(200, json={"status": "completed", "output": output})


@pytest.fixture
def gpt(monkeypatch):
    def post(url, *, headers, json, **options):
        assert url == "https://api.openai.com/v1/responses"
        assert headers["Authorization"] == "Bearer mock-openai"
        assert json["model"] == "gpt-6.2-sol" and json["store"] is False
        assert json["text"]["format"]["strict"]
        assert "Sponsored by Example" not in json["input"]
        assert "channel0" not in json["input"]
        return response(suggestion([1, 2, 3] if "Unrelated" in json["input"] else [1]))

    monkeypatch.setattr(httpx, "post", post)
    return GPT("mock-openai")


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


def test_chart_replay_and_filter(chart, gpt):
    scan = research("gardening", 5, chart, gpt)
    assert scan.collected == date(2024, 1, 24)
    assert "Sponsored by Example" not in scan.model_dump_json()
    rows = shortlist([scan], Plan())
    r = rows[0]
    assert len(rows) == 1 and r["name"] == "urban gardening"
    assert r["disclosing_channels"] == 2 and r["qualified"]
    assert r["channels"] == 3 and r["median"] == 1024
    assert r["affiliate_mentions"] == r["sponsor_mentions"] == 1
    assert r["entrant_median"] is None and r["prior"] == 0
    assert r["videos"][0]["url"].startswith("https://www.youtube.com/watch?v=")
    assert shortlist([Scan.model_validate_json(scan.model_dump_json()), scan], Plan()) == rows
    assert not shortlist([scan], Plan(min_views=1025))[0]["qualified"]
    assert not shortlist([scan], Plan(budget=1))[0]["qualified"]
    with pytest.raises(ValueError, match="chart changed"):
        Chart(Path("unused"), date(2024, 1, 1), date(2026, 12, 30))


def test_disclosures_not_views_drive_commercial_evidence(chart, gpt):
    scan = research("gardening", 5, chart, gpt)
    original = shortlist([scan], Plan())[0]
    for v in scan.videos["urban gardening"]:
        v.views = 0
    row = shortlist([scan], Plan(receipts=1000))[0]
    assert original["score"] == row["score"]
    assert not row["qualified"] and row["median"] == 0 and row["gaps"]
    for v in scan.videos["urban gardening"]:
        v.affiliate = v.sponsor = False
        v.views = 100000
    assert shortlist([scan], Plan())[0]["score"] == 0
    assert economics(2, Plan()) == {"cost": 688, "profit": -688, "margin": None}
    assert economics(2, Plan(receipts=1000))["margin"] == 31.2


def test_youtube_web_search(gpt):
    now = datetime.now(UTC)

    def handler(r):
        assert r.url.host == "www.googleapis.com"
        assert r.headers["X-Goog-Api-Key"] == "fixture"
        items = {
            "search": [{"id": {"videoId": "abcdefghijk"}}],
            "videos": [
                dict(
                    id="abcdefghijk",
                    statistics={"viewCount": "231", "likeCount": "21", "commentCount": "2"},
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
            "channels": [
                dict(
                    id="abc",
                    statistics={"subscriberCount": "1200", "viewCount": "20000", "videoCount": "50"},
                    snippet={"publishedAt": (now - timedelta(days=30)).isoformat()},
                )
            ],
        }
        return httpx.Response(200, json={"items": items[r.url.path.split("/")[-1]]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = Live("fixture", client=client, single_page=True)
        web = TestClient(app_for([], Plan(), provider, gpt, 5), base_url="http://localhost")
        r = web.post("/research", json={"topic": "gardening"}).json()[0]
        assert r["entrant_median"] == 231 and r["source"] == "YouTube Data API"
        assert r["engagement"] == 9.96 and r["daily_gain"] is None
        video = r["videos"][0]
        assert (video["subscribers"], video["channel_views"], video["uploads"]) == (1200, 20000, 50)
        assert r["sponsor_mentions"] == 1
        assert provider.quota_units_used == 102


def test_web_archive_offline_and_escaping(chart, gpt):
    web = TestClient(app_for([], Plan(), chart, gpt, 5), base_url="http://localhost")
    assert web.post("/research", json={"topic": "gardening"}).json()[0]["qualified"]
    assert web.post("/research", json={"topic": "missing"}).status_code == 422
    assert web.get("/", headers={"host": "other.example"}).status_code == 400
    offline = TestClient(app_for([], Plan(), None, None, 5), base_url="http://localhost")
    assert offline.post("/research", json={"topic": "gardening"}).status_code == 403
    assert "</script><img" not in dashboard([{"name": "</script><img"}], Plan())


def test_invalid_refs_and_duplicate_videos(monkeypatch, chart, gpt):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: response(suggestion([0, 99]), suggestion([2, 2])))
    rows = shortlist([research("gardening", 5, chart, gpt)], Plan())
    assert len(rows) == 1 and len(rows[0]["videos"]) == 1
    assert not rows[0]["qualified"]


@pytest.mark.parametrize(
    "failure",
    [
        response(suggestion([7])),
        response({**suggestion([1]), "views": 999999}),
        httpx.Response(200, json={"status": "incomplete"}),
        httpx.Response(401, text="private error"),
        httpx.Response(429, text="private error"),
    ],
)
def test_invalid_responses_are_not_retried(monkeypatch, chart, gpt, failure):
    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        return failure

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(GPTError) as error:
        research("gardening", 5, chart, gpt)
    assert "private" not in str(error.value) and len(calls) == 1


def test_cli_opt_in_and_free_replay(chart, gpt, tmp_path, monkeypatch, capsys):
    from video_studio.cli import main

    args = [
        "discover",
        "gardening",
        "--csv",
        str(tmp_path / "chart.csv"),
        "--start",
        "2024-01-01",
        "--end",
        "2024-01-31",
    ]
    monkeypatch.setenv("OPENAI_API_KEY", "mock-openai")
    assert main(args) == 1
    assert "--allow-paid" in capsys.readouterr().err
    saved = str(tmp_path / "scan.json")
    assert main(args + ["--allow-paid", "--save", saved]) == 0
    original = capsys.readouterr().out
    assert "mock-openai" not in Path(saved).read_text()
    assert "gpt-6.2-sol" in original
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("replay must be offline"))
    assert main(["discover", "--replay", saved]) == 0
    assert capsys.readouterr().out == original
    assert main(args + ["--allow-paid"]) == 1
    assert "OPENAI_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("option", ["--save", "--html"])
def test_existing_files_protected_before_any_request(option, tmp_path, monkeypatch, capsys):
    from video_studio.cli import main

    def unexpected(*args, **kwargs):
        pytest.fail("An export conflict must stop the run before any request")

    monkeypatch.setattr(httpx.Client, "send", unexpected)
    path = tmp_path / "existing"
    path.write_text("keep this")
    assert main(["discover", "topic", "--allow-paid", option, str(path)]) == 1
    assert "never overwritten" in capsys.readouterr().err
    assert path.read_text() == "keep this"


def test_dashboard_start_never_runs_research(monkeypatch):
    from video_studio.cli import main
    from video_studio.scout import interface

    opened = []

    def record(rows, plan, source, gpt, limit):
        opened.append((rows, gpt.model))

    monkeypatch.setattr(interface, "serve", record)
    monkeypatch.setenv("OPENAI_API_KEY", "mock-openai")
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **kw: pytest.fail("Unexpected API request"))
    monkeypatch.setattr(
        "video_studio.config.get_settings", lambda: type("Config", (), {"youtube_data_api_key": "fixture"})()
    )
    assert main(["discover", "--allow-paid"]) == 0
    assert opened == [([], "gpt-6.2-sol")]


def test_free_chart_growth_and_finances(chart, monkeypatch):
    from video_studio.scout.screen import Local

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("local must be offline"))
    scan = research("gardening", 5, chart, Local())
    row = shortlist([scan], Plan(monthly_views=200000, rpm=4))[0]
    assert len(row["videos"]) == row["growth_n"] == 3
    assert row["daily_gain"] == 1
    assert row["engagement"] is None
    assert row["concentration"] == 33.3
    assert row["owned"]["profit"] == row["profit"] == 112
    assert row["managed"]["cost"] == 898
    assert row["managed"]["margin"] == 40.1
    assert row["owned"]["position"] == 1


def test_two_screens(chart):
    from video_studio.scout.screen import Local

    scan = research("gardening", 5, chart, Local())
    other = scan.model_copy(deep=True)
    other.videos["guides"] = other.videos.pop("gardening")
    other.suggestions["guides"] = other.suggestions.pop("gardening")
    other.suggestions["guides"].effort = "light"
    for v in other.videos["guides"]:
        v.sponsor = v.affiliate = False
    rows = shortlist([scan, other], Plan(receipts=1000))
    assert min(rows, key=lambda r: r["owned"]["position"])["name"] == "gardening"
    assert min(rows, key=lambda r: r["managed"]["position"])["name"] == "guides"
