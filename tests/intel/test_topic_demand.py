"""Unit tests for video_studio.intel.topic_demand."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from video_studio.intel import topic_demand as td
from video_studio.providers.base import ProviderError


def _trend_item(
    values: list[float],
    *,
    partial_last: bool = True,
    granularity: str = "week",
    stale: bool = False,
) -> dict[str, Any]:
    series = [{"date": f"2026-01-{idx + 1:02d}", "value": val, "partial": False} for idx, val in enumerate(values)]
    if series and partial_last:
        series[-1]["partial"] = True
    return {
        "type": "trend",
        "keyword": "joinery",
        "granularity": granularity,
        "stale": stale,
        "series": series,
    }


class TestPayloadShapingAndPureScores:
    def test_first_item(self) -> None:
        assert td.first_item({"count": 1, "items": [{"series": []}]}) == {"series": []}
        assert td.first_item({"series": [{"value": 10}]}) == {"series": [{"value": 10}]}
        for bad in ({}, {"items": []}, {"items": "bad"}, None, []):
            assert td.first_item(bad) == {}

    def test_series_values_excludes_partial_by_default(self) -> None:
        it = _trend_item([50, 50, 43])
        assert td.series_values(it) == [50.0, 50.0]
        assert td.series_values(it, include_partial=True) == [50.0, 50.0, 43.0]

        it_noisy = _trend_item([10, 20], partial_last=False)
        it_noisy["series"] += [{"date": "x"}, "bad", {"value": "nan_str"}]
        assert td.series_values(it_noisy) == [10.0, 20.0]
        assert td.series_values(None) == []
        assert td.series_values({"series": "nope"}) == []

    def test_related_terms(self) -> None:
        assert td.related_terms({"queries": ["a", " b ", ""]}) == ["a", "b"]
        assert td.related_terms({"related": [{"query": "dovetail"}, {"title": "mortise"}, {"other": 1}]}) == [
            "dovetail",
            "mortise",
        ]
        assert td.related_terms(None) == []
        assert td.related_terms({"unknown": 1}) == []

    def test_demand_score_and_validation(self) -> None:
        assert td.demand_score([0.0] * 10 + [40.0, 60.0, 80.0, 100.0], window=4) == pytest.approx(70.0)
        assert td.demand_score([30.0, 50.0], window=8) == pytest.approx(40.0)
        assert td.demand_score([]) == 0.0
        with pytest.raises(ValueError, match="window"):
            td.demand_score([10.0], window=0)

    def test_trend_slope(self) -> None:
        assert td.trend_slope([10.0, 20.0, 30.0, 40.0, 50.0]) > 0.5
        assert td.trend_slope([50.0, 40.0, 30.0, 20.0, 10.0]) < -0.5
        assert td.trend_slope([50.0] * 8) == pytest.approx(0.0)
        assert td.trend_slope([1.0, 10.0, 100.0, 1000.0]) <= 1.0
        assert td.trend_slope([]) == 0.0
        assert td.trend_slope([42.0]) == 0.0
        assert td.trend_slope([0.0, 0.0, 0.0]) == 0.0
        with pytest.raises(ValueError, match="window"):
            td.trend_slope([10.0, 20.0], window=0)

    def test_metrics_and_blend_score(self) -> None:
        m = td.metrics(_trend_item([10, 20, 30, 40, 99]))
        assert m["buckets"] == 4
        assert m["granularity"] == "week"
        assert m["slope"] > 0

        assert td.blend_score(1.5, None) == 1.5
        assert td.blend_score(1.5, {}) == 1.5
        high = td.blend_score(1.0, {"demand": 100.0, "slope": 0.5}, w_demand=1.2, w_slope=0.4)
        assert high == pytest.approx(1.0 + 1.2 + 0.2)
        with pytest.raises(ValueError, match="demand_scale"):
            td.blend_score(1.0, {"demand": 50.0}, demand_scale=0.0)


class TestMeasureTopicsAndCaching:
    def test_measure_topics_offline_and_expand_related(self) -> None:
        measured, errors = td.measure_topics(["hand planes", "mortise joinery"])
        assert set(measured) == {"hand planes", "mortise joinery"}
        assert errors == []
        related = td.expand_related_queries("hand planes")
        assert len(related) == 4

    def test_requires_both_data_dir_and_tenant_id_for_cache(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="data_dir and tenant_id"):
            td.measure_topics(["chisels"], data_dir=tmp_path)
        with pytest.raises(ValueError, match="data_dir and tenant_id"):
            td.measure_topics(["chisels"], tenant_id=uuid.uuid4())

    def test_tenant_scoped_cache_avoids_duplicate_provider_calls(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        calls = 0

        class CountingProvider:
            name = "counting"

            def fetch_trend(self, keyword: str, *, geo: str = "US", timeframe: str = "past_12_months") -> dict:
                nonlocal calls
                calls += 1
                return _trend_item([20, 30, 40, 50])

            def fetch_related_queries(self, keyword: str, *, geo: str = "US") -> list[str]:
                return []

        t0 = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
        prov = CountingProvider()
        td.measure_topics(["chisels"], provider=prov, data_dir=tmp_path, tenant_id=tid, now=t0, cache_ttl_s=3600)
        td.measure_topics(
            ["chisels"],
            provider=prov,
            data_dir=tmp_path,
            tenant_id=tid,
            now=t0 + timedelta(minutes=10),
            cache_ttl_s=3600,
        )
        assert calls == 1

        # Expired TTL refetches
        td.measure_topics(
            ["chisels"],
            provider=prov,
            data_dir=tmp_path,
            tenant_id=tid,
            now=t0 + timedelta(hours=3),
            cache_ttl_s=3600,
        )
        assert calls == 2

    def test_provider_error_propagates_by_default_and_degrades_when_opted_in(self) -> None:
        class FailingProvider:
            name = "failing"

            def fetch_trend(self, keyword: str, *, geo: str = "US", timeframe: str = "past_12_months") -> dict:
                if keyword == "broken":
                    raise ProviderError("upstream rate limit", retryable=True)
                if keyword == "empty":
                    return {}
                return _trend_item([10, 20, 30, 40])

            def fetch_related_queries(self, keyword: str, *, geo: str = "US") -> list[str]:
                return []

        prov = FailingProvider()
        with pytest.raises(ProviderError) as exc_info:
            td.measure_topics(["broken"], provider=prov)
        assert exc_info.value.retryable is True

        measured, errors = td.measure_topics(
            ["ok", "broken", "empty"],
            provider=prov,
            degrade_on_error=True,
        )
        assert set(measured) == {"ok"}
        assert "broken" not in measured
        assert len(errors) == 2
