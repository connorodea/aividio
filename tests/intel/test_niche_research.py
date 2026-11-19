"""Unit tests for video_studio.intel.niche_research."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from video_studio.intel import niche_research as nr
from video_studio.providers.base import ProviderError


class _MapSuggestProvider:
    name = "map_suggest"

    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self._mapping = mapping

    def suggest(self, seed: str, *, lang: str = "en") -> list[str]:
        return list(self._mapping.get(seed, []))


class _FixedDemandProvider:
    name = "fixed_demand"

    def __init__(self, by_keyword: dict[str, list[float]]) -> None:
        self._by_keyword = by_keyword

    def fetch_trend(self, keyword: str, *, geo: str = "US", timeframe: str = "past_12_months") -> dict[str, Any]:
        vals = self._by_keyword.get(keyword)
        if vals is None:
            raise ProviderError("missing trend", retryable=True)
        return {"granularity": "week", "series": [{"value": v, "partial": False} for v in vals]}

    def fetch_related_queries(self, keyword: str, *, geo: str = "US") -> list[str]:
        return []


class TestPureExpansionAndScoring:
    def test_normalize_and_expand_topics(self) -> None:
        assert nr.normalize_topic("  Dovetail & Mortise! ") == "dovetail mortise"
        assert nr.normalize_topic("!!!") == ""

        expanded = nr.expand_topics(
            {
                "chisels": ["  ", "Sharpening bench chisels fast", "hand plane setup"],
                "planes": ["Hand Plane Setup", "flattening workbench top"],
            }
        )
        by_name = dict(expanded)
        assert by_name["Sharpening bench chisels fast"] == 0
        # Best rank across seeds wins (rank 0 under 'planes'), keeping first seen display casing
        assert by_name["hand plane setup"] == 0
        assert "Hand Plane Setup" not in by_name

    def test_is_forbidden_whole_word_matching(self) -> None:
        assert nr.is_forbidden("the politics of timber", ["politics"]) is True
        assert nr.is_forbidden("warmth of cherry wood", ["war"]) is False
        assert nr.is_forbidden("!!!", ["war"]) is False

    def test_rpm_boost_uses_caller_terms(self) -> None:
        terms = {"budget", "beginner", "workshop setup"}
        assert nr.rpm_boost("beginner budget workshop setup guide", terms, boost_cap=2) == 2
        assert nr.rpm_boost("beginner budget workshop setup guide", terms, boost_cap=5) == 3
        assert nr.rpm_boost("hand cut dovetails", terms) == 0
        assert nr.rpm_boost("beginner budget", terms, boost_cap=0) == 0

    def test_specificity_score(self) -> None:
        assert nr.specificity_score("how to sharpen bench chisels fast") == 1.0
        assert nr.specificity_score("chisels") == pytest.approx(0.25)
        assert nr.specificity_score(" ".join(["word"] * 20)) == 0.0
        assert nr.specificity_score("!!!") == 0.0
        with pytest.raises(ValueError, match="ideal word bounds"):
            nr.specificity_score("valid topic", ideal_low=8, ideal_high=4)

    def test_score_and_rank_topics_deterministic(self) -> None:
        cfg = nr.ScoringConfig(high_value_terms=frozenset({"budget", "tooling"}))
        high = nr.score_topic("best budget tooling for small shops", 0, scoring=cfg)
        low = nr.score_topic("plain wood", 4, scoring=cfg)
        assert high > low

        candidates = [
            ("beta delta gamma epsilon", 0),
            ("alpha delta gamma epsilon", 0),
            ("forbidden phrase in title", 0),
            ("already used topic here", 0),
        ]
        ranked = nr.rank_topics(
            candidates,
            forbidden=["forbidden phrase"],
            blocked={"already used topic here"},
            scoring=cfg,
        )
        assert [t for t, _ in ranked] == ["alpha delta gamma epsilon", "beta delta gamma epsilon"]


class TestStateAndOrchestration:
    def test_blocked_topics_and_persistence(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)

        nr.record_topic(tmp_path, tid, "shop", "Hand Plane Tuning!", now - timedelta(days=5))
        nr.record_topic(tmp_path, tid, "shop", "Old Router Jig", now - timedelta(days=45))
        used = nr.load_used_topics(tmp_path, tid, "shop")
        used["corrupt"] = "not-a-timestamp"

        assert nr.blocked_topics(used, 30, now) == {"hand plane tuning"}
        assert nr.blocked_topics(used, 0, now) == set()

        with pytest.raises(ValueError, match="alphanumeric"):
            nr.record_topic(tmp_path, tid, "shop", "!!!", now)

        nr.save_competitor_seeds(tmp_path, tid, "shop", ["Outlier One", "Outlier Two", "Outlier Three"])
        assert nr.competitor_state_path(tmp_path, tid, "shop").is_file()
        assert nr.competitor_seeds(tmp_path, tid, "shop", limit=2) == ["Outlier One", "Outlier Two"]
        assert nr.competitor_seeds(tmp_path, tid, "shop", limit=0) == []

    def test_research_niche_and_pick_best_topic(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
        channel = {
            "channel": {"slug": "shop", "niche": "hand tool woodworking"},
            "content": {
                "topic_themes": ["chisel sharpening"],
                "forbidden_topics": ["chainsaw"],
                "high_value_terms": ["budget", "starter"],
            },
            "scoring": {"w_demand": 1.0, "w_rpm": 0.8, "w_specificity": 0.3},
            "duplicate_topic_block_days": 30,
        }
        suggest = _MapSuggestProvider(
            {
                "chisel sharpening": [
                    "chisel sharpening on a budget starter kit",
                    "chainsaw sharpening tips",
                ],
                "hand tool woodworking": ["hand tool woodworking bench height guide"],
                "Mined Outlier": ["mined outlier budget starter layout"],
            }
        )
        ranked = nr.research_niche(channel, provider=suggest, now=now)
        names = [t for t, _ in ranked]
        assert "chainsaw sharpening tips" not in names
        assert names[0] == "chisel sharpening on a budget starter kit"

        # Competitor seed expansion + opt-in demand validation
        nr.save_competitor_seeds(tmp_path, tid, "shop", ["Mined Outlier"])
        demand_prov = _FixedDemandProvider(
            {
                "chisel sharpening on a budget starter kit": [10.0, 8.0, 5.0],
                "mined outlier budget starter layout": [85.0, 90.0, 95.0],
                "hand tool woodworking bench height guide": [40.0, 42.0, 44.0],
            }
        )
        winner = nr.pick_best_topic(
            channel,
            provider=suggest,
            demand_provider=demand_prov,
            validate_demand=True,
            validate_top=3,
            use_competitors=True,
            data_dir=tmp_path,
            tenant_id=tid,
            now=now,
        )
        assert winner == "mined outlier budget starter layout"

    def test_pick_best_topic_opt_in_guards_and_empty_results(self) -> None:
        ch = {"channel": {"slug": "shop"}, "content": {"topic_themes": ["chisels"]}}
        with pytest.raises(ValueError, match="use_competitors=True"):
            nr.pick_best_topic(ch, use_competitors=True)

        with pytest.raises(ProviderError) as exc_info:
            nr.pick_best_topic(
                ch,
                provider=_MapSuggestProvider({"chisels": ["chisel angle guide"]}),
                validate_demand=True,
            )
        assert exc_info.value.retryable is False

        assert nr.pick_best_topic(ch, provider=_MapSuggestProvider({})) is None
        assert nr.validate_ranked([], demand_provider=_FixedDemandProvider({})) == ([], {}, [])
