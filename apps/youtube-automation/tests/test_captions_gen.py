from __future__ import annotations

import json
from pathlib import Path

import pytest

import captions_gen as cg

ROOT = Path(__file__).resolve().parent.parent


class TestSplitSentences:
    def test_basic(self):
        assert cg.split_sentences("One. Two! Three?") == ["One.", "Two!", "Three?"]

    def test_collapses_whitespace_and_newlines(self):
        assert cg.split_sentences("A\n\n  B   C.") == ["A B C."]

    def test_empty(self):
        assert cg.split_sentences("") == []
        assert cg.split_sentences("   \n  ") == []

    def test_keeps_closing_quote_with_sentence(self):
        out = cg.split_sentences('He said "go." Then left.')
        assert out == ['He said "go."', "Then left."]


class TestSplitIntoCues:
    def test_each_line_within_budget(self):
        text = "Alpha beta gamma. Delta epsilon zeta eta theta iota kappa lambda mu."
        cues = cg.split_into_cues(text, max_chars_per_line=20, max_lines=2)
        for cue in cues:
            for line in cg.wrap_cue(cue, max_chars=20, max_lines=2).split("\n"):
                assert len(line) <= 20

    def test_cue_holds_at_most_max_lines(self):
        text = " ".join(["word"] * 30) + "."
        cues = cg.split_into_cues(text, max_chars_per_line=20, max_lines=2)
        assert len(cues) > 1
        for cue in cues:
            assert len(cg.wrap_cue(cue, max_chars=20, max_lines=2).split("\n")) <= 2

    def test_new_sentence_starts_new_line_at_split_stage(self):
        # At cue-splitting, a fresh sentence begins a new packed line, so two
        # sentences each get their own line within the (single, 2-line) cue.
        cues = cg.split_into_cues("Wandering slowly here. Returning home now.",
                                  max_chars_per_line=24, max_lines=2)
        assert len(cues) == 1
        # the cue string is the join of the two per-sentence lines
        assert "Wandering slowly here." in cues[0]
        assert "Returning home now." in cues[0]

    def test_no_words_dropped(self):
        text = "The shadow is the disowned self. Carl Jung named it long ago."
        cues = cg.split_into_cues(text, max_chars_per_line=18, max_lines=2)
        original = text.replace(".", " . ").split()  # tokens incl. punctuation-ish
        joined_tokens = " ".join(cues).replace(".", " . ").split()
        assert joined_tokens == original

    def test_single_word_longer_than_budget_is_kept(self):
        word = "supercalifragilistic"  # 20 chars
        cues = cg.split_into_cues(word + ".", max_chars_per_line=10, max_lines=2)
        # word preserved intact even though it exceeds the budget
        assert any("supercalifragilistic" in c for c in cues)

    def test_empty(self):
        assert cg.split_into_cues("") == []


class TestWrapCue:
    def test_short_stays_one_line(self):
        assert cg.wrap_cue("hello world", max_chars=42) == "hello world"

    def test_wraps_to_two_lines(self):
        text = "one two three four five six seven eight nine ten"
        wrapped = cg.wrap_cue(text, max_chars=20, max_lines=2)
        lines = wrapped.split("\n")
        assert len(lines) == 2

    def test_overflow_appended_not_dropped(self):
        # 4 words that each must go on their own 4-char line -> overflow into 2 lines
        text = "aaaa bbbb cccc dddd"
        wrapped = cg.wrap_cue(text, max_chars=4, max_lines=2)
        lines = wrapped.split("\n")
        assert len(lines) == 2
        # every word survives
        for tok in ("aaaa", "bbbb", "cccc", "dddd"):
            assert tok in wrapped


