"""Unit tests for video_studio.intel.format_spec."""

import uuid
from pathlib import Path

import pytest
from PIL import Image

from video_studio.intel import format_spec as fs
from video_studio.intel.providers import ReferenceVideo


def _sample_transcript() -> list[dict[str, float | str]]:
    return [
        {"start": 0.0, "duration": 2.0, "text": "How do sharp chisels change joinery?"},
        {"start": 2.0, "duration": 2.0, "text": "Let us test two bevel angles."},
        {"start": 7.0, "duration": 3.0, "text": "First, flatten the back on a coarse stone."},
        {"start": 10.0, "duration": 2.5, "text": "Finish with three light passes on leather."},
    ]


class TestPureHelpers:
    def test_hhmmss(self) -> None:
        assert fs.hhmmss(0) == "00:00:00"
        assert fs.hhmmss(65.4) == "00:01:05"
        assert fs.hhmmss(3661) == "01:01:01"
        assert fs.hhmmss(-5) == "00:00:00"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
            ("https://youtu.be/dQw4w9WgXcQ?t=12", "dQw4w9WgXcQ"),
            ("https://www.youtube.com/shorts/AbCdEfGhIjK", "AbCdEfGhIjK"),
            ("AbCdEfGhIjK", "AbCdEfGhIjK"),
        ],
    )
    def test_extract_video_id(self, raw: str, expected: str) -> None:
        assert fs.extract_video_id(raw) == expected

    def test_extract_video_id_rejects_invalid_without_system_exit(self) -> None:
        with pytest.raises(ValueError, match="could not parse video ID"):
            fs.extract_video_id("https://example.com/not-a-video")

    def test_quantize_color(self) -> None:
        assert fs.quantize_color((100, 130, 200), step=32) == (96, 128, 192)
        assert fs.quantize_color((0, 32, 64), step=32) == (0, 32, 64)
        with pytest.raises(ValueError, match="step"):
            fs.quantize_color((10, 20, 30), step=0)

    def test_dominant_palette(self, tmp_path: Path) -> None:
        red = tmp_path / "red.png"
        Image.new("RGB", (64, 36), (255, 0, 0)).save(red)
        bad = tmp_path / "corrupt.png"
        bad.write_text("not an image", encoding="utf-8")

        palette = fs.dominant_palette([red, bad], k=3, step=32)
        assert len(palette) == 1
        assert palette[0]["hex"] == "#e00000"
        assert palette[0]["share"] == 1.0
        assert fs.dominant_palette([bad]) == []
        assert fs.dominant_palette([red], k=0) == []


class TestCadenceChaptersAndBrief:
    def test_compute_cadence_derives_threshold_from_data(self) -> None:
        cadence = fs.compute_cadence(_sample_transcript())
        # Gaps are [0.0, 3.0, 0.0] -> median 0.0, derived threshold 3.0 -> 1 long pause
        assert cadence["median_gap_s"] == 0.0
        assert cadence["p90_gap_s"] == 3.0
        assert cadence["long_pause_threshold_s"] == 3.0
        assert cadence["long_pauses"] == 1

    def test_compute_cadence_respects_caller_threshold_and_empty_cases(self) -> None:
        assert fs.compute_cadence([])["long_pauses"] == 0
        tight = [
            {"start": 0.0, "duration": 2.0, "text": "one"},
            {"start": 2.0, "duration": 2.0, "text": "two"},
        ]
        assert fs.compute_cadence(tight)["long_pauses"] == 0
        explicit = fs.compute_cadence(_sample_transcript(), long_pause_s=1.5)
        assert explicit["long_pause_threshold_s"] == 1.5
        assert explicit["long_pauses"] == 1

    def test_detect_chapter_beats(self) -> None:
        beats_near = fs.detect_chapter_beats(_sample_transcript(), [7.4], min_gap=2.0, cut_proximity_s=1.0)
        assert len(beats_near) == 1
        assert beats_near[0]["timestamp"] == 7.0
        assert beats_near[0]["near_scene_cut"] is True

        beats_far = fs.detect_chapter_beats(_sample_transcript(), [50.0], min_gap=2.0, cut_proximity_s=1.0)
        assert beats_far[0]["near_scene_cut"] is False

    def test_transcript_window(self) -> None:
        text = fs.transcript_window(_sample_transcript(), 0.0, 2.5)
        assert "How do sharp chisels" in text
        assert "flatten the back" not in text
        assert fs.transcript_window([{"start": 1.0, "duration": 1.0, "text": "a\nb"}], 0.0, 2.0) == "a b"

    def test_derive_style_brief_uses_thresholds_and_cohort_quartiles(self) -> None:
        palette = [{"hex": "#204060"}]
        # Slow reflective
        slow_brief = fs.derive_style_brief(
            120.0,
            _sample_transcript(),
            [30.0, 60.0, 90.0],
            palette,
            115.0,
            thresholds=fs.StyleThresholds(slow_wpm_max=125.0, medium_wpm_max=155.0),
        )
        assert slow_brief["narration_pace"] == "slow"
        assert slow_brief["visual_style"] == "long-hold scenes"
        assert slow_brief["hook_pattern"] == "question_lead"
        assert slow_brief["palette_hex"] == ["#204060"]

        # Cohort quartile override: 145 wpm is "fast" in a slow cohort (p25=110, p75=135)
        cohort_brief = fs.derive_style_brief(
            60.0,
            [{"start": 0.0, "duration": 2.0, "text": "Direct statement opening."}],
            [5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0, 50.0],
            palette,
            145.0,
            cohort={"wpm": {"p25": 110.0, "p75": 135.0}},
        )
        assert cohort_brief["narration_pace"] == "fast"
        assert cohort_brief["visual_style"] == "fast-cut montage"
        assert cohort_brief["hook_pattern"] == "statement_lead"


class TestBuildSaveAndExtractFormatSpec:
    def test_build_save_load_and_extract_offline(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        spec = fs.extract_format_spec(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            data_dir=tmp_path,
            tenant_id=tid,
            options=fs.FormatSpecOptions(sample_frames=3, palette_colors=2),
            persist=True,
        )
        assert spec["video_id"] == "dQw4w9WgXcQ"
        assert spec["narration"]["total_words"] > 0
        assert len(spec["visual_palette"]) <= 2

        loaded = fs.load_format_spec(tmp_path, tid, "dQw4w9WgXcQ")
        assert loaded["video_id"] == "dQw4w9WgXcQ"

        # Corrupt JSON returns empty dict cleanly
        bad_path = fs.format_spec_path(tmp_path, tid, "corrupt")
        bad_path.parent.mkdir(parents=True, exist_ok=True)
        bad_path.write_text("[1, 2]", encoding="utf-8")
        assert fs.load_format_spec(tmp_path, tid, "corrupt") == {}

        # Explicit ReferenceVideo with explicit hook/close windows
        ref = ReferenceVideo(
            video_id="manual00001",
            source_url="https://example.invalid/v",
            title="Manual",
            channel="Workshop",
            duration_s=40.0,
            transcript=_sample_transcript(),
            scene_times=[10.0, 25.0],
            frame_paths=[],
        )
        built = fs.build_format_spec(
            ref,
            options=fs.FormatSpecOptions(hook_window_s=5.0, close_window_s=15.0),
        )
        assert built["hook"]["window_s"] == [0.0, 5.0]
        assert built["cta_or_close"]["window_s"] == [25.0, 40.0]
