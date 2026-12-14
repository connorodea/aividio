"""Offline tests for G56 (audio-first export) and G131 (expand shots)."""

from __future__ import annotations

import io
import json
import math
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from PIL import Image

from video_studio.align import Word
from video_studio.audio_analysis import (
    analyze_audio_export,
    detect_silence_gaps,
    segment_by_transcript,
)
from video_studio.director.expand_shots import (
    SectionExpansionSpec,
    expand_sections,
)
from video_studio.providers.base import MediaResult
from video_studio.render import _ffmpeg
from video_studio.timeline import Provenance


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


def _make_test_mp4(path: Path, *, duration_s: float = 1.0, color: str = "blue") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=320x240:r=24:d={duration_s}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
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
# G131: Per-section extra-shot expansion (stock clips + animated stills + grade)
# ---------------------------------------------------------------------------


def test_g131_expand_section_shots_normalizes_stock_and_animates_stills(tmp_path: Path):
    src_mp4_1 = _make_test_mp4(tmp_path / "fixtures" / "s1.mp4", duration_s=0.8, color="blue")
    src_mp4_2 = _make_test_mp4(tmp_path / "fixtures" / "s2.mp4", duration_s=0.8, color="green")
    src_img = tmp_path / "fixtures" / "still.png"
    Image.new("RGB", (320, 240), (180, 120, 60)).save(src_img, format="PNG")

    class _FakeStock:
        name = "fake_stock"

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
            out_dir.mkdir(parents=True, exist_ok=True)
            src = src_mp4_1 if (index == 0 and "first" in query) else src_mp4_2
            dst = out_dir / f"clip_{query.replace(' ', '_')}_{index}.mp4"
            dst.write_bytes(src.read_bytes())
            return MediaResult(
                path=dst,
                kind="video",
                provenance=Provenance(source="pexels", license="Pexels License", url=None, author="tester"),
            )

    class _FakeImage:
        name = "fake_image"

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"gen_{index}.png"
            dst.write_bytes(src_img.read_bytes())
            return MediaResult(
                path=dst,
                kind="image",
                provenance=Provenance(source="openai", license="AI-generated", url=None, author=None),
            )

    spec = SectionExpansionSpec(
        section_index=0,
        topic="Renewable Grids",
        stock_queries=("first query", "second query"),
        image_prompts=("Cinematic solar farm at dawn",),
        target_stock_clips=2,
        target_generated_stills=1,
        max_clip_duration_s=1.0,
        still_duration_s=0.6,
        canvas=(320, 180),
        fps=24,
        motion="zoom_in",
        look="cinematic",
    )

    results = expand_sections([spec], tmp_path / "expanded", stock_provider=_FakeStock(), image_provider=_FakeImage())
    assert len(results) == 1
    res = results[0]
    assert len(res.stock_clips) == 2
    assert len(res.animated_still_clips) == 1
    assert len(res.all_clips) == 3
    for shot in res.all_clips:
        assert shot.path.is_file() and shot.path.stat().st_size > 0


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


# ---------------------------------------------------------------------------
# Finding #21: Dedupe by content digest across sections & probe real frame properties
# ---------------------------------------------------------------------------


def test_f21_expand_shots_dedupes_by_digest_across_sections_and_probes_frames(tmp_path: Path):
    from video_studio.render import probe

    src_mp4 = _make_test_mp4(tmp_path / "fixtures" / "dup.mp4", duration_s=0.8, color="red")
    src_img = tmp_path / "fixtures" / "still.png"
    Image.new("RGB", (320, 240), (60, 140, 200)).save(src_img, format="PNG")

    class _RepeatingStock:
        name = "repeating_stock"
        calls = 0

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
            out_dir.mkdir(parents=True, exist_ok=True)
            self.calls += 1
            # Same video bytes written to DIFFERENT paths on every call.
            dst = out_dir / f"copy_{self.calls}.mp4"
            dst.write_bytes(src_mp4.read_bytes())
            return MediaResult(
                path=dst,
                kind="video",
                provenance=Provenance(source="pexels", license="Pexels License"),
            )

    class _StillProvider:
        name = "still_prov"

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"still_{index}.png"
            dst.write_bytes(src_img.read_bytes())
            return MediaResult(
                path=dst,
                kind="image",
                provenance=Provenance(source="openai", license="AI-generated"),
            )

    specs = [
        SectionExpansionSpec(
            section_index=0,
            topic="Intro",
            stock_queries=("solar",),
            image_prompts=("dawn panels",),
            target_stock_clips=2,
            target_generated_stills=1,
            still_duration_s=0.6,
            canvas=(320, 180),
            fps=24,
        ),
        SectionExpansionSpec(
            section_index=1,
            topic="Body",
            stock_queries=("solar",),
            image_prompts=("dawn panels",),
            target_stock_clips=1,
            target_generated_stills=1,
            still_duration_s=0.6,
            canvas=(320, 180),
            fps=24,
        ),
    ]
    results = expand_sections(
        specs, tmp_path / "dedup_out", stock_provider=_RepeatingStock(), image_provider=_StillProvider()
    )
    total_stock = sum(len(r.stock_clips) for r in results)
    total_stills = sum(len(r.animated_still_clips) for r in results)
    # Identical bytes at different paths across sections must only be emitted once!
    assert total_stock == 1
    assert total_stills == 1

    # Verify real frame properties on both outputs using ffprobe.
    for clip in (*results[0].stock_clips, *results[0].animated_still_clips):
        info = probe(clip.path)
        vstream = next(s for s in info["streams"] if s.get("codec_type") == "video")
        assert int(vstream["width"]) == 320 and int(vstream["height"]) == 180
        assert vstream["codec_name"] == "h264"
        assert float(info["format"]["duration"]) >= 0.5


