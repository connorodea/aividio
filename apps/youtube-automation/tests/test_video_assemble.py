from __future__ import annotations

import random
from pathlib import Path

import pytest

import video_assemble as va


class TestProbeDuration:
    def test_parses_format_duration(self, mocker):
        mocker.patch.object(va.ffmpeg, "probe", return_value={"format": {"duration": "5.0"}})
        assert va.probe_duration(Path("x.mp4")) == 5.0

    def test_missing_key_returns_zero(self, mocker):
        mocker.patch.object(va.ffmpeg, "probe", return_value={})
        assert va.probe_duration(Path("x.mp4")) == 0.0


class TestSegmentSizing:
    def test_body_spans_full_narration(self, mocker, tmp_path, sample_timing, sample_channel):
        """sum(per) - (N-1)*XFADE must equal narration_dur, so audio is never truncated."""
        mocker.patch.object(va, "render_color_clip")  # no real ffmpeg
        palette = sample_channel["visuals"]["palette_hex"]
        narration = 219.6
        segs = va.render_broll_segments(
            sample_timing, palette, scene_len=30.0, narration_dur=narration,
            cache_dir=tmp_path, workdir=tmp_path, dummy_broll=True, pexels_key=None,
        )
        # chapters 90/120/8 @ scene_len 30 -> 3 + 4 + 1 = 8 segments
        assert len(segs) == 8
        n = len(segs)
        total_render = sum(per for _, per in segs)
        assert total_render == pytest.approx(narration + (n - 1) * va.XFADE_S, abs=0.01)

    def test_zero_narration_falls_back_to_chapter_durations(self, mocker, tmp_path, sample_timing, sample_channel):
        mocker.patch.object(va, "render_color_clip")
        palette = sample_channel["visuals"]["palette_hex"]
        segs = va.render_broll_segments(
            sample_timing, palette, 30.0, 0.0, tmp_path, tmp_path, True, None,
        )
        n = len(segs)
        chapters_dur = sum(c["duration_s"] for c in sample_timing["chapters"])  # 218
        assert sum(per for _, per in segs) == pytest.approx(chapters_dur + (n - 1) * va.XFADE_S, abs=0.01)


class TestAssetPickers:
    def test_pick_overlay_returns_existing_mp4(self, mocker, tmp_path):
        # Use a temp ROOT so the test doesn't depend on (gitignored) repo assets.
        mocker.patch.object(va, "ROOT", tmp_path)
        d = tmp_path / "assets" / "overlays" / "light_leak"
        d.mkdir(parents=True)
        clip = d / "leak1.mp4"
        clip.write_bytes(b"x")
        random.seed(1)
        assert va.pick_overlay("light_leak") == clip

    def test_pick_overlay_missing_category(self):
        assert va.pick_overlay("does_not_exist_cat") is None

    def test_pick_music_override(self, tmp_path):
        m = tmp_path / "song.mp3"
        m.write_bytes(b"x")
        assert va.pick_music({}, m) == m

    def test_pick_music_missing_override_returns_none(self, tmp_path):
        assert va.pick_music({}, tmp_path / "nope.mp3") is None

    def test_find_font_returns_path(self):
        assert isinstance(va.find_font(), Path)


class TestSegmentCount:
    def test_floor_div_min_one(self):
        assert va.segment_count(170.0, 16.0) == 10
        assert va.segment_count(5.0, 16.0) == 1     # never zero
        assert va.segment_count(0.0, 16.0) == 1


