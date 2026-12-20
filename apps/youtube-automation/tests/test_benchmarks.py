from __future__ import annotations

import datetime as dt
import json

import pytest

import benchmarks as bm
import competitor_mine
import monid_client


def vid(**over) -> dict:
    """A normalised video, as competitor_mine.normalize_video emits."""
    base = {"video_id": "v", "title": "t", "author": "a", "channel_id": "c",
            "views": 1000, "age_days": 10.0, "duration_s": 2600,
            "views_per_day": 100.0}
    base.update(over)
    return base


def raw(**over) -> dict:
    """An upstream tikhub record."""
    base = {"video_id": "abc", "title": "A Long Form Essay", "author": "Us",
            "channel_id": "UCus", "number_of_views": 1000,
            "video_length": "44:00", "published_time": "10 days ago"}
    base.update(over)
    return base


class TestAgeBucket:
    @pytest.mark.parametrize("age,label", [
        (0.0, "0-3d"), (2.9, "0-3d"), (3.0, "3-7d"), (6.9, "3-7d"),
        (7.0, "7-30d"), (29.9, "7-30d"), (30.0, "30-90d"), (89.9, "30-90d"),
        (90.0, "90d+"), (5000.0, "90d+"),
    ])
    def test_boundaries_are_half_open(self, age, label):
        assert bm.age_bucket(age) == label


class TestCohortBaseline:
    def test_groups_by_age_and_reports_medians(self):
        videos = [vid(age_days=1.0, views_per_day=r) for r in (100, 200, 300)]
        videos += [vid(age_days=50.0, views_per_day=r) for r in (10, 20, 30, 40)]
        got = bm.cohort_baseline(videos)
        assert got["0-3d"]["median"] == 200 and got["0-3d"]["n"] == 3
        assert got["30-90d"]["median"] == 25 and got["30-90d"]["n"] == 4
        assert "7-30d" not in got

    def test_thin_buckets_are_reported_but_marked_unreliable(self):
        got = bm.cohort_baseline([vid(age_days=1.0, views_per_day=500)])
        assert got["0-3d"]["n"] == 1
        assert got["0-3d"]["reliable"] is False

    def test_full_buckets_are_reliable(self):
        videos = [vid(age_days=1.0, views_per_day=i) for i in range(1, 6)]
        assert bm.cohort_baseline(videos)["0-3d"]["reliable"] is True

    def test_skips_malformed_videos(self):
        assert bm.cohort_baseline([{"age_days": "x", "views_per_day": 1},
                                   {"no": "fields"}]) == {}

    def test_empty(self):
        assert bm.cohort_baseline([]) == {}


class TestPercentileRank:
    def test_top_of_the_population(self):
        assert bm.percentile_rank(1000, [1, 2, 3, 4]) == 100.0

    def test_bottom_of_the_population(self):
        assert bm.percentile_rank(0, [1, 2, 3, 4]) == 0.0

    def test_middle(self):
        assert bm.percentile_rank(3, [1, 2, 3, 4, 5]) == pytest.approx(50.0)

    def test_exactly_average_in_a_uniform_population_reads_fifty(self):
        # Not 0 and not 100 — "exactly average" is the honest answer.
        assert bm.percentile_rank(5, [5, 5, 5, 5]) == 50.0

    def test_empty_population(self):
        assert bm.percentile_rank(10, []) == 0.0


