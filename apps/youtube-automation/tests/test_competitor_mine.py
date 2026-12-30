from __future__ import annotations

import datetime as dt
import json

import pytest

import competitor_mine as cm
import monid_client


def raw_video(**over) -> dict:
    """An upstream record in the exact shape the tikhub endpoint returns."""
    base = {
        "video_id": "abc123", "title": "Signs Your Darkest Season Is Over",
        "author": "The Shadow Work", "channel_id": "UC4pen",
        "number_of_views": 94124, "video_length": "44:17",
        "published_time": "12 days ago", "type": "NORMAL",
    }
    base.update(over)
    return base


def norm(**over) -> dict:
    """A already-normalised video, for the pure ranking helpers."""
    base = {"video_id": "v", "title": "t", "author": "a", "channel_id": "c",
            "views": 1000, "age_days": 10.0, "duration_s": 600,
            "views_per_day": 100.0}
    base.update(over)
    return base


class TestParseRelativeAge:
    @pytest.mark.parametrize("text,days", [
        ("12 days ago", 12.0),
        ("1 day ago", 1.0),
        ("3 weeks ago", 21.0),
        ("2 years ago", 730.5),
        ("1 month ago", 30.44),
    ])
    def test_common_forms(self, text, days):
        assert cm.parse_relative_age(text) == pytest.approx(days)

    def test_hours_are_fractional_days(self):
        assert cm.parse_relative_age("10 hours ago") == pytest.approx(10 / 24)

    def test_minutes_and_seconds(self):
        assert cm.parse_relative_age("47 minutes ago") == pytest.approx(47 / 1440)
        assert cm.parse_relative_age("30 seconds ago") == pytest.approx(30 / 86400)

    def test_streamed_prefix_is_tolerated(self):
        # Real payloads carry this: "Streamed 3 days ago".
        assert cm.parse_relative_age("Streamed 3 days ago") == pytest.approx(3.0)

    def test_article_counts_as_one(self):
        assert cm.parse_relative_age("a day ago") == pytest.approx(1.0)
        assert cm.parse_relative_age("an hour ago") == pytest.approx(1 / 24)

    def test_case_insensitive(self):
        assert cm.parse_relative_age("5 DAYS AGO") == pytest.approx(5.0)

    @pytest.mark.parametrize("text", ["", "LIVE", "premieres tomorrow", None, 5, "days ago"])
    def test_unreadable_returns_none(self, text):
        assert cm.parse_relative_age(text) is None


class TestParseDuration:
    def test_mm_ss(self):
        assert cm.parse_duration("44:17") == 2657

    def test_hh_mm_ss(self):
        assert cm.parse_duration("2:17:22") == 8242

    def test_short(self):
        assert cm.parse_duration("0:45") == 45

    @pytest.mark.parametrize("text", ["", "LIVE", "44", None, "1:2:3:4", "aa:bb"])
    def test_unreadable_returns_none(self, text):
        assert cm.parse_duration(text) is None


class TestParseViews:
    def test_int_passthrough(self):
        assert cm.parse_views(94124) == 94124

    def test_comma_string(self):
        assert cm.parse_views("1,234,567") == 1234567

    def test_float_truncates(self):
        assert cm.parse_views(12.9) == 12

    @pytest.mark.parametrize("value", [None, "", "no views", True, [], {}])
    def test_unreadable_returns_none(self, value):
        assert cm.parse_views(value) is None


class TestNormalizeVideo:
    def test_computes_views_per_day(self):
        got = cm.normalize_video(raw_video())
        assert got["views_per_day"] == pytest.approx(94124 / 12, rel=1e-3)
        assert got["duration_s"] == 2657
        assert got["age_days"] == pytest.approx(12.0)

    def test_camel_case_id_is_accepted(self):
        got = cm.normalize_video(raw_video(video_id=None, videoId="xyz"))
        assert got["video_id"] == "xyz"

    def test_very_new_video_cannot_divide_to_infinity(self):
        got = cm.normalize_video(raw_video(published_time="1 minute ago",
                                           number_of_views=100))
        # Age is floored at 0.1 days, so the rate is bounded at views/0.1.
        assert got["views_per_day"] == pytest.approx(1000.0)

    @pytest.mark.parametrize("over", [
        {"video_id": None, "videoId": None},
        {"number_of_views": None},
        {"published_time": "LIVE"},
    ])
    def test_unusable_records_are_dropped(self, over):
        assert cm.normalize_video(raw_video(**over)) is None

    def test_non_dict_is_dropped(self):
        assert cm.normalize_video("nope") is None

    def test_missing_duration_still_normalises(self):
        assert cm.normalize_video(raw_video(video_length=""))["duration_s"] is None