class TestCueForSegment:
    def test_empty(self):
        assert va.cue_for_segment([], 0, 5) == ""

    def test_one_to_one_when_equal(self):
        cues = ["a", "b", "c"]
        assert [va.cue_for_segment(cues, k, 3) for k in range(3)] == ["a", "b", "c"]

    def test_fewer_cues_steps_in_order_no_repeat_early(self):
        # regression: old cues[k % len] replayed a,b,c,a,b,c... mid-chapter
        cues = ["a", "b", "c"]
        got = [va.cue_for_segment(cues, k, 6) for k in range(6)]
        # indices must be monotonically non-decreasing (in narration order)
        idxs = [cues.index(c) for c in got]
        assert idxs == sorted(idxs)
        assert got[0] == "a" and got[-1] == "c"

    def test_more_cues_samples_evenly(self):
        cues = list("abcde")
        got = [va.cue_for_segment(cues, k, 3) for k in range(3)]
        assert got == ["a", "c", "e"]

    def test_single_segment(self):
        assert va.cue_for_segment(["a", "b"], 0, 1) == "a"


class TestBuildBody:
    def test_single_segment(self, mocker, tmp_path):
        run = mocker.patch.object(va, "run_ff")
        mocker.patch.object(va, "probe_duration", return_value=42.0)
        out, dur = va.build_body([(tmp_path / "a.mp4", 3.0)], tmp_path)
        run.assert_called_once()
        assert out == tmp_path / "body.mp4"
        assert dur == 42.0

    def test_multi_segment_builds_xfade_graph(self, mocker, tmp_path):
        captured = {}
        mocker.patch.object(va, "run_ff", side_effect=lambda node: captured.setdefault("node", node))
        mocker.patch.object(va, "probe_duration", return_value=10.0)
        segs = [(tmp_path / f"s{i}.mp4", 5.0) for i in range(3)]
        va.build_body(segs, tmp_path)
        args = " ".join(captured["node"].get_args())
        assert "xfade" in args
        assert "settb" in args
        assert "dissolve" in args   # transitions are cycled, not all "fade"


class TestXfadeOffsets:
    def test_empty(self):
        assert va.xfade_offsets([]) == []

    def test_first_is_zero(self):
        assert va.xfade_offsets([5.0]) == [0.0]

    def test_overlap_subtracts_xfade(self):
        offs = va.xfade_offsets([10.0, 10.0, 10.0])
        assert offs[0] == 0.0
        assert offs[1] == pytest.approx(10.0 - va.XFADE_S)
        assert offs[2] == pytest.approx(2 * (10.0 - va.XFADE_S))


class TestChapterBoundaryIndices:
    def test_boundaries_match_segment_counts(self):
        # scene_len 12 → counts [5, 3, 2] → first seg of chapters 1,2 at flat idx 5, 8
        timing = {"chapters": [{"duration_s": 60}, {"duration_s": 36}, {"duration_s": 24}]}
        assert va.chapter_boundary_indices(timing, 12.0) == [5, 8]

    def test_single_chapter_has_no_boundary(self):
        assert va.chapter_boundary_indices({"chapters": [{"duration_s": 60}]}, 12.0) == []

    def test_tiny_chapter_still_one_segment(self):
        timing = {"chapters": [{"duration_s": 3}, {"duration_s": 3}]}
        assert va.chapter_boundary_indices(timing, 12.0) == [1]


class TestPickTransitions:
    def test_empty_when_dir_missing(self, mocker, tmp_path):
        mocker.patch.object(va, "ROOT", tmp_path)
        assert va.pick_transitions(3) == []

    def test_zero_requested(self, mocker, tmp_path):
        mocker.patch.object(va, "ROOT", tmp_path)
        d = tmp_path / "assets" / "overlays" / "transitions"
        d.mkdir(parents=True)
        (d / "a.mp4").write_bytes(b"x")
        assert va.pick_transitions(0) == []

    def test_cycles_pool_to_requested_count(self, mocker, tmp_path):
        mocker.patch.object(va, "ROOT", tmp_path)
        mocker.patch.object(va.random, "shuffle", lambda x: None)  # deterministic
        d = tmp_path / "assets" / "overlays" / "transitions"
        d.mkdir(parents=True)
        (d / "a.mp4").write_bytes(b"x")
        (d / "b.mp4").write_bytes(b"x")
        got = va.pick_transitions(5)
        assert len(got) == 5
        assert all(p.suffix == ".mp4" for p in got)


