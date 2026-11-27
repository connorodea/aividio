from __future__ import annotations

import datetime as dt
import json

import niche_research as nr


class TestNormalizeTopic:
    def test_lowercases_and_strips_punctuation(self):
        assert nr.normalize_topic("The Shadow & the Self!") == "the shadow the self"

    def test_collapses_whitespace(self):
        assert nr.normalize_topic("  shadow   work\n") == "shadow work"

    def test_empty(self):
        assert nr.normalize_topic("!!!") == ""


class TestExpandTopics:
    def test_dedupes_by_normalized_form_keeping_best_rank(self):
        out = nr.expand_topics({
            "shadow": ["Shadow work explained", "the shadow self"],
            "self": ["The Shadow Self", "individuation process"],   # dup of 'the shadow self'
        })
        d = dict(out)
        assert d["Shadow work explained"] == 0
        assert d["the shadow self"] == 0          # best (lowest) rank across seeds wins (0 from 'self')
        assert "the shadow self" in d and "The Shadow Self" not in d   # first spelling kept

    def test_skips_blank(self):
        assert nr.expand_topics({"x": ["   ", "real topic"]}) == [("real topic", 0)]

    def test_empty(self):
        assert nr.expand_topics({}) == []


class TestIsForbidden:
    def test_whole_word_match(self):
        assert nr.is_forbidden("the politics of dreams", ["politics"]) is True

    def test_case_insensitive(self):
        assert nr.is_forbidden("Current Events today", ["current events"]) is True

    def test_no_substring_false_positive(self):
        # "war" must not match inside "warmth"
        assert nr.is_forbidden("the warmth of the hearth", ["war"]) is False

    def test_clean_topic_passes(self):
        assert nr.is_forbidden("shadow work and the unlived life", ["politics"]) is False


class TestRpmBoost:
    def test_counts_distinct_terms(self):
        assert nr.rpm_boost("anxiety, money and relationships") == 3

    def test_capped(self):
        assert nr.rpm_boost("money wealth career success confidence purpose") == nr.RPM_BOOST_CAP

    def test_zero_when_none(self):
        assert nr.rpm_boost("the shadow archetype") == 0


class TestSpecificityScore:
    def test_sweet_spot_is_one(self):
        assert nr.specificity_score("how the shadow sabotages your relationships") == 1.0

    def test_too_short_tapers(self):
        assert nr.specificity_score("shadow") < 1.0          # 1 word

    def test_too_long_tapers(self):
        long = " ".join(["word"] * 20)
        assert nr.specificity_score(long) < 1.0


class TestScoreTopic:
    def test_rank_zero_beats_later_rank_all_else_equal(self):
        a = nr.score_topic("the shadow and the unlived life", 0)
        b = nr.score_topic("the shadow and the unlived life", 5)
        assert a > b

    def test_rpm_term_raises_score(self):
        plain = nr.score_topic("the shadow and the dream world", 0)
        rpm = nr.score_topic("the shadow and your relationship anxiety", 0)
        assert rpm > plain


class TestRankTopics:
    def test_filters_forbidden_and_blocked_then_sorts_desc(self):
        cands = [
            ("politics of the psyche", 0),                  # forbidden
            ("shadow work for beginners now", 1),
            ("individuation and the second half", 0),       # blocked (already used)
            ("how anxiety reveals your shadow self", 2),    # rpm boost
        ]
        ranked = nr.rank_topics(
            cands, forbidden=["politics"],
            blocked={nr.normalize_topic("individuation and the second half")},
        )
        topics = [t for t, _ in ranked]
        assert "politics of the psyche" not in topics
        assert "individuation and the second half" not in topics
        assert set(topics) == {"shadow work for beginners now", "how anxiety reveals your shadow self"}
        # scores are monotonically non-increasing
        scores = [s for _, s in ranked]
        assert scores == sorted(scores, reverse=True)

    def test_deterministic_tie_break_alphabetical(self):
        # identical rank + no rpm + same length → same score → alphabetical order
        cands = [("beta gamma delta epsilon", 0), ("alpha gamma delta epsilon", 0)]
        ranked = nr.rank_topics(cands, [], set())
        assert [t for t, _ in ranked] == ["alpha gamma delta epsilon", "beta gamma delta epsilon"]


