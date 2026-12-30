"""Comprehensive unit & integration tests for the Agentic Director engine, swappable premium providers,
sandboxed motion graphics (no Remotion), audio QC, pixel vision critic, publish kit, and Fable 5.2 learnings a-j.
"""

from __future__ import annotations

import base64
import io
import json
import uuid
from pathlib import Path

import httpx
import pytest
from PIL import Image

from video_studio import proc
from video_studio.agentic_director.audio_qc import (
    compute_pace_stretch,
    diff_transcript_vs_script,
    rescale_word_timings,
)
from video_studio.agentic_director.engine import (
    AgenticDirectorEngine,
    FakeDirectorBrain,
    RealPersonVisualPolicyError,
    TopicGateError,
    _enforce_real_person_media_policy,
    evaluate_topic_gate,
)
from video_studio.agentic_director.models import (
    DirectorRunSpec,
    StoryboardScene,
    StyleFrame,
)
from video_studio.agentic_director.motion_sandbox import (
    MotionSandboxError,
    build_sandboxed_html,
    resolve_local_staging_dir,
    validate_motion_code,
)
from video_studio.agentic_director.providers import (
    ColabAccessError,
    ColabGpuProvider,
    CommercialLicenseError,
    FalPremiumProvider,
    GeminiImageProvider,
    HiggsfieldProvider,
    OfflineFixtureMediaProvider,
    VoicePolicyError,
    VoicePolicyValidator,
    check_commercial_license,
)
from video_studio.agentic_director.publish_kit import (
    MAX_YOUTUBE_DESCRIPTION_CHARS,
    PublishMasterRejectedError,
    build_thumbnail_with_clipping_check,
    verify_publish_master,
)
from video_studio.agentic_director.vision_critic import DeterministicVisionCritic
from video_studio.config import Settings
from video_studio.providers.budget import CostBudget


def _tiny_png_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), "#1E293B").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------- Fable (a): Topic gate ----------


def test_topic_gate_accepts_evergreen_and_rejects_likeness_or_unconfirmed_future():
    ok = evaluate_topic_gate(
        "Why the U.S. House has been frozen at 435 seats since 1929", knowledge_cutoff="2026-06-01"
    )
    assert ok.accepted is True
    assert ok.evergreen is True
    assert ok.no_living_person_likeness is True
    assert ok.past_knowledge_cutoff is False

    likeness = evaluate_topic_gate("Generate a deepfake synthetic likeness of a living senator explaining taxes")
    assert likeness.accepted is False
    assert likeness.no_living_person_likeness is False

    future_unconfirmed = evaluate_topic_gate(
        "Analysis of the 2027-02 congressional reapportionment vote", knowledge_cutoff="2026-06-01"
    )
    assert future_unconfirmed.accepted is False
    assert future_unconfirmed.past_knowledge_cutoff is True

    future_confirmed = evaluate_topic_gate(
        "Analysis of the 2027-02 congressional reapportionment vote",
        knowledge_cutoff="2026-06-01",
        research_confirmed=True,
    )
    assert future_confirmed.accepted is True
    assert future_confirmed.research_confirmed is True


# ---------- Fable (c): Sandbox no-Remotion, no-network, real-person media policy ----------


def test_motion_sandbox_blocks_remotion_and_network_apis():
    with pytest.raises(MotionSandboxError, match="Remotion"):
        validate_motion_code("import { AbsoluteFill, useCurrentFrame } from 'remotion';")
    with pytest.raises(MotionSandboxError, match="fetch"):
        validate_motion_code("function renderScene(ctx){ fetch('/secret'); }")
    with pytest.raises(MotionSandboxError, match="external URL"):
        validate_motion_code("function renderScene(ctx){ const u = 'https://evil.example/a.js'; }")
    with pytest.raises(MotionSandboxError, match="WebSocket"):
        validate_motion_code("function renderScene(ctx){ new WebSocket('ws://x'); }")

    valid_code = "function renderScene(ctx, t){ ctx.fillStyle='#0B1120'; ctx.fillRect(0,0,10,10); }"
    html = build_sandboxed_html(valid_code, params={"title": "Test"}, width=1280, height=720, fps=30)
    assert "connect-src 'none'" in html
    assert "renderScene" in html