class TestApplyTransitions:
    def test_no_placements_returns_body_unchanged(self, mocker, tmp_path):
        run = mocker.patch.object(va, "run_ff")
        body = tmp_path / "body.mp4"
        assert va.apply_transitions(body, 100.0, [], tmp_path) == body
        run.assert_not_called()

    def test_screen_blends_each_placement(self, mocker, tmp_path):
        box = {}
        mocker.patch.object(va, "run_ff", side_effect=lambda node: box.setdefault("node", node))
        body = tmp_path / "body.mp4"
        placements = [(tmp_path / "t0.mp4", 30.0), (tmp_path / "t1.mp4", 60.0)]
        out = va.apply_transitions(body, 100.0, placements, tmp_path)
        assert out == tmp_path / "body_tx.mp4"
        args = " ".join(box["node"].get_args())
        assert "blend" in args and "screen" in args
        assert "tpad" in args
        # Regression: screen-blend MUST run in RGB (gbrp); on YUV it corrupts
        # chroma and tints the whole video purple.
        assert "gbrp" in args


class TestAssembleFinal:
    def _capture(self, mocker):
        box = {}
        mocker.patch.object(va, "run_ff", side_effect=lambda node: box.setdefault("node", node))
        return box

    def test_minimal_graph_no_extras(self, mocker):
        box = self._capture(mocker)
        total = va.assemble_final(
            Path("body.mp4"), 100.0, leak=None, end_png=None, end_card_s=0.0,
            narration=Path("n.mp3"), music=None, out=Path("out.mp4"), stylize=False,
        )
        assert total == 100.0
        args = " ".join(box["node"].get_args())
        for absent in ("blend", "xfade", "noise", "sidechaincompress", "amix"):
            assert absent not in args

    def test_full_graph_has_all_features(self, mocker):
        box = self._capture(mocker)
        total = va.assemble_final(
            Path("body.mp4"), 100.0, leak=Path("leak.mp4"), end_png=Path("ec.png"),
            end_card_s=8.0, narration=Path("n.mp3"), music=Path("m.mp3"),
            out=Path("out.mp4"), stylize=True,
        )
        assert total == pytest.approx(100.0 + 8.0 - va.END_CARD_FADE_S)
        args = " ".join(box["node"].get_args())
        for feat in ("blend", "screen", "xfade", "noise", "vignette",
                     "sidechaincompress", "amix", "alimiter", "settb"):
            assert feat in args

    def test_captions_soft_muxed(self, mocker):
        box = self._capture(mocker)
        va.assemble_final(
            Path("body.mp4"), 100.0, leak=None, end_png=None, end_card_s=0.0,
            narration=Path("n.mp3"), music=None, out=Path("out.mp4"),
            stylize=False, captions=Path("subs.srt"),
        )
        args = " ".join(box["node"].get_args())
        assert "subs.srt" in args     # srt added as an input
        assert "mov_text" in args     # muxed as a soft subtitle track

    def test_film_matte_adds_screen_blend(self, mocker):
        box = self._capture(mocker)
        va.assemble_final(
            Path("body.mp4"), 100.0, leak=None, end_png=None, end_card_s=0.0,
            narration=Path("n.mp3"), music=None, out=Path("out.mp4"),
            stylize=False, film_matte=Path("matte.mp4"),
        )
        args = " ".join(box["node"].get_args())
        assert "blend" in args and "screen" in args
        assert "matte.mp4" in args
        assert "gbrp" in args     # regression: RGB blend, not YUV (purple cast)

    def test_grade_applies_eq_and_colorbalance(self, mocker):
        # regression guard for the filmic grade (eq + teal/warm colorbalance split)
        box = self._capture(mocker)
        va.assemble_final(
            Path("body.mp4"), 100.0, leak=None, end_png=None, end_card_s=0.0,
            narration=Path("n.mp3"), music=None, out=Path("out.mp4"), stylize=True,
        )
        args = " ".join(box["node"].get_args())
        assert "eq" in args and "colorbalance" in args and "vignette" in args