class TestDistributeCues:
    def test_empty_or_zero_duration(self):
        assert cg.distribute_cues([], 0.0, 10.0) == []
        assert cg.distribute_cues(["a"], 0.0, 0.0) == []

    def test_monotonic_and_non_overlapping(self):
        cues = ["short", "a much longer cue here", "mid one"]
        placed = cg.distribute_cues(cues, 10.0, 30.0)
        assert len(placed) == 3
        prev_end = 10.0
        for start, end, _text in placed:
            assert start == pytest.approx(prev_end)   # contiguous, no gaps/overlap
            assert end >= start
            prev_end = end

    def test_within_window(self):
        cues = ["a", "bb", "ccc", "dddd"]
        start, dur = 5.0, 20.0
        placed = cg.distribute_cues(cues, start, dur)
        for s, e, _ in placed:
            assert s >= start - 1e-9
            assert e <= start + dur + 1e-9

    def test_proportional_to_length(self):
        # equal max cap not hit (small duration); longer text -> longer span
        placed = cg.distribute_cues(["x", "xxxxxxxxx"], 0.0, 10.0, max_cue_s=100.0)
        span0 = placed[0][1] - placed[0][0]
        span1 = placed[1][1] - placed[1][0]
        assert span1 > span0

    def test_caps_long_cue_duration(self):
        # one cue, huge window -> capped at max_cue_s
        placed = cg.distribute_cues(["only cue"], 0.0, 600.0, max_cue_s=7.0)
        s, e, _ = placed[0]
        assert (e - s) == pytest.approx(7.0)

    def test_multi_cue_contiguity_after_cap(self):
        # Several cues spread across a long window: each proportional share
        # (300s / 3 = 100s) exceeds the cap, so every cue is capped — yet the
        # cues must remain contiguous and monotonic within the chapter.
        cues = ["first cue here", "second cue here", "third cue here"]
        placed = cg.distribute_cues(cues, 12.0, 300.0)
        assert len(placed) == len(cues)
        # at least one cue actually hit the cap (otherwise the test is vacuous)
        assert any((e - s) == pytest.approx(cg.MAX_CUE_S) for s, e, _ in placed)
        prev_end = 12.0
        for s, e, _ in placed:
            assert s == pytest.approx(prev_end)              # contiguous, no gaps
            assert e >= s                                    # monotonic
            assert (e - s) <= cg.MAX_CUE_S + 1e-9            # never past the cap
            prev_end = e


class TestBuildCues:
    def test_pairs_by_index_and_includes_cta(self, sample_script, sample_timing):
        cues = cg.build_cues(sample_script, sample_timing)
        assert cues, "expected cues for matched chapters"
        texts = " ".join(t for _, _, t in cues)
        assert "shadow" in texts                 # from chapter narration
        assert "Thanks for watching" in texts    # from cta narration

    def test_globally_monotonic_non_overlapping(self, sample_script, sample_timing):
        cues = cg.build_cues(sample_script, sample_timing)
        for (s0, e0, _), (s1, _e1, _) in zip(cues, cues[1:], strict=False):
            assert e0 <= s1 + 1e-9
            assert e0 >= s0

    def test_cues_stay_within_their_chapter_window(self, sample_script, sample_timing):
        cues = cg.build_cues(sample_script, sample_timing)
        # timing chapter 1 window: [90.8, 210.8]; nothing should land before 0
        assert all(s >= 0.0 for s, _, _ in cues)
        last_end = max(e for _, e, _ in cues)
        # final cue end <= last chapter window end (cta: 211.6 + 8.0)
        assert last_end <= 211.6 + 8.0 + 1e-9

    def test_timing_chapter_without_narration_is_skipped(self, sample_script, sample_timing):
        # timing has chapter index 1 with a 120s window; drop its script narration
        trimmed = json.loads(json.dumps(sample_script))
        trimmed["chapters"] = [c for c in trimmed["chapters"] if c["index"] != 1]
        cues = cg.build_cues(trimmed, sample_timing)
        texts = " ".join(t for _, _, t in cues)
        assert "become whole" not in texts        # chapter-1 narration absent
        assert cues                                # but chapter 0 + cta still present

    def test_out_of_order_timing_is_sorted(self, sample_script):
        timing = {
            "chapters": [
                {"index": 1, "title": "B", "start_s": 90.8, "duration_s": 120.0},
                {"index": 0, "title": "A", "start_s": 0.0, "duration_s": 90.0},
            ],
            "total_s": 210.8,
        }
        cues = cg.build_cues(sample_script, timing)
        starts = [s for s, _, _ in cues]
        assert starts == sorted(starts)

    def test_no_matches_returns_empty(self, sample_timing):
        assert cg.build_cues({"chapters": [], "cta": {}}, sample_timing) == []