class TestState:
    def test_topics_state_path(self, mocker, tmp_path):
        mocker.patch.object(nr, "ROOT", tmp_path)
        assert nr.topics_state_path("jung") == tmp_path / "channels" / "jung" / "state" / "topics.json"

    def test_load_missing_and_corrupt(self, tmp_path):
        assert nr.load_used_topics(tmp_path / "nope.json") == {}
        bad = tmp_path / "topics.json"
        bad.write_text("not json{")
        assert nr.load_used_topics(bad) == {}

    def test_record_round_trip_normalized_and_additive(self, tmp_path):
        p = tmp_path / "state" / "topics.json"
        now = dt.datetime(2026, 6, 1, 12, 0, 0)
        nr.record_topic(p, "The Shadow Self!", now)
        nr.record_topic(p, "Individuation", now)
        used = nr.load_used_topics(p)
        assert used["the shadow self"] == now.isoformat()
        assert "individuation" in used

    def test_blocked_within_window_only(self):
        now = dt.datetime(2026, 6, 1)
        used = {
            "recent topic": (now - dt.timedelta(days=5)).isoformat(),
            "old topic": (now - dt.timedelta(days=40)).isoformat(),
            "bad ts": "not-a-date",
        }
        blocked = nr.blocked_topics(used, block_days=30, now=now)
        assert blocked == {"recent topic"}

    def test_block_days_zero_blocks_nothing(self):
        now = dt.datetime(2026, 6, 1)
        used = {"x": now.isoformat()}
        assert nr.blocked_topics(used, 0, now) == set()


class TestYoutubeSuggest:
    def _resp(self, mocker, payload):
        resp = mocker.MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = lambda s: resp
        resp.__exit__ = lambda *a: False
        return resp

    def test_parses_suggestions(self, mocker):
        payload = ["shadow", ["shadow work", "shadow self", "shadow archetype"]]
        mocker.patch.object(nr.urllib.request, "urlopen", return_value=self._resp(mocker, payload))
        assert nr.youtube_suggest("shadow") == ["shadow work", "shadow self", "shadow archetype"]

    def test_bad_shape_returns_empty(self, mocker):
        mocker.patch.object(nr.urllib.request, "urlopen", return_value=self._resp(mocker, {"x": 1}))
        assert nr.youtube_suggest("shadow") == []

    def test_network_error_returns_empty(self, mocker):
        mocker.patch.object(nr.urllib.request, "urlopen", side_effect=OSError("boom"))
        assert nr.youtube_suggest("shadow") == []

    def test_filters_nonstring_and_blank(self, mocker):
        payload = ["q", ["good", "", 5, "  ", "also good"]]
        mocker.patch.object(nr.urllib.request, "urlopen", return_value=self._resp(mocker, payload))
        assert nr.youtube_suggest("q") == ["good", "also good"]


class TestResearchAndPick:
    CHANNEL = {
        "channel": {"slug": "jung", "niche": "jungian philosophy"},
        "content": {
            "topic_themes": ["shadow work", "individuation"],
            "forbidden_topics": ["politics"],
        },
        "duplicate_topic_block_days": 30,
    }

    def _provider(self, seed):
        return {
            "shadow work": ["shadow work and the unlived life", "politics of the shadow"],
            "individuation": ["individuation in the second half of life"],
            "jungian philosophy": ["jungian philosophy of anxiety and healing"],
        }.get(seed, [])

    def test_research_ranks_filters_and_dedups(self):
        now = dt.datetime(2026, 6, 1)
        used = {"individuation in the second half of life": (now - dt.timedelta(days=2)).isoformat()}
        ranked = nr.research(self.CHANNEL, provider=self._provider, used=used, now=now)
        topics = [t for t, _ in ranked]
        assert "politics of the shadow" not in topics                       # forbidden
        assert "individuation in the second half of life" not in topics     # blocked
        # the rpm-boosted angle (anxiety + healing) should outrank the plain one
        assert topics[0] == "jungian philosophy of anxiety and healing"

    def test_pick_best_returns_top(self):
        now = dt.datetime(2026, 6, 1)
        best = nr.pick_best_topic(self.CHANNEL, provider=self._provider, used={}, now=now)
        assert best == "jungian philosophy of anxiety and healing"

    def test_pick_best_none_when_everything_filtered(self):
        ch = {"channel": {}, "content": {"topic_themes": ["x"], "forbidden_topics": ["x"]}}
        assert nr.pick_best_topic(ch, provider=lambda s: ["x"], used={}, now=dt.datetime(2026, 6, 1)) is None


