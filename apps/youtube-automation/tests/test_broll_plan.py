from __future__ import annotations

from types import SimpleNamespace

import broll_plan as bp


class TestSplitNarration:
    def test_n_excerpts_in_order(self):
        text = "One. Two. Three. Four. Five. Six."
        out = bp.split_narration(text, 3)
        assert len(out) == 3
        # order preserved across the buckets
        assert out[0].startswith("One")
        assert "Six" in out[-1]

    def test_single_bucket_is_whole(self):
        assert bp.split_narration("A. B. C.", 1) == ["A. B. C."]

    def test_empty_text_pads(self):
        assert bp.split_narration("", 3) == ["", "", ""]

    def test_more_beats_than_sentences_backfills(self):
        out = bp.split_narration("Only one sentence here.", 3)
        assert len(out) == 3
        assert all(o.strip() for o in out)   # no empty beat


class TestSegmentCount:
    def test_matches_floor_div(self):
        assert bp.segment_count(170.0, 16.0) == 10
        assert bp.segment_count(5.0, 16.0) == 1     # min one


class TestNarrationByIndex:
    def test_includes_cta(self):
        script = {"chapters": [{"index": 0, "narration": "A"}, {"index": 1, "narration": "B"}],
                  "cta": {"narration": "Thanks"}}
        m = bp.narration_by_index(script)
        assert m[0] == "A" and m[1] == "B" and m["cta"] == "Thanks"


class TestBuildBeats:
    def test_beat_count_matches_segments(self):
        script = {"chapters": [{"index": 0, "narration": "a. b. c. d."},
                               {"index": 1, "narration": "e. f."}]}
        timing = {"chapters": [{"index": 0, "duration_s": 48.0},
                               {"index": 1, "duration_s": 16.0}]}
        beats = bp.build_beats(script, timing, scene_len=16.0)
        # ch0: 48//16=3 beats, ch1: 16//16=1 beat
        assert [ci for ci, _ in beats] == [0, 0, 0, 1]


class TestParseQueries:
    def test_plain_array(self):
        assert bp.parse_queries('["misty forest", "candle flame"]', 2) == ["misty forest", "candle flame"]

    def test_embedded_in_prose(self):
        assert bp.parse_queries('Sure!\n["a", "b"]\nDone', 2) == ["a", "b"]

    def test_pads_when_too_few(self):
        assert bp.parse_queries('["a"]', 3) == ["a", "a", "a"]

    def test_truncates_when_too_many(self):
        assert bp.parse_queries('["a","b","c","d"]', 2) == ["a", "b"]

    def test_garbage_returns_blanks(self):
        assert bp.parse_queries("not json", 2) == ["", ""]


class TestApplyQueries:
    def test_writes_cues_per_chapter_in_order(self):
        timing = {"chapters": [{"index": 0, "duration_s": 48.0}, {"index": 1, "duration_s": 16.0}]}
        beats = [(0, "x"), (0, "y"), (1, "z")]
        queries = ["q0", "q1", "q2"]
        out = bp.apply_queries(timing, beats, queries)
        assert out["chapters"][0]["broll_cues"] == ["q0", "q1"]
        assert out["chapters"][1]["broll_cues"] == ["q2"]


class TestPlanQueries:
    def test_calls_llm_and_parses(self, mocker):
        mocker.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "k"})
        client = mocker.patch("anthropic.Anthropic").return_value
        client.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text='["lone tree at dawn", "rain on glass"]')]
        )
        out = bp.plan_queries(["excerpt one", "excerpt two"])
        assert out == ["lone tree at dawn", "rain on glass"]

    def test_requires_key(self, mocker):
        mocker.patch.dict("os.environ", {}, clear=True)
        import pytest
        with pytest.raises(SystemExit):
            bp.plan_queries(["a"])