class TestFormatTimestamps:
    @pytest.mark.parametrize("secs,expected", [
        (0.0, "00:00:00,000"),
        (1.5, "00:00:01,500"),
        (61.234, "00:01:01,234"),
        (3661.0, "01:01:01,000"),
    ])
    def test_srt_format(self, secs, expected):
        assert cg.format_srt_ts(secs) == expected

    def test_vtt_uses_dot(self):
        assert cg.format_vtt_ts(61.234) == "00:01:01.234"

    def test_negative_clamped_to_zero(self):
        assert cg.format_srt_ts(-5.0) == "00:00:00,000"

    def test_millis_rounding(self):
        assert cg.format_srt_ts(1.2345) == "00:00:01,234" or cg.format_srt_ts(1.2345) == "00:00:01,235"


class TestRenderSrt:
    def test_structure(self):
        cues = [(0.0, 2.0, "Hello world"), (2.0, 4.5, "Second cue")]
        srt = cg.render_srt(cues)
        lines = srt.splitlines()
        assert lines[0] == "1"
        assert lines[1] == "00:00:00,000 --> 00:00:02,000"
        assert lines[2] == "Hello world"
        assert "2" in srt
        assert "00:00:02,000 --> 00:00:04,500" in srt

    def test_arrow_format(self):
        srt = cg.render_srt([(1.0, 2.0, "x")])
        assert " --> " in srt
        assert "," in srt.splitlines()[1]   # SRT comma millis

    def test_wraps_long_cue_to_two_lines(self):
        long_text = "word " * 30
        srt = cg.render_srt([(0.0, 7.0, long_text.strip())])
        # the cue body should be at most 2 lines
        body = srt.split("00:00:00,000 --> 00:00:07,000\n", 1)[1]
        cue_lines = [ln for ln in body.splitlines() if ln.strip()]
        assert len(cue_lines) <= cg.MAX_LINES


class TestRenderVtt:
    def test_has_header(self):
        vtt = cg.render_vtt([(0.0, 2.0, "Hi")])
        assert vtt.startswith("WEBVTT")

    def test_uses_dot_timestamps(self):
        vtt = cg.render_vtt([(1.0, 2.5, "Hi")])
        assert "00:00:01.000 --> 00:00:02.500" in vtt

    def test_no_comma_in_timestamp_line(self):
        vtt = cg.render_vtt([(1.0, 2.5, "Hi")])
        ts_line = [ln for ln in vtt.splitlines() if "-->" in ln][0]
        assert "," not in ts_line


def _w(text, start, end):
    return {"text": text, "start": start, "end": end}