class TestCompetitorSeeds:
    def test_reads_mined_outlier_titles(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nr, "ROOT", tmp_path)
        state = tmp_path / "channels" / "s" / "state" / "competitors.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"seeds": ["The Breakout", "Another Winner"]}))
        assert nr.competitor_seeds("s") == ["The Breakout", "Another Winner"]

    def test_respects_limit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nr, "ROOT", tmp_path)
        state = tmp_path / "channels" / "s" / "state" / "competitors.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"seeds": [f"t{i}" for i in range(20)]}))
        assert len(nr.competitor_seeds("s", limit=3)) == 3

    def test_missing_state_is_no_seeds_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nr, "ROOT", tmp_path)
        assert nr.competitor_seeds("never-mined") == []

    def test_corrupt_or_odd_state_is_no_seeds(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nr, "ROOT", tmp_path)
        state = tmp_path / "channels" / "s" / "state" / "competitors.json"
        state.parent.mkdir(parents=True)
        state.write_text("{ broken")
        assert nr.competitor_seeds("s") == []
        state.write_text(json.dumps({"seeds": "not a list"}))
        assert nr.competitor_seeds("s") == []
        state.write_text(json.dumps({"seeds": [1, None, "ok"]}))
        assert nr.competitor_seeds("s") == ["ok"]


class TestResearchExtraSeeds:
    def test_extra_seeds_are_expanded_like_themes(self, sample_channel):
        asked = []

        def provider(seed):
            asked.append(seed)
            return [f"{seed} explained"]

        nr.research(sample_channel, provider=provider, extra_seeds=["The Breakout"])
        assert "The Breakout" in asked

    def test_no_extra_seeds_behaves_as_before(self, sample_channel):
        asked = []

        def provider(seed):
            asked.append(seed)
            return []

        nr.research(sample_channel, provider=provider)
        assert "The Breakout" not in asked


