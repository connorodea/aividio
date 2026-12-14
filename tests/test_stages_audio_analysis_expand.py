"""Offline tests for G21 (single stage & resume), G56 (audio-first export), and G131 (expand shots)."""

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
from video_studio.stage_runner import (
    LEGACY_JOB_TYPE_MAP,
    StageCheckpointError,
    StageContext,
    StageExecutionError,
    StageRunner,
    resolve_job_type_plan,
)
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
# G21: Single named stage execution + legacy job type map + safe resume
# ---------------------------------------------------------------------------


def test_g21_legacy_job_type_mapping_and_upload_safety():
    for key in (
        "full_pipeline",
        "script_only",
        "tts_only",
        "video_only",
        "thumbnail_only",
        "upload_only",
        "clip_from_source",
    ):
        assert key in LEGACY_JOB_TYPE_MAP
    upload_plan = resolve_job_type_plan("upload_only")
    assert upload_plan.upload_only is True
    assert upload_plan.requires_approval is True
    assert upload_plan.private_only is True


def test_g21_run_single_stage_and_resume_after_failure_with_digest_check(tmp_path: Path):
    calls: list[str] = []
    fail_once = {"narration": True}

    def run_script(ctx: StageContext) -> None:
        calls.append("script")
        p = ctx.work_dir / "script.json"
        p.write_text(json.dumps({"title": ctx.topic, "sentences": ["Hello."]}), encoding="utf-8")
        ctx.record_artifact("script_path", p)

    def run_narration(ctx: StageContext) -> None:
        calls.append("narration")
        if fail_once["narration"]:
            fail_once["narration"] = False
            raise RuntimeError("transient TTS outage")
        p = ctx.work_dir / "narration.wav"
        p.write_bytes(b"RIFFstub")
        ctx.record_artifact("narration_path", p)

    def run_captions(ctx: StageContext) -> None:
        calls.append("captions")
        p = ctx.work_dir / "words.json"
        p.write_text("[]", encoding="utf-8")
        ctx.record_artifact("words_path", p)

    def run_music(ctx: StageContext) -> None:
        calls.append("music")
        p = ctx.work_dir / "music.wav"
        p.write_bytes(b"music")
        ctx.record_artifact("music_path", p)

    def run_media(ctx: StageContext) -> None:
        calls.append("media")
        p = ctx.work_dir / "clip.mp4"
        p.write_bytes(b"mp4")
        ctx.record_artifact("media_path", p)

    def run_timeline(ctx: StageContext) -> None:
        calls.append("timeline")
        p = ctx.work_dir / "timeline.json"
        p.write_text("{}", encoding="utf-8")
        ctx.record_artifact("timeline_path", p)

    def run_render(ctx: StageContext) -> None:
        calls.append("render")
        p = ctx.work_dir / "output.mp4"
        p.write_bytes(b"video")
        ctx.record_artifact("video_path", p)

    def run_thumbnail(ctx: StageContext) -> None:
        calls.append("thumbnail")
        p = ctx.work_dir / "thumb.png"
        p.write_bytes(b"png")
        ctx.record_artifact("thumbnail_path", p)

    runner = StageRunner(
        {
            "script": run_script,
            "narration": run_narration,
            "captions": run_captions,
            "music": run_music,
            "media": run_media,
            "timeline": run_timeline,
            "render": run_render,
            "thumbnail": run_thumbnail,
        }
    )

    work_dir = tmp_path / "job1"
    ctx = StageContext(job_id="job-1", channel_id="ch-1", topic="Solar Power", work_dir=work_dir)

    # First run fails at narration after completing script.
    with pytest.raises(StageExecutionError) as exc:
        runner.run_plan("full_pipeline", ctx)
    assert exc.value.stage == "narration"
    assert calls == ["script", "narration"]

    # Cross-job or cross-channel resume must be refused.
    wrong_job = StageContext(job_id="job-other", channel_id="ch-1", work_dir=work_dir)
    with pytest.raises(StageCheckpointError, match="different job_id"):
        wrong_job.restore()
    wrong_channel = StageContext(job_id="job-1", channel_id="ch-other", work_dir=work_dir)
    with pytest.raises(StageCheckpointError, match="different channel_id"):
        wrong_channel.restore()

    # Resume from saved checkpoint skips script and finishes remaining stages.
    resumed_ctx = StageContext(job_id="job-1", channel_id="ch-1", topic="Solar Power", work_dir=work_dir)
    summary = runner.run_plan("full_pipeline", resumed_ctx, resume=True)
    assert summary.skipped_stages == ("script",)
    assert summary.executed_stages[0] == "narration"
    assert "thumbnail" in summary.completed_stages
    assert calls.count("script") == 1

    # Single named stage run works directly from saved files.
    single = runner.run_stage("thumbnail", resumed_ctx, restore_first=True)
    assert single.executed_stages == ("thumbnail",)

    # Tampered saved artifact fails resume integrity check.
    (work_dir / "script.json").write_text("tampered", encoding="utf-8")
    with pytest.raises(StageCheckpointError, match="SHA-256"):
        StageContext(job_id="job-1", channel_id="ch-1", work_dir=work_dir).restore()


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
# Findings #6 & #7: ModelRouter budget reservations, empty provider list, IDs, real executors
# ---------------------------------------------------------------------------