class TestCuesFromWords:
    def test_empty(self):
        assert cg.cues_from_words([]) == []

    def test_single_sentence_one_cue(self):
        words = [_w("Hello", 0.0, 0.4), _w("world.", 0.4, 0.9)]
        cues = cg.cues_from_words(words)
        assert cues == [(0.0, 0.9, "Hello world.")]

    def test_timestamps_anchor_to_first_and_last_word(self):
        words = [_w("a", 1.0, 1.2), _w("b", 1.2, 1.5), _w("c.", 1.5, 2.0)]
        start, end, _ = cg.cues_from_words(words)[0]
        assert start == 1.0 and end == 2.0

    def test_sentence_boundary_splits(self):
        words = [_w("One.", 0.0, 0.5), _w("Two.", 0.5, 1.0)]
        cues = cg.cues_from_words(words)
        assert [t for _, _, t in cues] == ["One.", "Two."]

    def test_question_and_bang_close_cue(self):
        words = [_w("What?", 0.0, 0.5), _w("Go!", 0.5, 1.0)]
        assert [t for _, _, t in cg.cues_from_words(words)] == ["What?", "Go!"]

    def test_line_budget_splits(self):
        # budget = 6 chars * 1 line = 6; "aaa bbb" (7) overflows → 2 cues
        words = [_w("aaa", 0.0, 0.3), _w("bbb", 0.3, 0.6)]
        cues = cg.cues_from_words(words, max_chars_per_line=6, max_lines=1)
        assert [t for _, _, t in cues] == ["aaa", "bbb"]

    def test_max_cue_s_splits(self):
        # second word ends 8s after cue start (> 7.0) → forces a new cue
        words = [_w("a", 0.0, 0.5), _w("b", 7.5, 8.0)]
        cues = cg.cues_from_words(words, max_cue_s=7.0)
        assert len(cues) == 2

    def test_blank_words_ignored(self):
        words = [_w("", 0.0, 0.1), _w("  ", 0.1, 0.2), _w("hi.", 0.2, 0.5)]
        assert cg.cues_from_words(words) == [(0.2, 0.5, "hi.")]

    def test_monotonic_non_overlapping(self):
        words = [_w(f"w{i}", i * 0.5, i * 0.5 + 0.4) for i in range(20)]
        cues = cg.cues_from_words(words)
        prev_end = -1.0
        for s, e, _ in cues:
            assert s >= prev_end - 1e-9
            assert e >= s
            prev_end = e

    def test_no_words_dropped(self):
        words = [_w("the", 0, 1), _w("quick", 1, 2), _w("brown", 2, 3),
                 _w("fox.", 3, 4), _w("Jumps", 4, 5), _w("over.", 5, 6)]
        joined = " ".join(t for _, _, t in cg.cues_from_words(words, max_chars_per_line=10, max_lines=1))
        assert joined.split() == ["the", "quick", "brown", "fox.", "Jumps", "over."]


class TestTranscribeDeepgram:
    _RESP = {
        "results": {"channels": [{"alternatives": [{"words": [
            {"word": "hello", "punctuated_word": "Hello", "start": 0.1, "end": 0.5},
            {"word": "world", "punctuated_word": "world.", "start": 0.5, "end": 1.0},
        ]}]}]}
    }

    def _mock_resp(self, mocker, payload):
        resp = mocker.MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = lambda s: resp
        resp.__exit__ = lambda *a: False
        return resp

    def test_requires_api_key(self, mocker):
        mocker.patch.dict("os.environ", {}, clear=True)
        with pytest.raises(SystemExit):
            cg.transcribe_deepgram(Path("/tmp/x.mp3"))

    def test_parses_words(self, mocker, tmp_path):
        mocker.patch.dict("os.environ", {"DEEPGRAM_API_KEY": "k"}, clear=False)
        mp3 = tmp_path / "n.mp3"
        mp3.write_bytes(b"ID3fake")
        mocker.patch.object(cg.urllib.request, "urlopen",
                            return_value=self._mock_resp(mocker, self._RESP))
        words = cg.transcribe_deepgram(mp3)
        assert words == [
            {"text": "Hello", "start": 0.1, "end": 0.5},
            {"text": "world.", "start": 0.5, "end": 1.0},
        ]

    def test_falls_back_to_word_when_no_punctuated(self, mocker, tmp_path):
        mocker.patch.dict("os.environ", {"DEEPGRAM_API_KEY": "k"}, clear=False)
        mp3 = tmp_path / "n.mp3"
        mp3.write_bytes(b"ID3fake")
        payload = {"results": {"channels": [{"alternatives": [{"words": [
            {"word": "raw", "start": 0.0, "end": 0.3}]}]}]}}
        mocker.patch.object(cg.urllib.request, "urlopen",
                            return_value=self._mock_resp(mocker, payload))
        assert cg.transcribe_deepgram(mp3)[0]["text"] == "raw"

    def test_empty_results_returns_empty(self, mocker, tmp_path):
        mocker.patch.dict("os.environ", {"DEEPGRAM_API_KEY": "k"}, clear=False)
        mp3 = tmp_path / "n.mp3"
        mp3.write_bytes(b"ID3fake")
        mocker.patch.object(cg.urllib.request, "urlopen",
                            return_value=self._mock_resp(mocker, {"results": {}}))
        assert cg.transcribe_deepgram(mp3) == []

    def test_pipes_words_into_cues(self, mocker, tmp_path):
        """End-to-end: transcribe → cues_from_words produces caption cues."""
        mocker.patch.dict("os.environ", {"DEEPGRAM_API_KEY": "k"}, clear=False)
        mp3 = tmp_path / "n.mp3"
        mp3.write_bytes(b"ID3fake")
        mocker.patch.object(cg.urllib.request, "urlopen",
                            return_value=self._mock_resp(mocker, self._RESP))
        cues = cg.cues_from_words(cg.transcribe_deepgram(mp3))
        assert cues == [(0.1, 1.0, "Hello world.")]


