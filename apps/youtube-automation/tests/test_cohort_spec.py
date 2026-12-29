from __future__ import annotations

import datetime as dt
import json

import pytest

import cohort_spec as cs
import monid_client


def segments(n: int, words_each: int = 10, gap: float = 0.0) -> list[dict]:
    out, at = [], 0.0
    for _ in range(n):
        out.append({"start": at, "duration": 4.0, "end": at + 4.0,
                    "text": " ".join(["word"] * words_each)})
        at += 4.0 + gap
    return out


def record(**over) -> dict:
    """A transcript record in the shape the live endpoint returns."""
    base = {
        "video_id": "k9wYj5Uc_Mw", "title": "The Day You Stop Being Nice — Carl Jung",
        "channel_id": "UC4penoXvTD73bQwLvWPcPqQ", "channel_name": "The Shadow Work",
        "duration_seconds": 600, "view_count": 1000, "like_count": 10,
        "published_at": "2026-09-22T15:04:00Z", "is_auto_generated": True,
        "status": "success", "language": "en",
        "transcript": segments(150),        # 1500 words over 600s -> 150 wpm
    }
    base.update(over)
    return base


class TestTranscriptSegments:
    def test_list_payload(self):
        assert len(cs.transcript_segments(record())) == 150

    def test_json_string_payload_is_parsed(self):
        raw = json.dumps([{"start": 0.0, "text": "hello"}])
        assert cs.transcript_segments({"transcript": raw}) == [
            {"start": 0.0, "text": "hello"}]

    @pytest.mark.parametrize("value", [None, "not json", 5, {}, [1, "x", {"no": 1}]])
    def test_unusable_payloads_are_empty(self, value):
        assert cs.transcript_segments({"transcript": value}) == []

    def test_missing_key(self):
        assert cs.transcript_segments({}) == []


class TestWordCountAndWindow:
    def test_word_count(self):
        assert cs.word_count(segments(3, words_each=4)) == 12

    def test_window_selects_by_start_time(self):
        segs = [{"start": 0.0, "text": "hook line"},
                {"start": 45.0, "text": "middle"},
                {"start": 500.0, "text": "close"}]
        assert cs.window_text(segs, 0, 30) == "hook line"
        assert cs.window_text(segs, 400, 600) == "close"

    def test_window_skips_unparseable_starts(self):
        segs = [{"start": "x", "text": "junk"}, {"start": 1.0, "text": "good"}]
        assert cs.window_text(segs, 0, 30) == "good"

    def test_empty_window(self):
        assert cs.window_text([], 0, 30) == ""


class TestTitleSeparator:
    @pytest.mark.parametrize("title,sep", [
        ("The Day You Stop Being Nice — Carl Jung", "—"),
        ("Why Some People Walk Alone | Carl Jung", "|"),
        ("Rubedo : The Final Stage", ":"),
        ("The Shadow Work - Q&A Session 2", "-"),
    ])
    def test_detects_the_convention(self, title, sep):
        assert cs.title_separator(title) == sep

    def test_none_when_unpunctuated(self):
        assert cs.title_separator("Signs Your Darkest Season Is Over") is None

    def test_requires_surrounding_spaces_so_hyphenation_does_not_count(self):
        assert cs.title_separator("A Self-Portrait of the Shadow") is None


class TestVideoMetrics:
    def test_computes_wpm_from_duration_and_words(self):
        got = cs.video_metrics(record())
        assert got["wpm"] == pytest.approx(150.0)
        assert got["words"] == 1500
        assert got["title_separator"] == "—"
        assert got["auto_captions"] is True

    def test_hook_words_counts_only_the_first_30_seconds(self):
        got = cs.video_metrics(record())
        # 4s segments of 10 words: starts at 0,4,...,28 -> 8 segments in [0,30].
        assert got["hook_words"] == 80

    @pytest.mark.parametrize("over", [
        {"duration_seconds": 0},
        {"duration_seconds": None},
        {"duration_seconds": "abc"},
        {"transcript": []},
        {"status": "failed"},
    ])
    def test_unusable_records_are_dropped(self, over):
        assert cs.video_metrics(record(**over)) is None

    def test_non_dict_is_dropped(self):
        assert cs.video_metrics("nope") is None

    def test_missing_status_is_treated_as_success(self):
        rec = record()
        del rec["status"]
        assert cs.video_metrics(rec) is not None


