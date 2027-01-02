"""Network replies and AI output here are synthetic fixtures, never research inputs."""

from datetime import date
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.intel.outliers import YouTubeDataApiOutlierProvider
from video_studio.scout.business import Assumptions, analogues, audience, candidates, cost, observations, rank, score
from video_studio.scout.collection import Interest, channel_sample, collect, month
from video_studio.scout.comparison import channel_notes, result
from video_studio.scout.niches import ScoutNiche, ScoutReport

ROOT = Path(__file__).parents[1] / "docs/scout/research"
PARAMS = Assumptions.model_validate_json((ROOT / "model.json").read_bytes())


def test_reproduce_offline(monkeypatch, capsys):
    def fail(*args, **kwargs):
        pytest.fail("unexpected HTTP")

    monkeypatch.setattr(httpx.Client, "send", fail)
    assert cli.main(["scout-business", str(ROOT)]) == 0
    output = capsys.readouterr().out
    assert output == (ROOT / "report.md").read_text()
    assert output.count("https://wikimedia.org/") == len(candidates(ROOT)) >= 30
    assert output.count("· top 10") == 2
    assert output.count("Review priority") == 6
    for block in output.split("\n\n"):
        if block.startswith("|"):
            assert len({line.count("|") for line in block.splitlines()}) == 1


def test_scenarios_and_independent_weights():
    rows = candidates(ROOT)
    c = rows[0]
    assert cost(c, PARAMS, "owned") == 688
    assert cost(c, PARAMS, "managed") == 898
    assert cost(c, PARAMS, "managed", 1.5) == 1283
    assert result(1500, 898) == "602.00 (40.1%)"
    assert result(0, 688) == "-688.00 (n/a)"
    changed = PARAMS.model_copy(update={"fee": 400, "managed": {"fit": 1}})
    assert rank(rows, changed, "owned") == rank(rows, PARAMS, "owned")
    assert score(c, changed, "managed") == 100
    with pytest.raises(ValueError):
        score(c, PARAMS.model_copy(update={"owned": {"ads": 0}}), "owned")


def test_validation(tmp_path):
    rows = candidates(ROOT)
    (tmp_path / "interest.json").write_text("{}")
    with pytest.raises(ValueError, match="common"):
        observations(tmp_path, rows)
    with pytest.raises(ValueError):
        Assumptions.model_validate({**PARAMS.model_dump(), "managed": {"views": 100}})
    with pytest.raises(ValueError):
        Interest(collected=date(2024, 12, 31), start=date(2023, 1, 1), views=[0] * 24)


@pytest.mark.parametrize("partial", [True, False])
def test_wiki_calendar_fixture(partial):
    def handler(request):
        assert request.url.path.endswith("/20230301/20250228")
        items = [{"timestamp": month(2023 * 12 + 2 + i) + "00", "views": i} for i in range(24 - int(partial))]
        return httpx.Response(200, json={"items": items})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if partial:
            with pytest.raises(ValueError, match="Incomplete"):
                collect(client, "Fixture", date(2023, 3, 1))
        else:
            d = collect(client, "Fixture", date(2023, 3, 1))
            assert audience(d) == (17.5, "+218.2%")
            assert analogues({"A": d, "B": d}) == {"A": "B", "B": "A"}


def test_youtube_fixture():
    def handler(request):
        assert request.headers["X-Goog-Api-Key"] == "fixture"
        resource = request.url.path.split("/")[-1]
        items = {
            "search": [{"id": {"videoId": k}} for k in "abc"],
            "videos": [
                {
                    "id": k,
                    "snippet": {"channelId": k, "publishedAt": "2025-12-20"},
                    "contentDetails": {"duration": "PT4M"},
                    "statistics": {"viewCount": str(n)},
                }
                for k, n in zip("abc", [50, 200, 100], strict=True)
            ],
            "channels": [
                {"id": "a", "snippet": {"publishedAt": "2020-01-01T00:00:00Z"}},
                {"id": "b", "snippet": {"publishedAt": "2025-04-01T00:00:00Z"}},
            ],
        }
        return httpx.Response(200, json={"items": items[resource]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = YouTubeDataApiOutlierProvider("fixture", client=client, single_page=True)
        sample = channel_sample(provider, "fixture", date(2026, 1, 1))
        assert [v["recent"] for v in sample["videos"]] == [False, True, None]
        assert "median views 200" in " ".join(channel_notes(sample))
        assert provider.quota_units_used == 102


def test_ai_fixture(monkeypatch, capsys):
    def fake(topic, **kwargs):
        ev = kwargs["evidence"]
        assert ev[0].url.startswith("https://wikimedia.org/")
        return ScoutReport(
            topic=topic,
            evidence_supplied=True,
            niches=[
                ScoutNiche(name="Ledger repair", format="diagram", why="", evidence=ev[:1]),
                ScoutNiche(name="Unlinked", format="", why=""),
                ScoutNiche(name="Ambiguous", format="", why="", evidence=ev[:2]),
            ],
        )

    monkeypatch.setattr("video_studio.scout.niches.run_scout", fake)
    assert cli.main(["scout-business", str(ROOT), "--ai", "workflows"]) == 0
    output = capsys.readouterr().out
    assert output.startswith((ROOT / "report.md").read_text())
    assert "Ledger repair" in output and "Unlinked" not in output and "Ambiguous" not in output