class TestKeepVideo:
    def test_keeps_long_recent_video(self):
        assert cm.keep_video(norm(), min_duration_s=120, max_age_days=180) is True

    def test_drops_a_short(self):
        assert cm.keep_video(norm(duration_s=45), min_duration_s=120,
                             max_age_days=180) is False

    def test_drops_stale_video(self):
        assert cm.keep_video(norm(age_days=400.0), min_duration_s=120,
                             max_age_days=180) is False

    def test_unknown_duration_is_kept(self):
        # A missing length is a gap in the record, not evidence of a Short.
        assert cm.keep_video(norm(duration_s=None), min_duration_s=120,
                             max_age_days=180) is True


class TestDedupe:
    def test_keeps_first_of_each_id(self):
        out = cm.dedupe([norm(video_id="a", title="first"),
                         norm(video_id="a", title="second"),
                         norm(video_id="b")])
        assert [v["video_id"] for v in out] == ["a", "b"]
        assert out[0]["title"] == "first"

    def test_empty(self):
        assert cm.dedupe([]) == []


class TestRankVideos:
    def test_sorts_by_views_per_day_desc(self):
        ranked, _ = cm.rank_videos(
            [norm(video_id=str(i), views_per_day=r) for i, r in enumerate([5, 50, 20, 10, 30])],
            threshold=2.0)
        assert [v["views_per_day"] for v in ranked] == [50, 30, 20, 10, 5]

    def test_flags_the_top_of_the_band_as_an_outlier(self):
        ranked, median = cm.rank_videos(
            [norm(video_id=str(i), views_per_day=r) for i, r in enumerate([10, 10, 10, 10, 100])],
            threshold=90.0)
        assert median == 10
        # The multiple is still reported as human-readable context...
        assert ranked[0]["multiple_of_median"] == pytest.approx(10.0)
        # ...but the flag is rank within the age band.
        assert ranked[0]["rank_in_band"] == 1
        assert ranked[0]["is_outlier"] is True
        assert all(v["is_outlier"] is False for v in ranked[1:])

    def test_small_cohort_is_ranked_but_never_flagged(self):
        # Four videos cannot establish a trustworthy baseline.
        ranked, _ = cm.rank_videos(
            [norm(video_id=str(i), views_per_day=r) for i, r in enumerate([1, 1, 1, 100])],
            threshold=2.0)
        assert [v["views_per_day"] for v in ranked][0] == 100
        assert all(v["is_outlier"] is False for v in ranked)

    def test_a_uniform_band_flags_nothing(self):
        # Every video identical: each sits at the 50th percentile, so no video
        # is exceptional. A multiple-of-median rule divided by zero here.
        ranked, median = cm.rank_videos(
            [norm(video_id=str(i), views_per_day=0.0) for i in range(6)], threshold=90.0)
        assert median == 0
        assert all(v["percentile_in_band"] == 50.0 for v in ranked)
        assert all(v["is_outlier"] is False for v in ranked)

    def test_empty(self):
        assert cm.rank_videos([], threshold=2.0) == ([], 0.0)


class TestOutlierSeeds:
    def test_returns_outlier_titles_only(self):
        ranked = [{"title": "winner", "is_outlier": True},
                  {"title": "average", "is_outlier": False}]
        assert cm.outlier_seeds(ranked) == ["winner"]

    def test_skips_blank_titles(self):
        assert cm.outlier_seeds([{"title": "", "is_outlier": True}]) == []

    def test_respects_limit(self):
        ranked = [{"title": f"t{i}", "is_outlier": True} for i in range(20)]
        assert len(cm.outlier_seeds(ranked, limit=3)) == 3


class TestVideosFrom:
    @pytest.mark.parametrize("key", ["videos", "data", "items", "results"])
    def test_finds_the_list_under_any_known_key(self, key):
        assert cm._videos_from({key: [{"video_id": "a"}]}) == [{"video_id": "a"}]

    def test_bare_list_passes_through(self):
        assert cm._videos_from([{"video_id": "a"}]) == [{"video_id": "a"}]

    def test_unknown_shape_is_empty(self):
        assert cm._videos_from({"nothing": 1}) == []
        assert cm._videos_from(None) == []


