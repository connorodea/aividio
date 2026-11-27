from __future__ import annotations

from PIL import Image

import format_spec as fs


class TestQuantizeColor:
    def test_floors_to_step(self):
        assert fs.quantize_color((100, 130, 200), step=32) == (96, 128, 192)

    def test_exact_multiples_unchanged(self):
        assert fs.quantize_color((0, 32, 64), step=32) == (0, 32, 64)


class TestComputeCadence:
    def test_known_gaps(self, sample_transcript):
        # gaps between segments: [0.0, 3.0, 0.0]
        c = fs.compute_cadence(sample_transcript)
        assert c["median_gap_s"] == 0.0
        assert c["long_pauses"] == 1          # the 3.0s gap (>= 1.5)
        assert c["p90_gap_s"] == 3.0

    def test_empty_and_single(self):
        assert fs.compute_cadence([])["median_gap_s"] == 0
        single = [{"start": 0, "duration": 1, "text": "x"}]
        assert fs.compute_cadence(single)["long_pauses"] == 0


class TestDetectChapterBeats:
    def test_beat_near_scene_cut(self, sample_transcript):
        beats = fs.detect_chapter_beats(sample_transcript, scene_times=[7.4], min_gap=2.0)
        assert len(beats) == 1
        assert beats[0]["timestamp"] == 7.0
        assert beats[0]["near_scene_cut"] is True

    def test_beat_without_scene_cut(self, sample_transcript):
        beats = fs.detect_chapter_beats(sample_transcript, scene_times=[100.0], min_gap=2.0)
        assert beats[0]["near_scene_cut"] is False

    def test_no_pauses_no_beats(self):
        tight = [
            {"start": 0, "duration": 2, "text": "a"},
            {"start": 2, "duration": 2, "text": "b"},
        ]
        assert fs.detect_chapter_beats(tight, scene_times=[], min_gap=2.0) == []


class TestTranscriptWindow:
    def test_window_filters_by_time(self, sample_transcript):
        text = fs.transcript_window(sample_transcript, start=0.0, end=2.5)
        assert "Hello and welcome." in text
        assert "Today we talk about the shadow." in text
        assert "Carl Jung" not in text

    def test_strips_newlines(self):
        t = [{"start": 1.0, "duration": 1, "text": "line\nbreak"}]
        assert fs.transcript_window(t, 0, 5) == "line break"


class TestDominantPalette:
    def test_solid_color_image(self, tmp_path):
        p = tmp_path / "red.png"
        Image.new("RGB", (64, 36), (255, 0, 0)).save(p)
        palette = fs.dominant_palette([p], k=3)
        # 255 // 32 * 32 == 224 -> #e00000
        assert palette[0]["hex"] == "#e00000"
        assert palette[0]["share"] == 1.0

    def test_unreadable_file_skipped(self, tmp_path):
        bad = tmp_path / "not_an_image.png"
        bad.write_text("garbage")
        assert fs.dominant_palette([bad]) == []