class TestCompare:
    cohort = ([vid(video_id=f"c{i}", age_days=1.0, views_per_day=r)
               for i, r in enumerate((100, 200, 300))]
              + [vid(video_id=f"d{i}", age_days=50.0, views_per_day=r)
                 for i, r in enumerate((10, 20, 30))])

    def test_compares_within_the_matching_age_bucket(self):
        ours = [vid(video_id="ours", age_days=1.0, views_per_day=400)]
        row = bm.compare(ours, self.cohort)[0]
        assert row["age_bucket"] == "0-3d"
        assert row["cohort_median"] == 200
        assert row["vs_cohort"] == pytest.approx(2.0)
        assert row["percentile"] == 100.0

    def test_an_old_video_is_not_flattered_by_a_young_cohort(self):
        # 25/day against the 30-90d band (median 20), not the 0-3d band (200).
        ours = [vid(video_id="ours", age_days=50.0, views_per_day=25)]
        row = bm.compare(ours, self.cohort)[0]
        assert row["age_bucket"] == "30-90d"
        assert row["cohort_median"] == 20
        assert row["vs_cohort"] == pytest.approx(1.25)

    def test_an_empty_bucket_yields_no_ratio_rather_than_a_fake_one(self):
        ours = [vid(video_id="ours", age_days=200.0, views_per_day=50)]
        row = bm.compare(ours, self.cohort)[0]
        assert row["vs_cohort"] is None
        assert row["cohort_n"] == 0

    def test_rows_are_sorted_by_rate(self):
        ours = [vid(video_id="slow", views_per_day=1),
                vid(video_id="fast", views_per_day=900)]
        assert [r["video_id"] for r in bm.compare(ours, self.cohort)] == ["fast", "slow"]

    def test_no_videos_of_ours(self):
        assert bm.compare([], self.cohort) == []

    def test_malformed_cohort_entries_are_skipped(self):
        ours = [vid(age_days=1.0, views_per_day=150)]
        rows = bm.compare(ours, self.cohort + [{"bad": 1}])
        assert rows[0]["cohort_n"] == 3


class TestSummarize:
    now = dt.datetime(2026, 9, 22, 16, 30)

    def test_headline_numbers(self):
        rows = [{"vs_cohort": 2.0, "percentile": 90.0, "cohort_n": 3},
                {"vs_cohort": 1.0, "percentile": 50.0, "cohort_n": 3}]
        got = bm.summarize(rows, {"0-3d": {"median": 10}}, slug="s",
                           cohort_size=6, now=self.now)
        assert got["our_videos"] == 2
        assert got["median_vs_cohort"] == pytest.approx(1.5)
        assert got["median_percentile"] == pytest.approx(70.0)
        assert got["at"] == "2026-09-22T16:30:00"
        assert got["slug"] == "s"

    def test_no_videos_still_records_the_baseline(self):
        got = bm.summarize([], {"0-3d": {"median": 500}}, slug="s",
                           cohort_size=9, now=self.now)
        assert got["our_videos"] == 0
        assert got["median_vs_cohort"] is None
        assert got["baseline"]["0-3d"]["median"] == 500
        assert got["cohort_size"] == 9

    def test_rows_without_a_ratio_do_not_poison_the_median(self):
        rows = [{"vs_cohort": None, "percentile": 0.0, "cohort_n": 0},
                {"vs_cohort": 3.0, "percentile": 80.0, "cohort_n": 4}]
        got = bm.summarize(rows, {}, slug="s", cohort_size=4, now=self.now)
        assert got["median_vs_cohort"] == pytest.approx(3.0)
        assert got["median_percentile"] == pytest.approx(80.0)


class TestTrend:
    def test_reports_movement_between_the_last_two_runs(self):
        rows = [{"at": "2026-09-15T00:00:00", "median_vs_cohort": 0.8,
                 "median_percentile": 40.0, "cohort_size": 30},
                {"at": "2026-09-22T00:00:00", "median_vs_cohort": 1.1,
                 "median_percentile": 55.0, "cohort_size": 34}]
        got = bm.trend(rows)
        assert got["since"] == "2026-09-15T00:00:00"
        assert got["median_vs_cohort_delta"] == pytest.approx(0.3)
        assert got["median_percentile_delta"] == pytest.approx(15.0)
        assert got["cohort_size_delta"] == pytest.approx(4)

    def test_a_single_run_has_no_trend(self):
        assert bm.trend([{"at": "x"}]) == {}
        assert bm.trend([]) == {}

    def test_missing_values_yield_none_not_an_error(self):
        rows = [{"at": "a", "median_vs_cohort": None},
                {"at": "b", "median_vs_cohort": 1.0}]
        assert bm.trend(rows)["median_vs_cohort_delta"] is None