class TestConfigBlock:
    def test_defaults_when_block_absent(self):
        cfg = cm.config_block({})
        assert cfg["channel_ids"] == [] and cfg["search_seeds"] == []
        assert cfg["outlier_percentile"] == cm.DEFAULT_OUTLIER_PERCENTILE
        assert cfg["min_duration_s"] == cm.DEFAULT_MIN_DURATION_S
        assert cfg["max_age_days"] == cm.DEFAULT_MAX_AGE_DAYS

    def test_reads_configured_values(self):
        cfg = cm.config_block({"competitors": {
            "channel_ids": ["UC1"], "search_seeds": ["jung"],
            "outlier_percentile": 95, "min_duration_s": 300, "max_age_days": 30}})
        assert cfg["channel_ids"] == ["UC1"]
        assert cfg["outlier_percentile"] == 95
        assert cfg["min_duration_s"] == 300
        assert cfg["max_age_days"] == 30


class TestFetchers:
    def test_channel_fetch_forces_english(self, monkeypatch):
        seen = {}

        def fake_call(provider, endpoint, *, query=None, **kw):
            seen.update(provider=provider, endpoint=endpoint, query=query)
            return {"videos": [raw_video()]}

        monkeypatch.setattr(monid_client, "call", fake_call)
        out = cm.fetch_channel_videos("UC1")
        assert out == [raw_video()]
        assert seen["endpoint"] == cm.CHANNEL_VIDEOS_ENDPOINT
        # The upstream default is zh-CN; passing en explicitly is load-bearing.
        assert seen["query"]["language_code"] == "en"
        assert seen["query"]["channel_id"] == "UC1"

    def test_search_fetch_asks_for_this_month(self, monkeypatch):
        seen = {}

        def fake_call(provider, endpoint, *, query=None, **kw):
            seen.update(query=query, endpoint=endpoint)
            return {"videos": []}

        monkeypatch.setattr(monid_client, "call", fake_call)
        cm.fetch_search_videos("carl jung shadow")
        assert seen["endpoint"] == cm.SEARCH_ENDPOINT
        assert seen["query"]["order_by"] == "this_month"
        assert seen["query"]["search_query"] == "carl jung shadow"


class TestMine:
    channel = {"channel": {"slug": "jung-wisdom"},
               "competitors": {"channel_ids": ["UC1", "UC2"],
                               "search_seeds": ["jung shadow"]}}

    def test_merges_sources_dedupes_and_ranks(self):
        def channels(cid, **kw):
            return [raw_video(video_id=f"{cid}-{i}", number_of_views=1000 * (i + 1),
                              published_time="10 days ago") for i in range(3)]

        def search(q, **kw):
            # Overlaps UC1-0 on purpose: search and channel listings do collide.
            return [raw_video(video_id="UC1-0"), raw_video(video_id="s1")]

        got = cm.mine(self.channel, channel_provider=channels, search_provider=search,
                      now=dt.datetime(2026, 9, 22, 12, 0))
        ids = [v["video_id"] for v in got["videos"]]
        assert len(ids) == len(set(ids)) == 7
        assert got["cohort_size"] == 7
        assert got["fetched_at"] == "2026-09-22T12:00:00"
        assert got["errors"] == []

    def test_one_dead_source_does_not_lose_the_others(self):
        def channels(cid, **kw):
            if cid == "UC1":
                raise monid_client.MonidError("endpoint outage")
            return [raw_video(video_id="ok")]

        got = cm.mine(self.channel, channel_provider=channels,
                      search_provider=lambda q, **kw: [])
        assert [v["video_id"] for v in got["videos"]] == ["ok"]
        assert any("UC1" in e and "outage" in e for e in got["errors"])

    def test_every_source_failing_yields_empty_not_an_exception(self):
        def boom(*a, **kw):
            raise monid_client.MonidError("no key configured")

        got = cm.mine(self.channel, channel_provider=boom, search_provider=boom)
        assert got["videos"] == [] and got["outliers"] == [] and got["seeds"] == []
        assert len(got["errors"]) == 3

    def test_filters_shorts_and_stale_videos_out_of_the_cohort(self):
        def channels(cid, **kw):
            return [raw_video(video_id="short", video_length="0:45"),
                    raw_video(video_id="stale", published_time="3 years ago"),
                    raw_video(video_id="good")]

        got = cm.mine({"competitors": {"channel_ids": ["UC1"]}},
                      channel_provider=channels, search_provider=lambda q, **kw: [])
        assert [v["video_id"] for v in got["videos"]] == ["good"]

    def test_surfaces_outliers_and_seeds(self):
        def channels(cid, **kw):
            rows = [raw_video(video_id=str(i), number_of_views=1000,
                              published_time="10 days ago") for i in range(5)]
            rows.append(raw_video(video_id="breakout", title="The Breakout",
                                  number_of_views=100000, published_time="10 days ago"))
            return rows

        got = cm.mine({"competitors": {"channel_ids": ["UC1"], "outlier_percentile": 90}},
                      channel_provider=channels, search_provider=lambda q, **kw: [])
        assert [v["video_id"] for v in got["outliers"]] == ["breakout"]
        assert got["seeds"] == ["The Breakout"]

    def test_call_kwargs_reach_the_providers(self):
        seen = {}

        def channels(cid, **kw):
            seen.update(kw)
            return []

        cm.mine({"competitors": {"channel_ids": ["UC1"]}}, channel_provider=channels,
                search_provider=lambda q, **kw: [], call_kwargs={"ttl_s": 99})
        assert seen == {"ttl_s": 99}