class TestDistribution:
    def test_reports_median_quartiles_and_n(self):
        got = cs.distribution([10, 20, 30, 40, 50])
        assert got["median"] == 30 and got["n"] == 5
        assert got["p25"] <= got["median"] <= got["p75"]

    def test_tight_spread_reads_strict(self):
        # The live cohort's WPM: 134.5, 136.3, 148.2 -> strict.
        assert cs.distribution([134.5, 136.3, 148.2])["strictness"] == "strict"

    def test_wide_spread_reads_loose(self):
        # The same cohort's duration: 642, 2691, 2707 -> loose.
        assert cs.distribution([642, 2691, 2707])["strictness"] == "loose"

    def test_single_value_is_strict(self):
        assert cs.distribution([100])["strictness"] == "strict"

    def test_empty_is_all_none(self):
        got = cs.distribution([])
        assert got == {"median": None, "p25": None, "p75": None, "n": 0,
                       "strictness": None}

    def test_ignores_non_numbers(self):
        assert cs.distribution([10, "x", None, 20])["n"] == 2

    def test_zero_median_does_not_divide_by_zero(self):
        assert cs.distribution([0, 0, 0])["strictness"] == "strict"


class TestDominantSeparator:
    def test_reports_the_convention_and_its_share(self):
        metrics = [{"title_separator": "—"}, {"title_separator": "—"},
                   {"title_separator": "-"}]
        got = cs.dominant_separator(metrics)
        assert got["separator"] == "—" and got["share"] == pytest.approx(0.67, abs=0.01)

    def test_no_convention(self):
        assert cs.dominant_separator([{"title_separator": None}]) == {
            "separator": None, "share": 0.0}

    def test_empty(self):
        assert cs.dominant_separator([])["separator"] is None


class TestBuildCohort:
    def test_assembles_every_distribution(self):
        metrics = [cs.video_metrics(record(video_id=str(i))) for i in range(4)]
        got = cs.build_cohort(metrics, channel=record(),
                              now=dt.datetime(2026, 9, 22, 16, 30))
        assert got["cohort_size"] == 4
        assert got["channel_name"] == "The Shadow Work"
        assert got["built_at"] == "2026-09-22T16:30:00"
        assert got["wpm"]["median"] == pytest.approx(150.0)
        assert got["auto_caption_share"] == 1.0
        assert "narration only" in got["scope"]

    def test_videos_are_sorted_by_views(self):
        metrics = [cs.video_metrics(record(video_id="low", view_count=1)),
                   cs.video_metrics(record(video_id="high", view_count=999))]
        got = cs.build_cohort(metrics)
        assert [v["video_id"] for v in got["videos"]] == ["high", "low"]

    def test_missing_views_do_not_break_sorting(self):
        metrics = [cs.video_metrics(record(video_id="a", view_count=None)),
                   cs.video_metrics(record(video_id="b", view_count=5))]
        assert cs.build_cohort(metrics)["videos"][0]["video_id"] == "b"

    def test_empty_cohort(self):
        got = cs.build_cohort([])
        assert got["cohort_size"] == 0 and got["auto_caption_share"] == 0.0


class TestPromptBlock:
    def test_states_a_target_only_for_strict_parameters(self):
        cohort = cs.build_cohort(
            [cs.video_metrics(record(video_id=str(i), duration_seconds=d,
                                     transcript=segments(150)))
             for i, d in enumerate([600, 610, 620, 2700])])
        out = cs.prompt_block(cohort)
        # WPM varies with duration here, so check the shape rather than a value.
        assert "aim for" in out or "is normal here" in out
        assert "narration pace" in out

    def test_strict_parameter_says_aim_for(self):
        cohort = {"cohort_size": 3,
                  "wpm": {"median": 140, "p25": 135, "p75": 145, "strictness": "strict"}}
        assert "aim for 140" in cs.prompt_block(cohort)

    def test_loose_parameter_says_it_is_not_a_constraint(self):
        cohort = {"cohort_size": 3,
                  "duration_s": {"median": 1800, "p25": 600, "p75": 2700,
                                 "strictness": "loose"}}
        out = cs.prompt_block(cohort)
        assert "not a tight constraint" in out and "aim for" not in out

    def test_title_convention_only_when_a_majority_uses_it(self):
        base = {"cohort_size": 3,
                "wpm": {"median": 140, "p25": 139, "p75": 141, "strictness": "strict"}}
        strong = cs.prompt_block({**base, "title_convention": {"separator": "—", "share": 0.8}})
        weak = cs.prompt_block({**base, "title_convention": {"separator": "—", "share": 0.2}})
        assert "usually read" in strong and "usually read" not in weak

    def test_empty_cohort_renders_nothing(self):
        assert cs.prompt_block({}) == ""
        assert cs.prompt_block({"cohort_size": 0}) == ""
        assert cs.prompt_block(None) == ""


