"""Offline tests for G56 (audio-first analysis & export)."""

from __future__ import annotations

import io
import json
import math
import struct
import wave
from pathlib import Path

import pytest

from video_studio.align import Word
from video_studio.audio_analysis import (
    analyze_audio_export,
    detect_silence_gaps,
    segment_by_transcript,
)


def _make_gapped_wav(path: Path, *, rate: int = 16000) -> Path:
    """Create a WAV with 1.0s tone -> 0.8s silence -> 1.0s tone -> 0.6s silence -> 1.0s tone."""
    frames = bytearray()

    def add_tone(seconds: float, amp: int = 10000, freq: float = 440.0) -> None:
        n = int(round(seconds * rate))
        for i in range(n):
            val = int(amp * math.sin(2.0 * math.pi * freq * i / rate))
            frames.extend(struct.pack("<h", val))

    def add_silence(seconds: float) -> None:
        frames.extend(b"\x00\x00" * int(round(seconds * rate)))

    add_tone(1.0)
    add_silence(0.8)
    add_tone(1.0)
    add_silence(0.6)
    add_tone(1.0)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    path.write_bytes(buf.getvalue())
    return path


# ---------------------------------------------------------------------------
# G56: Audio-first gap detection + topic/energy/visual plan export
# ---------------------------------------------------------------------------


def test_g56_detect_silence_gaps_and_export_analysis_json(tmp_path: Path):
    wav = _make_gapped_wav(tmp_path / "podcast.wav")
    segments, gaps, total_s, speech_ratio = detect_silence_gaps(
        wav,
        silence_threshold_db=-40.0,
        min_silence_duration_s=0.4,
        min_segment_duration_s=0.5,
    )
    assert total_s == pytest.approx(4.4, abs=0.05)
    assert len(gaps) == 2
    assert len(segments) == 3
    assert 0.5 < speech_ratio < 0.85

    # Transcript segmentation + full analysis-only JSON export.
    words = [
        Word("Quantum", 0, 400),
        Word("computing", 420, 900),
        Word("transforms", 920, 1400),
        Word("modern", 1420, 1800),
        Word("encryption", 1820, 2400),
        Word("algorithms", 2420, 3000),
        Word("rapidly", 3020, 3500),
        Word("today", 3520, 4000),
        Word("across", 4020, 4400),
        Word("cloud", 4420, 4900),
        Word("networks.", 4920, 5400),
        # 0.8s natural pause
        Word("Battery", 6200, 6600),
        Word("storage", 6620, 7100),
        Word("improves", 7120, 7600),
        Word("solar", 7620, 8000),
        Word("grids", 8020, 8400),
        Word("by", 8420, 8600),
        Word("45%", 8620, 9100),
        Word("every", 9120, 9500),
        Word("year.", 9520, 10000),
    ]
    t_segs = segment_by_transcript(words, pause_threshold_s=0.5, min_segment_s=4.0)
    assert len(t_segs) == 2
    assert t_segs[0].energy_level in ("low", "medium", "high")

    out_dir = tmp_path / "analysis_out"
    export = analyze_audio_export(wav, words=words, output_dir=out_dir)
    assert export.word_count == len(words)
    assert len(export.silence_gaps) == 2
    assert len(export.visual_plan) == 2
    assert export.visual_plan[0].search_query
    assert export.visual_plan[1].text_overlay  # 45% triggers stat overlay

    for key in ("transcript", "visual_plan", "summary"):
        p = Path(export.exported_files[key])
        assert p.is_file()
        assert json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Finding #18: Audio-only analysis transcribes file & preserves actual overlay words
# ---------------------------------------------------------------------------