class TestIntegrationWithRealFiles:
    """Sanity-check against the real sample script + timing shipped in the repo.

    These are different topics (script vs timing), which is fine for a shape
    check: chapters 0-7 pair by index, the script has no index-8 narration
    (timing does), and both have a 'cta' chapter.
    """

    def test_produces_valid_monotonic_srt(self):
        script_p = ROOT / "scripts" / "jung-wisdom" / \
            "20260601_jung-wisdom_individuation-and-the-second-half-of-life.json"
        timing_p = ROOT / "voiceovers" / "jung-wisdom" / \
            "20260601_jung-wisdom_the-shadow-and-the-unlived-life.timing.json"
        if not (script_p.exists() and timing_p.exists()):
            pytest.skip("sample fixtures not present")

        script = json.loads(script_p.read_text())
        timing = json.loads(timing_p.read_text())
        cues = cg.build_cues(script, timing)

        assert len(cues) > 50                     # full narration, many cues
        # monotonic + non-overlapping + readable duration
        for (s0, e0, _t0), (s1, _e1, _t1) in zip(cues, cues[1:], strict=False):
            assert e0 <= s1 + 1e-9
            assert (e0 - s0) <= cg.MAX_CUE_S + 1e-6
            assert (e0 - s0) >= 0

        # cue text fits the readability budget after wrapping
        for _s, _e, text in cues:
            wrapped = cg.wrap_cue(text)
            assert len(wrapped.split("\n")) <= cg.MAX_LINES

        # SRT + VTT render without error and are well-formed
        srt = cg.render_srt(cues)
        vtt = cg.render_vtt(cues)
        assert srt.splitlines()[0] == "1"
        assert vtt.startswith("WEBVTT")
        assert " --> " in srt and " --> " in vtt


class TestTranscribeWhisperX:
    """Word extraction from a fake whisperx module (offline, no model download)."""

    def _fake_whisperx(self, aligned_segments):
        import types
        wx = types.ModuleType("whisperx")
        wx.load_model = lambda *a, **k: types.SimpleNamespace(
            transcribe=lambda audio, batch_size=16: {"language": "en", "segments": []}
        )
        wx.load_align_model = lambda **k: (object(), {})
        wx.align = lambda segs, m, meta, audio, device: {"segments": aligned_segments}
        return wx

    def test_missing_dep_raises(self, mocker):
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "whisperx":
                raise ImportError("No module named 'whisperx'")
            return real_import(name, *args, **kwargs)

        mocker.patch("builtins.__import__", side_effect=fake_import)
        with pytest.raises(SystemExit):
            cg.transcribe_whisperx(Path("/tmp/x.mp3"))

    def test_maps_words_and_falls_back_to_text(self, mocker):
        wx = self._fake_whisperx([
            {"words": [
                {"word": "hello", "start": 0.1, "end": 0.5},
                {"text": "world.", "start": 0.5, "end": 1.0},
            ]}
        ])
        mocker.patch.dict("sys.modules", {"whisperx": wx})
        words = cg.transcribe_whisperx(Path("/tmp/x.mp3"))
        assert words == [
            {"text": "hello", "start": 0.1, "end": 0.5},
            {"text": "world.", "start": 0.5, "end": 1.0},
        ]

    def test_skips_blank_words(self, mocker):
        wx = self._fake_whisperx([
            {"words": [
                {"word": "", "start": 0.0, "end": 0.1},
                {"word": "ok", "start": 0.1, "end": 0.3},
            ]}
        ])
        mocker.patch.dict("sys.modules", {"whisperx": wx})
        words = cg.transcribe_whisperx(Path("/tmp/x.mp3"))
        assert words == [{"text": "ok", "start": 0.1, "end": 0.3}]