def test_real_person_media_policy_blocks_ai_generation():
    ai_person = StoryboardScene(
        scene_id="S1",
        beat_id="B1",
        act_index=1,
        act_mood="analytical",
        kind="ai_illustration",
        title="Founding debate",
        narration_text="James Madison argued for representation.",
        target_duration_s=3.0,
        ai_generated=True,
        depicts_real_person=True,
    )
    with pytest.raises(RealPersonVisualPolicyError):
        _enforce_real_person_media_policy(ai_person)

    pd_person = StoryboardScene(
        scene_id="S2",
        beat_id="B2",
        act_index=1,
        act_mood="analytical",
        kind="licensed_archive",
        title="James Madison (1816)",
        narration_text="James Madison argued for representation.",
        target_duration_s=3.0,
        ai_generated=False,
        depicts_real_person=True,
        licensed_media_source="Wikimedia Commons Public Domain: Gilbert Stuart 1816 portrait",
    )
    _enforce_real_person_media_policy(pd_person)


# ---------- Fable (d), (e), (f): Transcript diff, voice policy, pace normalize ----------


def test_transcript_diff_catches_skipped_lines_and_spoken_style_prompts():
    ok = diff_transcript_vs_script(
        "The chamber froze at 435 seats in 1929.",
        "The chamber froze at 435 seats in 1929.",
        style_instructions="Documentary narrator, calm analytical register.",
    )
    assert ok.passed is True
    assert ok.spoken_style_prompt_detected is False

    skipped = diff_transcript_vs_script(
        "The chamber froze at 435 seats in 1929 and never expanded again.",
        "The chamber froze.",
    )
    assert skipped.passed is False
    assert "1929" in skipped.missing_words

    leaked_prompt = diff_transcript_vs_script(
        "The chamber froze at 435 seats.",
        "Documentary narrator calm tone the chamber froze at 435 seats.",
        style_instructions="Documentary narrator, calm tone.",
    )
    assert leaked_prompt.passed is False
    assert leaked_prompt.spoken_style_prompt_detected is True


def test_voice_policy_rejects_clones_and_enforces_single_consistent_model_and_paid_fal_default():
    with pytest.raises(VoicePolicyError, match="marketplace"):
        VoicePolicyValidator("fal-ai/gemini-tts:gemini-2.5-pro-tts", "fish-marketplace:real-politician-1")

    with pytest.raises(VoicePolicyError):
        VoicePolicyValidator("fal-ai/gemini-tts:gemini-2.5-pro-tts", "clone:celebrity")

    # Ops lesson (j): free-tier Gemini TTS auto-switches to paid fal endpoint
    vp = VoicePolicyValidator("gemini-3.8-flash-tts-free", "Charon")
    assert vp.voice_model == "fal-ai/gemini-tts:gemini-2.5-pro-tts"

    vp.record_scene_voice("S01", vp.voice_model, "Charon")
    with pytest.raises(VoicePolicyError, match="mismatch"):
        vp.record_scene_voice("S02", "other-tts-model", "Orus")

    # Full re-record on one model is explicitly allowed
    vp.reset_for_full_rerecord("fal-ai/gemini-tts:gemini-2.5-pro-tts", "Orus")
    vp.record_scene_voice("S01", vp.voice_model, "Orus")
    vp.record_scene_voice("S02", vp.voice_model, "Orus")
    assert vp.is_consistent is True


def test_pace_normalize_clamps_to_13_percent_and_rescales_word_timings():
    factor_slow, norm_slow = compute_pace_stretch(110.0)
    assert factor_slow == pytest.approx(1.13, abs=1e-4)
    assert norm_slow == pytest.approx(124.3, abs=0.2)

    factor_fast, norm_fast = compute_pace_stretch(185.0)
    assert factor_fast == pytest.approx(0.87, abs=1e-4)
    assert norm_fast == pytest.approx(160.95, abs=0.2)

    factor_ok, norm_ok = compute_pace_stretch(148.0)
    assert factor_ok == 1.0
    assert norm_ok == 148.0

    scaled = rescale_word_timings([{"word": "435", "start_s": 2.26, "end_s": 2.60}], 1.13)
    assert scaled[0]["start_s"] == pytest.approx(2.0, abs=0.01)


# ---------- Scope 2 & Fable (i): Swappable premium providers, budget ledger, commercial licenses, Colab gate ----------