class TestState:
    def test_path_is_under_the_channel_state_dir(self, tmp_path):
        p = cm.state_path("jung-wisdom", root=tmp_path)
        assert p == tmp_path / "channels" / "jung-wisdom" / "state" / "competitors.json"

    def test_write_then_load_round_trips(self, tmp_path):
        path = tmp_path / "state" / "competitors.json"
        cm.write_state(path, {"cohort_size": 3, "videos": []})
        assert cm.load_state(path)["cohort_size"] == 3

    def test_load_missing_is_empty(self, tmp_path):
        assert cm.load_state(tmp_path / "absent.json") == {}

    def test_load_corrupt_is_empty(self, tmp_path):
        path = tmp_path / "c.json"
        path.write_text("{ broken")
        assert cm.load_state(path) == {}

    def test_load_non_object_is_empty(self, tmp_path):
        path = tmp_path / "c.json"
        path.write_text(json.dumps([1, 2]))
        assert cm.load_state(path) == {}


def channel_raw(**over) -> dict:
    """A record from the CHANNEL-VIDEOS endpoint, whose field names differ.

    Verbatim shape from a live call: view_count is the string "615 views",
    duration is "10:42", and there is no channel_id, author or video_length.
    Reading only the search endpoint's spellings dropped all of these silently.
    """
    base = {"video_id": "U8qrFv72Bsc", "title": "The Shadow Work - Q&A Session 2",
            "duration": "10:42", "duration_accessibility": "10 minutes, 42 seconds",
            "view_count": "615 views", "short_view_count": "615 views",
            "published_time": "7 hours ago", "is_live": False, "is_verified": True}
    base.update(over)
    return base


class TestDualPayloadShapes:
    def test_channel_listing_records_normalise(self):
        got = cm.normalize_video(channel_raw())
        assert got is not None
        assert got["views"] == 615
        assert got["duration_s"] == 642
        assert got["age_days"] == pytest.approx(7 / 24, abs=0.01)

    def test_search_records_still_normalise(self):
        got = cm.normalize_video(raw_video())
        assert got["views"] == 94124 and got["duration_s"] == 2657

    def test_both_shapes_mix_in_one_cohort(self):
        videos = [cm.normalize_video(channel_raw()), cm.normalize_video(raw_video())]
        assert all(v is not None for v in videos)

    def test_channel_fetch_stamps_the_channel_id_it_was_given(self, monkeypatch):
        monkeypatch.setattr(monid_client, "call",
                            lambda *a, **kw: {"videos": [channel_raw()]})
        got = cm.fetch_channel_videos("UCwhatever")
        assert got[0]["channel_id"] == "UCwhatever"

    def test_a_record_carrying_its_own_channel_id_is_not_overwritten(self, monkeypatch):
        monkeypatch.setattr(monid_client, "call",
                            lambda *a, **kw: {"videos": [channel_raw(channel_id="UCreal")]})
        assert cm.fetch_channel_videos("UCasked")[0]["channel_id"] == "UCreal"


class TestNormalizeAll:
    def test_reports_the_dropped_count(self):
        usable, dropped = cm.normalize_all([raw_video(), {"junk": 1}, "nope"])
        assert len(usable) == 1 and dropped == 2

    def test_empty_and_none(self):
        assert cm.normalize_all([]) == ([], 0)
        assert cm.normalize_all(None) == ([], 0)