class TestLedger:
    def test_append_only_round_trip(self, tmp_path):
        path = tmp_path / "state" / "benchmarks.jsonl"
        bm.append_row(path, {"at": "1", "median_vs_cohort": 1.0})
        bm.append_row(path, {"at": "2", "median_vs_cohort": 2.0})
        rows = bm.load_rows(path)
        assert [r["at"] for r in rows] == ["1", "2"]

    def test_missing_ledger_is_empty(self, tmp_path):
        assert bm.load_rows(tmp_path / "absent.jsonl") == []

    def test_corrupt_lines_are_skipped_not_fatal(self, tmp_path):
        path = tmp_path / "b.jsonl"
        path.write_text('{"at": "good"}\nnot json\n[1,2]\n{"at": "also good"}\n')
        assert [r["at"] for r in bm.load_rows(path)] == ["good", "also good"]

    def test_ledger_path_location(self, tmp_path):
        assert bm.ledger_path("s", root=tmp_path) == \
            tmp_path / "channels" / "s" / "state" / "benchmarks.jsonl"


class TestFetchSide:
    def test_normalises_and_filters(self):
        def fetcher(cid, **kw):
            return [raw(video_id="keep"),
                    raw(video_id="short", video_length="0:30"),
                    raw(video_id="stale", published_time="4 years ago")]

        videos, error = fetch = bm.fetch_side("UC1", fetcher=fetcher,
                                              min_duration_s=120, max_age_days=180,
                                              call_kwargs={})
        assert [v["video_id"] for v in videos] == ["keep"]
        assert error is None

    def test_a_failure_returns_an_error_string_not_an_exception(self):
        def fetcher(cid, **kw):
            raise monid_client.MonidError("outage")

        videos, error = bm.fetch_side("UC1", fetcher=fetcher, min_duration_s=120,
                                      max_age_days=180, call_kwargs={})
        assert videos == [] and "outage" in error


class TestRun:
    channel = {"channel": {"slug": "jung-wisdom", "youtube_channel_id": "UCus"},
               "competitors": {"channel_ids": ["UCrival"]}}

    def test_compares_ours_against_the_cohort(self):
        def fetcher(cid, **kw):
            if cid == "UCus":
                return [raw(video_id="mine", number_of_views=4000,
                            published_time="10 days ago")]
            return [raw(video_id=f"r{i}", number_of_views=1000,
                        published_time="10 days ago") for i in range(4)]

        got = bm.run(self.channel, fetcher=fetcher,
                     now=dt.datetime(2026, 9, 22, 16, 0))
        assert got["our_videos"] == 1 and got["cohort_size"] == 4
        assert got["median_vs_cohort"] == pytest.approx(4.0)
        assert got["errors"] == []

    def test_missing_own_channel_id_still_records_the_baseline(self):
        # The number to beat is the first useful thing about a niche, and a
        # channel that has published nothing still wants it.
        channel = {"channel": {"slug": "s"}, "competitors": {"channel_ids": ["UCrival"]}}

        def fetcher(cid, **kw):
            return [raw(video_id=f"r{i}", published_time="1 day ago") for i in range(4)]

        got = bm.run(channel, fetcher=fetcher)
        assert got["our_videos"] == 0
        assert got["cohort_size"] == 4
        assert got["baseline"]["0-3d"]["n"] == 4
        assert any("youtube_channel_id" in e for e in got["errors"])

    def test_our_channel_failing_does_not_lose_the_cohort(self):
        def fetcher(cid, **kw):
            if cid == "UCus":
                raise monid_client.MonidError("our channel is private")
            return [raw(video_id=f"r{i}") for i in range(3)]

        got = bm.run(self.channel, fetcher=fetcher)
        assert got["cohort_size"] == 3 and got["our_videos"] == 0
        assert any("private" in e for e in got["errors"])

    def test_cohort_is_deduped_across_rival_channels(self):
        channel = {"channel": {"slug": "s"},
                   "competitors": {"channel_ids": ["UC1", "UC2"]}}
        got = bm.run(channel, fetcher=lambda cid, **kw: [raw(video_id="same")])
        assert got["cohort_size"] == 1

    def test_call_kwargs_reach_the_fetcher(self):
        seen = {}

        def fetcher(cid, **kw):
            seen.update(kw)
            return []

        bm.run(self.channel, fetcher=fetcher, call_kwargs={"ttl_s": 11})
        assert seen == {"ttl_s": 11}