def test_f6_model_router_budget_per_attempt_empty_providers_and_parallel_cap(tmp_path: Path):
    from video_studio.director.model_router import ModelExecutionReceipt, SectionModelRouter
    from video_studio.providers.base import ProviderError

    # 1. Explicit empty available_providers=[] must NOT enable Replicate.
    empty_router = SectionModelRouter(available_providers=[])
    assert empty_router.select_model("nature").provider == "local"

    # 2. Nature section (first choice $0.04, fallback luma-ray $0.07) under $0.05 cap must refuse $0.07 fallback.
    called: list[str] = []

    def luma_spy(spec, prompt, duration, out, img):
        called.append(spec.alias)
        out.write_text("luma")
        return out

    def local_exec(spec, prompt, duration, out, img):
        called.append(spec.alias)
        out.write_text("local")
        return ModelExecutionReceipt(path=out, actual_usd=0.0)

    router = SectionModelRouter()
    res = router.generate_batch(
        [{"visual_type": "nature", "duration": 1.0, "prompt": "forest"}],
        tmp_path / "cap_run",
        executors={"luma-ray": luma_spy, "local": local_exec},
        max_cost_usd=0.05,
        parallel=False,
    )
    assert "luma-ray" not in called
    assert res["clips"][0]["source"] == "local/local"
    assert res["actual_cost_usd"] == 0.0

    # 3. Parallel fallback at cap + failed uncertain attempt counted in actual_cost_usd + receipt settlement.
    paid_calls: list[str] = []

    def flaky_hunyuan(spec, prompt, duration, out, img):
        paid_calls.append(f"{spec.alias}:{prompt}")
        if prompt == "fail_me":
            raise ProviderError("upstream timeout", retryable=True)
        out.write_text(f"paid:{prompt}")
        return ModelExecutionReceipt(path=out, actual_usd=0.035, provider_request_id="req-h1")

    res_par = router.generate_batch(
        [
            {"visual_type": "nature", "duration": 1.0, "prompt": "ok_one"},
            {"visual_type": "nature", "duration": 1.0, "prompt": "ok_two"},
        ],
        tmp_path / "par_cap",
        executors={"hunyuan-video": flaky_hunyuan, "local": local_exec},
        max_cost_usd=0.08,
        parallel=True,
        max_workers=2,
    )
    assert len(res_par["clips"]) == 2
    assert res_par["actual_cost_usd"] == pytest.approx(0.07, abs=1e-4)

    # Failed retryable attempt leaves fail-closed uncertain cost accounted in actual_cost_usd.
    res_fail = router.generate_batch(
        [{"visual_type": "nature", "duration": 1.0, "prompt": "fail_me"}],
        tmp_path / "fail_cap",
        executors={"hunyuan-video": flaky_hunyuan, "local": local_exec},
        max_cost_usd=0.10,
        parallel=False,
    )
    assert res_fail["clips"][0]["source"] == "local/local"
    assert res_fail["budget_uncertain_usd"] > 0
    assert res_fail["actual_cost_usd"] >= res_fail["budget_uncertain_usd"]


def test_f7_model_router_assigns_distinct_ids_rejects_dupes_and_has_default_executors(tmp_path: Path):
    from video_studio.config import Settings
    from video_studio.director.model_router import SectionModelRouter, build_director_executors
    from video_studio.render import probe

    def write_prompt(spec, prompt, duration, out, img):
        out.write_text(prompt)
        return out

    router = SectionModelRouter(available_providers=[])
    for parallel in (False, True):
        out_dir = tmp_path / f"unnumbered_{parallel}"
        res = router.generate_batch(
            [{"prompt": "first"}, {"prompt": "second"}],
            out_dir,
            executors={"local": write_prompt},
            parallel=parallel,
        )
        got = [(c["section_index"], Path(c["path"]).name, Path(c["path"]).read_text()) for c in res["clips"]]
        assert got == [(0, "section_000.mp4", "first"), (1, "section_001.mp4", "second")]

    # Duplicate section_number must be rejected before scheduling.
    with pytest.raises(ValueError, match="duplicate section_number"):
        router.generate_batch(
            [{"section_number": 2, "prompt": "a"}, {"section_number": 2, "prompt": "b"}],
            tmp_path / "dupes",
            executors={"local": write_prompt},
        )

    # Real default director local executor works without injected test executor.
    executors = build_director_executors(Settings(_env_file=None), canvas=(240, 240), fps=15)
    assert "local" in executors
    real_res = router.generate_batch(
        [{"prompt": "real local clip", "duration": 0.6}],
        tmp_path / "real_local",
        executors=executors,
        parallel=False,
    )
    clip_path = Path(real_res["clips"][0]["path"])
    assert clip_path.is_file()
    info = probe(clip_path)
    vstream = next(s for s in info["streams"] if s.get("codec_type") == "video")
    assert int(vstream["width"]) == 240 and int(vstream["height"]) == 240