class TestFetch:
    def test_sends_channel_url_and_a_bounded_max(self, monkeypatch):
        seen = {}

        def fake_call(provider, endpoint, *, body=None, **kw):
            seen.update(endpoint=endpoint, body=body, kw=kw)
            return [record()]

        monkeypatch.setattr(monid_client, "call", fake_call)
        cs.fetch_channel_transcripts("https://youtube.com/channel/UC1", top_n=15)
        assert seen["endpoint"] == cs.TRANSCRIPT_ENDPOINT
        assert seen["body"]["max_videos"] == 15
        assert seen["body"]["channel_url"] == "https://youtube.com/channel/UC1"
        # The flat duplicate of the transcript would double the payload for nothing.
        assert seen["body"]["include_transcript_text"] is False
        assert seen["kw"]["wait_s"] == cs.WAIT_S

    def test_max_videos_is_clamped_to_the_documented_range(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(monid_client, "call",
                            lambda p, e, *, body=None, **kw: seen.update(body=body) or [])
        cs.fetch_channel_transcripts("u", top_n=9999)
        assert seen["body"]["max_videos"] == 200
        cs.fetch_channel_transcripts("u", top_n=0)
        assert seen["body"]["max_videos"] == 1

    def test_non_list_output_is_empty(self, monkeypatch):
        monkeypatch.setattr(monid_client, "call", lambda *a, **kw: {"x": 1})
        assert cs.fetch_channel_transcripts("u") == []


class TestChannelSlug:
    @pytest.mark.parametrize("url,slug", [
        ("https://www.youtube.com/channel/UC4penoXvTD73bQwLvWPcPqQ",
         "UC4penoXvTD73bQwLvWPcPqQ"),
        ("https://www.youtube.com/@theshadowwork", "@theshadowwork"),
        ("https://www.youtube.com/@a/videos?x=1", "videos"),
        ("https://www.youtube.com/channel/UC1/", "UC1"),
    ])
    def test_extracts_a_filesystem_safe_tail(self, url, slug):
        assert cs.channel_slug_from_url(url) == slug

    def test_degenerate_url(self):
        assert cs.channel_slug_from_url("") == "channel"


class TestBuild:
    def test_filters_short_videos_out_of_the_cohort(self):
        def provider(url, **kw):
            return [record(video_id="long", duration_seconds=1800),
                    record(video_id="short", duration_seconds=60,
                           transcript=segments(20))]

        got = cs.build("u", provider=provider, min_duration_s=300)
        assert got["cohort_size"] == 1
        assert got["dropped_short"] == 1
        assert got["fetched"] == 2

    def test_fetch_failure_yields_an_empty_spec_not_an_exception(self):
        def boom(url, **kw):
            raise monid_client.MonidError("actor failed")

        got = cs.build("u", provider=boom)
        assert got["cohort_size"] == 0
        assert got["errors"] == ["actor failed"]

    def test_records_the_source_url_and_channel_identity(self):
        got = cs.build("https://youtube.com/channel/UC1",
                       provider=lambda url, **kw: [record()])
        assert got["source_url"] == "https://youtube.com/channel/UC1"
        assert got["channel_id"] == "UC4penoXvTD73bQwLvWPcPqQ"

    def test_call_kwargs_are_forwarded(self):
        seen = {}

        def provider(url, **kw):
            seen.update(kw)
            return []

        cs.build("u", top_n=7, provider=provider, call_kwargs={"ttl_s": 3})
        assert seen == {"top_n": 7, "language": cs.DEFAULT_LANGUAGE, "ttl_s": 3}


class TestSpecIO:
    def test_round_trip(self, tmp_path):
        path = tmp_path / "specs" / "cohort_x.json"
        cs.write_spec(path, {"cohort_size": 3})
        assert cs.load_spec(path)["cohort_size"] == 3

    def test_missing_or_corrupt_is_empty(self, tmp_path):
        assert cs.load_spec(tmp_path / "absent.json") == {}
        bad = tmp_path / "bad.json"
        bad.write_text("[1]")
        assert cs.load_spec(bad) == {}

    def test_out_path_names_by_channel(self, tmp_path):
        got = cs.out_path("https://youtube.com/channel/UC1", tmp_path)
        assert got == tmp_path / "cohort_UC1.json"