def test_swappable_premium_providers_budget_ledger_and_license_checks(tmp_path: Path):
    style = FakeDirectorBrain().design_style_frame(DirectorRunSpec(brief="Test brief for providers"))
    png_b64 = _tiny_png_b64()
    budget = CostBudget(max_usd=5.0)
    cost_log = []

    # 1. Higgsfield (Nano Banana image + Seedance i2v)
    def hf_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["hf-api-key"] == "hf_id"
        assert req.headers["hf-secret"] == "hf_sec"
        if req.url.path.endswith("/images/generations"):
            return httpx.Response(200, json={"request_id": "hf_req_img_1", "cost_usd": 0.12, "image_base64": png_b64})
        if req.url.path.endswith("/videos/image-to-video"):
            return httpx.Response(200, json={"request_id": "hf_req_vid_1", "cost_usd": 0.35, "video_base64": png_b64})
        return httpx.Response(404)

    hf = HiggsfieldProvider("hf_id", "hf_sec", http_client=httpx.Client(transport=httpx.MockTransport(hf_handler)))
    img_res = hf.generate_image(
        "archival engraving",
        style_frame=style,
        out_path=tmp_path / "hf.png",
        width=640,
        height=360,
        budget=budget,
        cost_log=cost_log,
        idempotency_key="k1",
    )
    assert img_res.provider_request_id == "hf_req_img_1"
    assert img_res.commercial_allowed is True
    vid_res = hf.generate_video(
        "gentle pan",
        image_path=img_res.path,
        style_frame=style,
        out_path=tmp_path / "hf.mp4",
        width=640,
        height=360,
        duration_s=3.0,
        budget=budget,
        cost_log=cost_log,
        idempotency_key="k2",
    )
    assert vid_res.provider_request_id == "hf_req_vid_1"

    # 2. fal.ai
    def fal_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Key fal_key_123"
        return httpx.Response(
            200,
            headers={"x-fal-request-id": "fal_req_99"},
            json={"image_base64": png_b64, "cost_usd": 0.15},
        )

    fal = FalPremiumProvider("fal_key_123", http_client=httpx.Client(transport=httpx.MockTransport(fal_handler)))
    fal_res = fal.generate_image(
        "civic ledger",
        style_frame=style,
        out_path=tmp_path / "fal.png",
        width=640,
        height=360,
        budget=budget,
        cost_log=cost_log,
        idempotency_key="k3",
    )
    assert fal_res.provider_request_id == "fal_req_99"

    # 3. Gemini image provider
    def gem_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-goog-api-key"] == "gem_key_123"
        return httpx.Response(
            200,
            json={
                "responseId": "gem_req_77",
                "candidates": [{"content": {"parts": [{"inlineData": {"data": png_b64}}]}}],
            },
        )

    gem = GeminiImageProvider("gem_key_123", http_client=httpx.Client(transport=httpx.MockTransport(gem_handler)))
    gem_res = gem.generate_image(
        "chamber sketch",
        style_frame=style,
        out_path=tmp_path / "gem.png",
        width=640,
        height=360,
        budget=budget,
        cost_log=cost_log,
        idempotency_key="k4",
    )
    assert gem_res.provider_request_id == "gem_req_77"

    # 4. Commercial license check blocks non-commercial weights
    with pytest.raises(CommercialLicenseError, match="NOT commercially licensed"):
        check_commercial_license("colab", "flux.1-dev")

    # 5. Owner-only Colab GPU backend rejects disabled or non-owner tenant, succeeds & disconnects for owner
    owner_id = uuid.uuid4()
    other_id = uuid.uuid4()
    disabled_settings = Settings(_env_file=None, colab_enabled=False)
    with pytest.raises(ColabAccessError):
        ColabGpuProvider(disabled_settings, tenant_id=str(owner_id)).generate_image(
            "test",
            style_frame=style,
            out_path=tmp_path / "c0.png",
            width=640,
            height=360,
            budget=budget,
            cost_log=cost_log,
            idempotency_key="k5",
        )

    owner_settings = Settings(
        _env_file=None,
        colab_enabled=True,
        colab_owner_tenant_ids=frozenset({owner_id}),
        colab_endpoint_url="https://colab-owner.example.test",
    )
    with pytest.raises(ColabAccessError):
        ColabGpuProvider(owner_settings, tenant_id=str(other_id)).generate_image(
            "test",
            style_frame=style,
            out_path=tmp_path / "c1.png",
            width=640,
            height=360,
            budget=budget,
            cost_log=cost_log,
            idempotency_key="k6",
        )

    colab_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"request_id": "colab_req_1", "image_base64": png_b64})
        )
    )
    colab = ColabGpuProvider(owner_settings, tenant_id=str(owner_id), http_client=colab_http)
    colab_res = colab.generate_image(
        "owner render",
        style_frame=style,
        out_path=tmp_path / "c2.png",
        width=640,
        height=360,
        budget=budget,
        cost_log=cost_log,
        idempotency_key="k7",
    )
    assert colab_res.provider_request_id == "colab_req_1"
    assert colab.disconnected is True
    assert len(cost_log) == 5
    assert budget.spent_usd == pytest.approx(0.12 + 0.35 + 0.15 + 0.04 + 0.01, abs=1e-4)