class TestValidateRanked:
    ranked = [("alpha topic here", 1.0), ("beta topic here", 0.9),
              ("gamma topic here", 0.8), ("delta topic here", 0.7)]

    def test_measured_demand_can_reorder_the_shortlist(self):
        def measurer(topics, **kw):
            return {"beta topic here": {"demand": 90.0, "slope": 0.4}}, []

        out, measured, errors = nr.validate_ranked(self.ranked, top_n=2,
                                                   measurer=measurer)
        assert out[0][0] == "beta topic here"       # measured demand beat the base score
        assert measured and errors == []

    def test_only_the_shortlist_is_measured(self):
        seen = {}

        def measurer(topics, **kw):
            seen["topics"] = topics
            return {}, []

        nr.validate_ranked(self.ranked, top_n=2, measurer=measurer)
        assert seen["topics"] == ["alpha topic here", "beta topic here"]

    def test_unmeasured_candidates_keep_their_relative_order(self):
        def measurer(topics, **kw):
            return {"alpha topic here": {"demand": 100.0, "slope": 1.0}}, []

        out, _, _ = nr.validate_ranked(self.ranked, top_n=2, measurer=measurer)
        unmeasured = [t for t, _ in out if t in ("gamma topic here", "delta topic here")]
        assert unmeasured == ["gamma topic here", "delta topic here"]

    def test_a_measured_dead_topic_falls_below_unmeasured_ones(self):
        # Observed live: "the persona series" ranked 2nd on the free heuristic,
        # then measured at demand 23.6 and falling. It must lose, not be pinned.
        def measurer(topics, **kw):
            return {"beta topic here": {"demand": 5.0, "slope": -1.0}}, []

        out, _, _ = nr.validate_ranked(self.ranked, top_n=2, measurer=measurer)
        assert out[-1][0] == "beta topic here"

    def test_a_measured_strong_topic_can_climb_from_the_shortlist(self):
        def measurer(topics, **kw):
            return {"beta topic here": {"demand": 95.0, "slope": 0.8}}, []

        out, _, _ = nr.validate_ranked(self.ranked, top_n=2, measurer=measurer)
        assert out[0][0] == "beta topic here"

    def test_total_measurement_failure_returns_the_heuristic_order(self):
        def measurer(topics, **kw):
            return {}, ["'alpha topic here': outage"]

        out, measured, errors = nr.validate_ranked(self.ranked, top_n=2,
                                                   measurer=measurer)
        assert [t for t, _ in out] == [t for t, _ in self.ranked]
        assert measured == {} and errors

    def test_empty_or_disabled_is_a_passthrough(self):
        def explode(topics, **kw):  # pragma: no cover - must not be reached
            raise AssertionError("should not measure")

        assert nr.validate_ranked([], measurer=explode) == ([], {}, [])
        assert nr.validate_ranked(self.ranked, top_n=0, measurer=explode)[0] == self.ranked

    def test_geo_and_call_kwargs_reach_the_measurer(self):
        seen = {}

        def measurer(topics, **kw):
            seen.update(kw)
            return {}, []

        nr.validate_ranked(self.ranked, top_n=1, geo="GB",
                           call_kwargs={"ttl_s": 5}, measurer=measurer)
        assert seen["geo"] == "GB" and seen["call_kwargs"] == {"ttl_s": 5}


class TestPickBestTopicOptions:
    def test_plain_pick_does_not_validate(self, sample_channel, monkeypatch):
        def explode(*a, **kw):  # pragma: no cover - must not be reached
            raise AssertionError("validation must be opt-in")

        monkeypatch.setattr(nr, "validate_ranked", explode)
        got = nr.pick_best_topic(sample_channel,
                                 provider=lambda s: [f"{s} explained in depth"])
        assert got

    def test_validate_reranks_through_validate_ranked(self, sample_channel, monkeypatch):
        called = {}

        def fake_validate(ranked, **kw):
            called["top_n"] = kw.get("top_n")
            return [("measured winner", 9.9), *ranked], {"measured winner": {}}, []

        monkeypatch.setattr(nr, "validate_ranked", fake_validate)
        got = nr.pick_best_topic(sample_channel, validate=True,
                                 provider=lambda s: [f"{s} explained in depth"])
        assert got == "measured winner"
        assert called["top_n"] == nr.DEFAULT_VALIDATE_TOP

    def test_validation_failure_still_returns_a_topic(self, sample_channel, monkeypatch):
        monkeypatch.setattr(nr, "validate_ranked",
                            lambda ranked, **kw: (ranked, {}, ["'x': outage"]))
        got = nr.pick_best_topic(sample_channel, validate=True,
                                 provider=lambda s: [f"{s} explained in depth"])
        assert got

    def test_use_competitors_feeds_mined_seeds_in(self, sample_channel, monkeypatch):
        monkeypatch.setattr(nr, "competitor_seeds", lambda slug, **kw: ["Mined Winner"])
        asked = []
        nr.pick_best_topic(sample_channel, use_competitors=True,
                           provider=lambda s: asked.append(s) or [f"{s} in depth"])
        assert "Mined Winner" in asked

    def test_no_research_results_returns_none(self, sample_channel):
        assert nr.pick_best_topic(sample_channel, provider=lambda s: []) is None