class TestSilentDropIsLoud:
    def test_records_returned_but_none_usable_raises_a_visible_error(self):
        # This is the detector for the bug above: 30 records in, 0 out looked
        # exactly like "that channel has no recent videos".
        got = cm.mine({"competitors": {"channel_ids": ["UC1"]}},
                      channel_provider=lambda cid, **kw: [{"unknown_shape": 1}] * 30,
                      search_provider=lambda q, **kw: [])
        assert got["videos"] == []
        assert any("payload shape may have changed" in e for e in got["errors"])

    def test_a_genuinely_empty_source_is_not_an_error(self):
        got = cm.mine({"competitors": {"channel_ids": ["UC1"]}},
                      channel_provider=lambda cid, **kw: [],
                      search_provider=lambda q, **kw: [])
        assert got["errors"] == []


class TestAgeMatchedBaseline:
    """A single global median across a mixed cohort produced a '3234x outlier'."""

    def _cohort(self):
        # Channel back-catalogue: many old videos at ~2/day.
        old = [norm(video_id=f"old{i}", age_days=20.0, views_per_day=2.0)
               for i in range(40)]
        # Search results: this month's winners, days old and huge.
        new = [norm(video_id=f"new{i}", age_days=2.0, views_per_day=r)
               for i, r in enumerate((40.0, 50.0, 60.0, 20000.0))]
        return old + new

    def test_bucket_medians_only_report_bands_with_enough_videos(self):
        got = cm.bucket_medians(self._cohort())
        assert got["7-30d"] == pytest.approx(2.0)
        assert got["0-3d"] == pytest.approx(55.0)
        assert "90d+" not in got

    def test_a_winner_is_measured_against_its_own_age_band(self):
        ranked, overall = cm.rank_videos(self._cohort(), threshold=90.0)
        top = ranked[0]
        assert top["video_id"] == "new3"
        assert top["age_bucket"] == "0-3d"
        assert top["baseline_scope"] == "age-matched"
        # 20000 / 55 ~= 364x, not 20000/2 = 10000x against the global median.
        assert top["multiple_of_median"] == pytest.approx(20000 / 55, rel=0.01)
        assert overall == pytest.approx(2.0)

    def test_an_old_steady_video_is_not_flagged_by_a_young_cohort(self):
        ranked, _ = cm.rank_videos(self._cohort(), threshold=90.0)
        old = next(r for r in ranked if r["video_id"] == "old0")
        assert old["age_bucket"] == "7-30d"
        assert old["multiple_of_median"] == pytest.approx(1.0)
        assert old["is_outlier"] is False

    def test_the_winner_of_a_four_video_band_is_still_flagged(self):
        # A 90th-percentile threshold could never fire here: with four videos
        # the best one scores 87.5. Rank-in-band does not have that ceiling.
        ranked, _ = cm.rank_videos(self._cohort(), threshold=90.0)
        top = ranked[0]
        assert top["band_size"] == 4
        assert top["percentile_in_band"] == 87.5
        assert top["is_outlier"] is True

    def test_a_bimodal_cohort_flags_a_tenth_of_itself_not_a_third(self):
        # The live failure: multiple-of-median flagged 32 of 92 videos because
        # the median sat in the dead population.
        ranked, _ = cm.rank_videos(self._cohort(), threshold=90.0)
        flagged = [r for r in ranked if r["is_outlier"]]
        assert len(flagged) <= len(ranked) * 0.2
        assert ranked[0]["is_outlier"] is True

    def test_a_thin_band_falls_back_to_the_cohort_median_and_says_so(self):
        videos = [norm(video_id=f"v{i}", age_days=20.0, views_per_day=10.0)
                  for i in range(6)]
        videos.append(norm(video_id="lonely", age_days=200.0, views_per_day=30.0))
        ranked, _ = cm.rank_videos(videos, threshold=90.0)
        lonely = next(r for r in ranked if r["video_id"] == "lonely")
        assert lonely["baseline_scope"] == "cohort"
        assert lonely["multiple_of_median"] == pytest.approx(3.0)

    def test_buckets_are_shared_with_benchmarks_not_duplicated(self):
        import benchmarks
        assert benchmarks.AGE_BUCKETS is cm.AGE_BUCKETS
        assert benchmarks.age_bucket is cm.age_bucket


class TestPercentileRank:
    def test_top_and_bottom(self):
        assert cm.percentile_rank(1000, [1, 2, 3]) == 100.0
        assert cm.percentile_rank(0, [1, 2, 3]) == 0.0

    def test_exactly_average_in_a_uniform_population_reads_fifty(self):
        assert cm.percentile_rank(5, [5, 5, 5, 5]) == 50.0

    def test_empty_population(self):
        assert cm.percentile_rank(1, []) == 0.0

    def test_benchmarks_shares_this_definition(self):
        import benchmarks
        assert benchmarks.percentile_rank(5, [1, 5, 9]) == cm.percentile_rank(5, [1, 5, 9])