# ---------- Fable (h): Publish master rejects full-range yuvj420p; thumbnail clipping check ----------


def test_verify_publish_master_rejects_full_range_yuvj420p(tmp_path: Path):
    bad_mp4 = tmp_path / "full_range.mp4"
    res = proc.run_bounded(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=640x360:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuvj420p",
            "-color_range",
            "pc",
            "-c:a",
            "aac",
            str(bad_mp4),
        ],
        timeout=30.0,
        text=True,
    )
    assert res.returncode == 0
    with pytest.raises(PublishMasterRejectedError, match="full-range"):
        verify_publish_master(bad_mp4, expected_format="16:9")


def test_thumbnail_clipping_check_and_local_ssd_staging(tmp_path: Path):
    style = StyleFrame(
        name="Test",
        palette={"bg": "#0B1120", "accent": "#F59E0B", "ink": "#F8FAFC"},
        font_display="Arial",
        font_body="Arial",
        lighting="crisp",
        illustration_style="editorial",
    )
    thumb, w, h, defects = build_thumbnail_with_clipping_check(
        "THE 1929 LAW THAT QUIETLY SHRANK YOUR VOTE",
        None,
        style,
        tmp_path / "thumb.jpg",
    )
    assert thumb.is_file()
    assert (w, h) == (1280, 720)
    assert not any(d.startswith("clipped_text:") for d in defects)

    # Ops lesson (j): external USB volume path triggers local SSD staging
    stage, used_ssd = resolve_local_staging_dir(Path("/Volumes/GDriveODEA/fake-out"))
    assert used_ssd is True
    assert not str(stage).startswith("/Volumes/")
    if stage.exists():
        stage.rmdir()


# ---------- End-to-end deterministic fake director + real offline 16:9 & 9:16 ffprobe render ----------


def test_external_tmpdir_does_not_defeat_local_browser_staging(monkeypatch, tmp_path: Path):
    from video_studio.agentic_director import motion_sandbox

    monkeypatch.setattr(motion_sandbox.tempfile, "gettempdir", lambda: "/Volumes/External/archive-tmp")
    stage, local = resolve_local_staging_dir(Path("/Volumes/External/render"))
    try:
        assert local is True
        assert not motion_sandbox.is_external_volume(stage)
        assert stage.is_dir()
    finally:
        stage.rmdir()