# ---------------------------------------------------------------------------
# Finding #12: Real stage runner handlers, resume after failure, upload approval gate, CLI
# ---------------------------------------------------------------------------


def test_f12_stage_runner_real_stages_resume_and_upload_approval_refusal(tmp_path: Path, monkeypatch):
    from unittest.mock import Mock

    from video_studio.cli import main as cli_main
    from video_studio.config import Settings
    from video_studio.director.runner import resolve_director_job_type
    from video_studio.stage_runner import (
        StageApprovalError,
        StageContext,
        StageExecutionError,
        StageRunner,
        build_studio_stage_handlers,
    )

    # 1. Director job_type mapping refuses unapproved upload_only and maps script_only.
    with pytest.raises(StageApprovalError):
        resolve_director_job_type("upload_only", upload_approved=False)
    until, stages = resolve_director_job_type("script_only")
    assert until == "verify" and "script" in stages

    # 2. Unapproved upload_only plan MUST refuse BEFORE calling upload spy.
    work_u = tmp_path / "upload_test"
    work_u.mkdir()
    vid = work_u / "output.mp4"
    vid.write_bytes(b"fake-video")
    ctx_u = StageContext("job-u", work_u)
    ctx_u.record_artifact("video_path", vid)
    upload_spy = Mock()
    with pytest.raises(StageApprovalError):
        StageRunner({"upload": upload_spy}).run_plan("upload_only", ctx_u)
    assert upload_spy.call_count == 0

    # With explicit approval, private upload runs once.
    ctx_u.upload_approved = True
    StageRunner({"upload": upload_spy}).run_plan("upload_only", ctx_u)
    assert upload_spy.call_count == 1

    # 3. Real Studio stage handlers run real script stage, fail on narration, and resume cleanly.
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    handlers = build_studio_stage_handlers(settings)
    real_narration = handlers["narration"]
    fail_once = {"failed": False}

    def flaky_narration(c: StageContext) -> None:
        if not fail_once["failed"]:
            fail_once["failed"] = True
            raise RuntimeError("transient tts glitch")
        real_narration(c)

    work_r = tmp_path / "resume_real"
    runner = StageRunner({**handlers, "narration": flaky_narration})
    ctx_r = StageContext("job-real", work_r, topic="How tides work")
    runner.run_stage("script", ctx_r)
    assert (work_r / "script.json").is_file()
    with pytest.raises(StageExecutionError):
        runner.run_stage("narration", ctx_r)
    assert ctx_r.failed_stage == "narration"

    # Resume from saved checkpoint -> narration succeeds without re-running script.
    ctx_resumed = StageContext("job-real", work_r, topic="How tides work")
    summary = runner.run_stage("narration", ctx_resumed, restore_first=True)
    assert summary.executed_stages == ("narration",)
    assert "script" in summary.completed_stages and "narration" in summary.completed_stages
    assert (work_r / "narration.wav").is_file()

    # 4. Production CLI `production stages` executes real stage and refuses unapproved upload_only.
    monkeypatch.setattr("video_studio.config.get_settings", lambda: settings)
    rc_ok = cli_main(
        ["production", "stages", str(tmp_path / "cli_run"), "--job-type", "script_only", "--topic", "Stars"]
    )
    assert rc_ok == 0
    assert (tmp_path / "cli_run" / "script.json").is_file()
    rc_denied = cli_main(["production", "stages", str(tmp_path / "cli_run"), "--job-type", "upload_only"])
    assert rc_denied == 1


# ---------------------------------------------------------------------------
# Finding #18: Audio-only analysis transcribes file & preserves actual overlay words
# ---------------------------------------------------------------------------


def test_f18_audio_analysis_transcribes_file_only_and_preserves_overlay_words(tmp_path: Path, monkeypatch):
    from video_studio.align import Word
    from video_studio.audio_analysis import analyze_audio_export, plan_segment_visuals, segment_by_transcript
    from video_studio.cli import main as cli_main

    # 1. "Up 45%" must preserve actual words, never emit synthetic "Section 1".
    segs = segment_by_transcript([{"word": "Up", "start": 0.0, "end": 0.2}, {"word": "45%", "start": 0.25, "end": 0.6}])
    plans = plan_segment_visuals(segs)
    assert plans[0].text_overlay == "Up 45%"
    assert "Section" not in plans[0].text_overlay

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