def test_f18_audio_analysis_transcribes_file_only_and_preserves_overlay_words(tmp_path: Path, monkeypatch):
    from video_studio.align import Word
    from video_studio.audio_analysis import analyze_audio_export, plan_segment_visuals, segment_by_transcript
    from video_studio.cli import main as cli_main

    # 1. "Up 45%" must preserve actual words across topic, heading, search_query, and text_overlay
    #    (Finding #21: never emit synthetic "Section 1" / "section 1").
    segs = segment_by_transcript([{"word": "Up", "start": 0.0, "end": 0.2}, {"word": "45%", "start": 0.25, "end": 0.6}])
    assert segs[0].topic == "Up 45%"
    plans = plan_segment_visuals(segs)
    assert plans[0].heading == "Up 45%"
    assert plans[0].search_query == "Up 45%"
    assert plans[0].text_overlay == "Up 45%"
    assert "Section" not in plans[0].heading
    assert "section" not in plans[0].search_query.lower()
    assert "Section" not in plans[0].text_overlay

    # Blank / silence-only segment must not invent synthetic "Section N" heading, search_query, or ai_image_prompt.
    from video_studio.audio_analysis import AudioSegmentPlan

    blank_plans = plan_segment_visuals(
        [
            AudioSegmentPlan(segment_index=1, start_seconds=0.0, end_seconds=1.0, topic="section_1", text=""),
            AudioSegmentPlan(segment_index=2, start_seconds=1.0, end_seconds=2.0, topic="", text=""),
            AudioSegmentPlan(segment_index=3, start_seconds=2.0, end_seconds=3.0, topic="Section 3", text=""),
        ]
    )
    for bp in blank_plans:
        assert bp.heading == ""
        assert bp.search_query == ""
        assert bp.ai_image_prompt == ""

    # 2. File-only analyze_audio_export calls voiceover.whisper_transcribe and exports 3 JSON files.
    wav = _make_gapped_wav(tmp_path / "narration.wav")
    mock_words = [
        Word("Solar", 100, 400),
        Word("output", 420, 750),
        Word("jumped", 780, 1100),
        Word("45%", 1120, 1500),
    ]
    monkeypatch.setattr(
        "video_studio.voiceover.whisper_transcribe",
        lambda settings, duration_ms: lambda path: mock_words,
    )

    out_dir = tmp_path / "analysis_out"
    res = analyze_audio_export(wav, output_dir=out_dir)
    assert res.word_count == 4
    assert "Solar output jumped 45%" in res.full_transcript
    assert Path(res.exported_files["transcript"]).is_file()
    assert Path(res.exported_files["visual_plan"]).is_file()
    assert Path(res.exported_files["summary"]).is_file()
    assert res.visual_plan[0].text_overlay == "Solar output jumped 45%"

    # 3. CLI `production analyze-audio` runs end-to-end.
    rc = cli_main(["production", "analyze-audio", str(wav), "--output-dir", str(tmp_path / "cli_analysis")])
    assert rc == 0
    assert (tmp_path / "cli_analysis" / "analysis_summary.json").is_file()


def test_r3_f14_silent_audio_exports_no_internal_full_audio_label(tmp_path: Path):
    """Round 3 Finding #14: pure silence with an empty transcript must not leak `full_audio` into headings/queries."""
    silence_wav = tmp_path / "silence.wav"
    with wave.open(str(silence_wav), "wb") as wf:
        wf.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        wf.writeframes(bytes(64000))  # 2.0s of pure silence

    res = analyze_audio_export(silence_wav, words=[], output_dir=tmp_path / "results")
    assert res.word_count == 0
    assert res.speech_ratio == 0.0
    assert all(not (v.heading or v.search_query or v.text_overlay or v.ai_image_prompt) for v in res.visual_plan)
    visual_plan_json = Path(res.exported_files["visual_plan"]).read_text(encoding="utf-8")
    assert "full_audio" not in visual_plan_json


def test_r5_p2_6_and_7_partial_reordered_visual_plan_and_single_word_wps():
    """Round 5 P2 #6 & #7: partial/reordered LLM visual plans match by section_number and fill
    missing sections from the default plan; single-word segments compute words_per_second."""
    from video_studio.audio_analysis import plan_segment_visuals

    # P2 #7: Single word over 0.5s reports 2.0 words_per_second with neutral "medium" energy.
    one_word_segs = segment_by_transcript([{"word": "ocean", "start": 0.0, "end": 0.5}])
    assert len(one_word_segs) == 1
    assert one_word_segs[0].words_per_second == pytest.approx(2.0)
    assert one_word_segs[0].energy_level == "medium"

    # P2 #6: Partial plan returning only section 2 places it at 1.5-2.0s and fills section 1 from default.
    segs = segment_by_transcript(
        [{"word": "ocean", "start": 0.0, "end": 0.5}, {"word": "tides", "start": 1.5, "end": 2.0}]
    )
    assert len(segs) == 2

    partial = plan_segment_visuals(segs, llm_visual_planner=lambda _: [{"section_number": 2, "heading": "Tides"}])
    assert len(partial) == 2
    assert partial[0].section_number == 1
    assert partial[0].start_seconds == pytest.approx(0.0)
    assert partial[0].end_seconds == pytest.approx(0.5)
    assert partial[1].section_number == 2
    assert partial[1].heading == "Tides"
    assert partial[1].start_seconds == pytest.approx(1.5)
    assert partial[1].end_seconds == pytest.approx(2.0)

    # Reordered plan ([section 2, section 1]) + unknown section number keeps exact segment timestamps & order.
    reordered = plan_segment_visuals(
        segs,
        llm_visual_planner=lambda _: [
            {"section_number": 99, "heading": "Bogus"},
            {"section_number": 2, "heading": "Rising Tides"},
            {"section_number": 1, "heading": "Calm Ocean"},
        ],
    )
    assert [p.section_number for p in reordered] == [1, 2]
    assert [p.heading for p in reordered] == ["Calm Ocean", "Rising Tides"]
    assert (reordered[0].start_seconds, reordered[0].end_seconds) == (0.0, 0.5)
    assert (reordered[1].start_seconds, reordered[1].end_seconds) == (1.5, 2.0)