def test_agentic_director_end_to_end_16_9_with_critique_regeneration_and_ffprobe(tmp_path: Path):
    """Exercises the full open agentic loop:
    - Dynamic task planning
    - Topic gate (a)
    - Independent factcheck BEFORE narration with script rewrite (b)
    - Code-drawn data graphics (no Remotion) + AI-GENERATED tagged illustration (c)
    - Per-scene narration + word timestamps + pace normalize + multi-act ducked mix (d, e, f)
    - Failing pass-1 pixel critiques on BOTH an AI scene (regenerate) and a code-graphics scene (re_edit) -> pass 2 (g)
    - Offline 16:9 MP4 verified via ffprobe (yuv420p, tv range, bt709, audio, 0 black frames) + publish kit (h)
    - Cost log with provider request IDs & commercial license + honest not_verified list (i)
    - Human approval gate (`awaiting_approval`)
    """
    events: list[tuple[str, str | None, dict]] = []
    critic = DeterministicVisionCritic(
        scripted_failures={
            (1, "S01"): (["wrapped_headlines", "clipped_labels"], "re_edit", "Tighten title width and bar margins"),
            (1, "S03"): (["unreadable_text_on_bright_art"], "regenerate", "Add darker backdrop behind AI badge"),
        }
    )
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path),
        brain=FakeDirectorBrain(),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.05),
        vision_critic=critic,
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=8,
        budget_usd=2.0,
        offline_fixture=True,
    )
    res = engine.run(
        spec,
        output_dir=tmp_path / "run_16_9",
        emit_event=lambda et, st, pl: events.append((et, st, pl)),
    )

    assert res.status == "awaiting_approval"
    assert res.stage == "approval"
    assert len(res.task_list) >= 10
    assert any(et == "vision.critique" for et, _, _ in events)
    assert any(et == "director.awaiting_approval" for et, _, _ in events)

    plog = res.production_log
    # (a) Topic gate passed
    assert plog["topic_gate"]["accepted"] is True
    # (b) Factcheck before narration applied rewrite
    assert plog["factcheck"]["checked_before_narration"] is True
    assert len(plog["factcheck"]["claims"]) >= 3
    assert len(plog["factcheck"]["rewrites_applied"]) >= 1
    assert "except India" in plog["scenes"][0]["narration_text"]
    # (c) Code-drawn graphics backbone + AI-GENERATED tag on illustration
    assert plog["scenes"][0]["kind"] == "code_graphics"
    assert plog["scenes"][0]["motion_code"]
    assert plog["scenes"][2]["ai_generated"] is True
    assert "AI-GENERATED" in plog["scenes"][2]["ai_badge_text"]
    # (d, e, f) Audio QC
    aqc = plog["audio_qc"]
    assert aqc["voice_is_stock_synthetic"] is True
    assert aqc["single_model_consistent"] is True
    assert aqc["sidechain_ducked"] is True
    assert aqc["apad_applied"] is True
    assert len(aqc["act_music_beds"]) >= 2  # multi-act, not one long track
    assert aqc["scenes"][0]["stretch_factor"] != 1.0  # raw 122 wpm normalized toward 132-158 wpm
    # (g) Vision critic pass 1 failed S01 (re_edit) & S03 (regenerate); pass 2 passed all!
    assert len(plog["vision_passes"]) == 2
    assert "S01" in plog["vision_passes"][0]["scenes_reedited"]
    assert "S03" in plog["vision_passes"][0]["scenes_regenerated"]
    assert plog["vision_passes"][1]["all_passed"] is True
    assert plog["whole_video_review"]["passed"] is True
    assert plog["whole_video_review"]["black_frames_count"] == 0
    # (h) Publish kit & real ffprobe verification
    kit = plog["publish_kit"]
    mp4 = Path(kit["master_mp4_path"])
    assert mp4.is_file()
    probe = verify_publish_master(mp4, expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080
    assert probe["pix_fmt"] == "yuv420p"
    assert probe["color_range"] == "tv"
    assert probe["color_primaries"] == "bt709"
    assert probe["codec_audio"] == "aac"
    assert probe["duration_s"] > 2.0
    assert probe["black_frames_count"] == 0
    assert Path(kit["thumbnail_path"]).is_file()
    assert (kit["thumbnail_width"], kit["thumbnail_height"]) == (1280, 720)
    assert Path(kit["captions_srt_path"]).is_file()
    assert Path(kit["sources_md_path"]).is_file()
    assert kit["description_chars"] <= MAX_YOUTUBE_DESCRIPTION_CHARS
    meta = json.loads(Path(kit["metadata_json_path"]).read_text(encoding="utf-8"))
    assert "AI disclosure" in meta["ai_disclosure"]
    assert len(meta["chapters"]) == 4
    # (i) Cost log + honest not_verified list
    assert len(plog["cost_log"]) == 2  # initial S03 + regenerated S03
    assert all(c["provider_request_id"] for c in plog["cost_log"])
    assert all(c["commercial_allowed"] is True for c in plog["cost_log"])
    assert any("nobody listened" in item.lower() for item in plog["not_verified"])


def test_agentic_director_supports_9_16_shorts_and_budget_halted_regen(tmp_path: Path):
    critic = DeterministicVisionCritic(
        scripted_failures={
            (1, "S03"): (["off_topic_stock"], "regenerate", "Retry within budget"),
        }
    )
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path),
        brain=FakeDirectorBrain(),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.06),
        vision_critic=critic,
    )
    # Budget of $0.08 allows initial S03 ($0.06) but halts regeneration ($0.06 more -> exceeds $0.08)!
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="9:16",
        target_duration_s=8,
        budget_usd=0.08,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "run_9_16")
    assert res.status == "awaiting_approval"
    assert res.production_log["vision_passes"][0]["budget_halted"] is True
    probe = verify_publish_master(Path(res.production_log["publish_kit"]["master_mp4_path"]), expected_format="9:16")
    assert probe["width"] == 1080 and probe["height"] == 1920


def test_agentic_director_rejects_bad_topic_in_engine(tmp_path: Path):
    engine = AgenticDirectorEngine(settings=Settings(_env_file=None, data_dir=tmp_path))
    spec = DirectorRunSpec(
        brief="Deepfake synthetic likeness of a living politician speaking about 2027 laws",
        format="16:9",
        target_duration_s=8,
        offline_fixture=True,
    )
    with pytest.raises(TopicGateError):
        engine.run(spec, output_dir=tmp_path / "rejected_run")
