from __future__ import annotations

import pytest

import monid_client
import topic_demand as td


def item(values, *, partial_last=True, granularity="week", stale=False) -> dict:
    """A trend item in the exact shape api.kadec0.xyz /v1/trend returns."""
    series = [{"date": f"2026-01-{i + 1:02d}", "value": v, "partial": False}
              for i, v in enumerate(values)]
    if series and partial_last:
        series[-1]["partial"] = True
    return {"type": "google_trend", "keyword": "k", "granularity": granularity,
            "points": len(series), "stale": stale, "series": series}


class TestFirstItem:
    def test_unwraps_items_envelope(self):
        assert td.first_item({"count": 1, "items": [{"series": []}]}) == {"series": []}

    def test_already_unwrapped_passes_through(self):
        payload = {"series": [{"value": 1}]}
        assert td.first_item(payload) == payload

    @pytest.mark.parametrize("payload", [{}, {"items": []}, {"items": "x"}, None, []])
    def test_unusable_is_empty(self, payload):
        assert td.first_item(payload) == {}


class TestSeriesValues:
    def test_drops_the_trailing_partial_bucket(self):
        # The real trap: a live "shadow work" series ended 50, 50, 43(partial).
        assert td.series_values(item([50, 50, 43])) == [50.0, 50.0]

    def test_include_partial_keeps_it(self):
        assert td.series_values(item([50, 50, 43]), include_partial=True) == \
            [50.0, 50.0, 43.0]

    def test_skips_malformed_points(self):
        it = item([10, 20], partial_last=False)
        it["series"] += [{"date": "x"}, "not a dict", {"value": "abc"}]
        assert td.series_values(it) == [10.0, 20.0]

    @pytest.mark.parametrize("payload", [{}, {"series": "x"}, {"series": []}])
    def test_no_series_is_empty(self, payload):
        assert td.series_values(payload) == []


class TestRelatedTerms:
    def test_string_list(self):
        assert td.related_terms({"queries": ["a", " b ", ""]}) == ["a", "b"]

    def test_dict_list_under_any_key(self):
        assert td.related_terms({"related": [{"query": "shadow work"},
                                             {"title": "jung"},
                                             {"nothing": 1}]}) == ["shadow work", "jung"]

    def test_unknown_shape_is_empty(self):
        assert td.related_terms({"other": 1}) == []
        assert td.related_terms({}) == []


class TestDemandScore:
    def test_averages_the_recent_window(self):
        assert td.demand_score([0] * 20 + [50, 60, 70, 80], window=4) == \
            pytest.approx(65.0)

    def test_shorter_than_window_uses_what_exists(self):
        assert td.demand_score([40, 60], window=8) == pytest.approx(50.0)

    def test_empty_is_zero(self):
        assert td.demand_score([]) == 0.0


class TestTrendSlope:
    def test_rising_series_is_positive(self):
        assert td.trend_slope([10, 20, 30, 40, 50]) > 0.5

    def test_falling_series_is_negative(self):
        assert td.trend_slope([50, 40, 30, 20, 10]) < -0.5

    def test_flat_series_is_zero(self):
        assert td.trend_slope([50] * 10) == pytest.approx(0.0)

    def test_clamped_to_one(self):
        assert td.trend_slope([1, 10, 100, 1000]) <= 1.0

    def test_symmetric(self):
        assert td.trend_slope([10, 20, 30, 40]) == pytest.approx(
            -td.trend_slope([40, 30, 20, 10]))

    def test_unknown_direction_reads_neutral_not_negative(self):
        # One point, no points, and an all-zero series must never look like decline.
        assert td.trend_slope([]) == 0.0
        assert td.trend_slope([42]) == 0.0
        assert td.trend_slope([0, 0, 0]) == 0.0

    def test_only_the_window_counts(self):
        rising_tail = [100, 90, 80] + [10, 20, 30, 40]
        assert td.trend_slope(rising_tail, window=4) > 0