def test_f19_expand_director_shot_downloads_real_video_never_thumb_and_preserves_section_index(
    tmp_path: Path, monkeypatch
):
    """Finding #19: expand_director_shot must fetch real stock video (never thumb JPEG) and preserve shot section."""
    from types import SimpleNamespace

    from video_studio.director.expand_shots import expand_director_shot
    from video_studio.director.models import Candidate
    from video_studio.render import probe

    job_dir = tmp_path / "job"
    job_dir.mkdir(parents=True, exist_ok=True)
    thumb = job_dir / "preview.jpg"
    Image.new("RGB", (360, 640), (0, 140, 90)).save(thumb, format="JPEG")

    cand = Candidate(
        id="pexels-v1",
        source="pexels_video",
        kind="video",
        thumb="preview.jpg",
        url="https://example.org/clip.mp4",
        duration_s=5.0,
        license="test",
    )
    monkeypatch.setattr("video_studio.director.media.candidates_for", lambda *args, **kwargs: [cand])

    # 1. Without a stock fetcher to download cand.url, it must NOT silently turn preview.jpg into a 1-frame MP4.
    ctx_no_fetcher = SimpleNamespace(job_dir=job_dir, template=SimpleNamespace(canvas=(360, 640)))
    res_missing = expand_director_shot(
        ctx_no_fetcher, SimpleNamespace(id="s4", query="the sea"), None, tmp_path / "out_missing", duration_s=4.0
    )
    assert res_missing.section_index == 4
    assert res_missing.all_clips == ()
    assert any("no stock fetcher" in e for e in res_missing.skipped_errors)

    # 2. With ctx.deps.stock.fetch downloading the real video clip, it produces a real multi-frame 4.0s MP4.
    src_video = _make_test_mp4(tmp_path / "upstream_sea.mp4", duration_s=5.0, color="navy")
    fetch_calls: list[str] = []

    class _FakeStockFetcher:
        def fetch(self, c: Candidate, dest_dir: Path) -> Path:
            fetch_calls.append(c.id)
            dest_dir.mkdir(parents=True, exist_ok=True)
            out = dest_dir / f"{c.id}.mp4"
            out.write_bytes(src_video.read_bytes())
            return out

    ctx_with_fetcher = SimpleNamespace(
        job_dir=job_dir,
        template=SimpleNamespace(canvas=(360, 640)),
        deps=SimpleNamespace(stock=_FakeStockFetcher()),
    )
    res_ok = expand_director_shot(
        ctx_with_fetcher, SimpleNamespace(id="s4", query="the sea"), None, tmp_path / "out_ok", duration_s=4.0
    )
    assert fetch_calls == ["pexels-v1"]
    assert res_ok.section_index == 4
    assert len(res_ok.stock_clips) == 1
    clip = res_ok.stock_clips[0]
    assert clip.section_index == 4
    assert clip.shot_id == "s4"
    info = probe(clip.path)
    vstream = next(s for s in info["streams"] if s.get("codec_type") == "video")
    assert int(vstream["width"]) == 360 and int(vstream["height"]) == 640
    assert int(vstream["nb_frames"]) >= 100
    assert float(vstream["duration"]) == pytest.approx(4.0, abs=0.25)

    # 3. Assemble the expanded stock clip into a Timeline and render to verify end-to-end playability.
    import hashlib

    from video_studio.render import render
    from video_studio.timeline import Asset, Timeline, VisualClip

    render_job = tmp_path / "assembled_job"
    render_job.mkdir(parents=True, exist_ok=True)
    clip_copy = render_job / clip.path.name
    clip_copy.write_bytes(clip.path.read_bytes())
    tl = Timeline(
        width=360,
        height=640,
        fps=30,
        duration_ms=4000,
        assets=[
            Asset(
                id="v0",
                kind="video",
                path=clip_copy.name,
                sha256=hashlib.sha256(clip_copy.read_bytes()).hexdigest(),
                provenance=clip.provenance,
            )
        ],
        items=[VisualClip(asset_id="v0", start_ms=0, duration_ms=4000, motion="none")],
    )
    rendered_mp4 = render(tl, render_job, render_job / "work", render_job / "assembled.mp4")
    rendered_info = probe(rendered_mp4)
    rv = next(s for s in rendered_info["streams"] if s.get("codec_type") == "video")
    assert int(rv["nb_frames"]) >= 100
    assert float(rv["duration"]) == pytest.approx(4.0, abs=0.25)