class TestMetrics:
    def test_reports_demand_slope_and_provenance(self):
        got = td.metrics(item([10, 20, 30, 40, 99]))
        assert got["buckets"] == 4                       # partial dropped
        assert got["granularity"] == "week"
        assert got["stale"] is False
        assert got["slope"] > 0

    def test_empty_item(self):
        assert td.metrics({}) == {"demand": 0.0, "slope": 0.0, "buckets": 0,
                                  "granularity": None, "stale": False}


class TestBlendScore:
    def test_unmeasured_leaves_the_base_untouched(self):
        assert td.blend_score(1.5, None) == 1.5
        assert td.blend_score(1.5, {}) == 1.5

    def test_high_demand_raises_the_score(self):
        assert td.blend_score(1.0, {"demand": 100.0, "slope": 0.0}) == \
            pytest.approx(1.0 + td.W_DEMAND)

    def test_rising_beats_falling_at_equal_demand(self):
        rising = td.blend_score(1.0, {"demand": 50.0, "slope": 0.5})
        falling = td.blend_score(1.0, {"demand": 50.0, "slope": -0.5})
        assert rising > falling

    def test_out_of_range_inputs_are_clamped(self):
        assert td.blend_score(0.0, {"demand": 900.0, "slope": 9.0}) == \
            pytest.approx(td.W_DEMAND + td.W_SLOPE)

    def test_missing_keys_are_treated_as_zero(self):
        assert td.blend_score(2.0, {"buckets": 5}) == pytest.approx(2.0)


class TestFetchers:
    def test_trend_fetch_sends_the_documented_params(self, monkeypatch):
        seen = {}

        def fake_call(provider, endpoint, *, query=None, **kw):
            seen.update(provider=provider, endpoint=endpoint, query=query, kw=kw)
            return {"items": [item([1, 2, 3])]}

        monkeypatch.setattr(monid_client, "call", fake_call)
        got = td.fetch_trend("shadow work", geo="GB")
        assert got["granularity"] == "week"
        assert seen["endpoint"] == td.TREND_ENDPOINT
        assert seen["query"] == {"keyword": "shadow work", "geo": "GB",
                                 "timeframe": td.DEFAULT_TIMEFRAME}
        # Waits are bounded and the series is cached hard.
        assert seen["kw"]["wait_s"] == td.WAIT_S
        assert seen["kw"]["ttl_s"] == td.CACHE_TTL_S

    def test_related_fetch_returns_terms(self, monkeypatch):
        monkeypatch.setattr(monid_client, "call",
                            lambda *a, **kw: {"items": [{"queries": ["shadow work"]}]})
        assert td.fetch_related_queries("jung") == ["shadow work"]


class TestMeasure:
    def test_measures_each_topic(self):
        got, errors = td.measure(["a", "b"],
                                 provider=lambda t, **kw: item([10, 20, 30, 40]))
        assert set(got) == {"a", "b"} and errors == []
        assert got["a"]["buckets"] == 3

    def test_a_failure_is_absent_not_zeroed(self):
        # Absent means "unknown" and blend_score leaves it alone; a zero would
        # actively demote a topic we simply could not price.
        def provider(topic, **kw):
            if topic == "bad":
                raise monid_client.MonidError("outage")
            return item([10, 20, 30, 40])

        got, errors = td.measure(["good", "bad"], provider=provider)
        assert set(got) == {"good"}
        assert "bad" not in got
        assert any("outage" in e for e in errors)

    def test_empty_series_counts_as_unmeasured(self):
        got, errors = td.measure(["a"], provider=lambda t, **kw: {})
        assert got == {} and "empty" in errors[0]

    def test_call_kwargs_are_forwarded(self):
        seen = {}

        def provider(topic, **kw):
            seen.update(kw)
            return item([1, 2, 3])

        td.measure(["a"], provider=provider, call_kwargs={"cache_dir": "/tmp/x"})
        assert seen["cache_dir"] == "/tmp/x"
        assert seen["geo"] == td.DEFAULT_GEO
