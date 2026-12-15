"""Tests for Agentic Director pacing controls, default Ken Burns/parallax motion,
>6s still beat splitting, reveal timing & ink-coverage/static-hold pixel detectors,
refine-loop recovery, and pacing_summary in production_log / run_summary.

All tests run completely offline (no .env, zero paid API calls). Real headless Chromium
tests run whenever Playwright/Chromium is installed and skip cleanly otherwise.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio.agentic_director.engine import (
    DEFAULT_CANVAS_MOTION_CODE,
    AgenticDirectorEngine,
    FakeDirectorBrain,
)
from video_studio.agentic_director.models import (
    BeatItem,
    DirectorRunSpec,
    StoryboardScene,
    StyleFrame,
)
from video_studio.agentic_director.motion_sandbox import (
    build_sandboxed_html,
    is_chromium_available,
    render_motion_scene,
)
from video_studio.agentic_director.pacing import (
    MAX_EMPTY_FRAME_S,
    MAX_STATIC_HOLD_S,
    MIN_INK_COVERAGE,
    STILL_SPLIT_THRESHOLD_S,
    apply_ken_burns_pillow,
    build_pacing_summary,
    can_parallax_split,
    inspect_clip_pacing,
    inspect_scene_pacing_frames,
    ken_burns_transform,
    max_reveal_duration_s,
    measure_frame_change,
    measure_frame_ink_coverage,
    split_long_still_scenes,
)
from video_studio.agentic_director.providers import OfflineFixtureMediaProvider
from video_studio.agentic_director.publish_kit import verify_publish_master
from video_studio.agentic_director.vision_critic import DeterministicVisionCritic
from video_studio.config import Settings
from video_studio.providers.budget import CostBudget


def _style_frame() -> StyleFrame:
    return StyleFrame(
        name="Archival Engraving Navy",
        palette={
            "bg": "#0E1626",
            "panel": "#1B2638",
            "accent": "#E0A63A",
            "accent2": "#9CC9E3",
            "ink": "#F3EAD7",
            "muted": "#8C97A8",
        },
        font_display="Georgia",
        font_body="Inter",
        lighting="crisp editorial contrast",
        illustration_style="1920s copperplate engraving",
        seed=435,
    )


def _make_textured_still(path: Path, width: int = 960, height: int = 540, seed_offset: int = 0) -> Path:
    """Create a richly textured deterministic test illustration suitable for Ken Burns + parallax."""
    img = Image.new("RGB", (width, height), "#152238")
    draw = ImageDraw.Draw(img)
    for x in range(0, width, 48):
        shade = 28 + ((x + seed_offset * 17) % 60)
        draw.line([(x, 0), (x + 120, height)], fill=(shade, shade + 24, shade + 56), width=6)
    for y in range(0, height, 40):
        draw.line([(0, y), (width, y)], fill=(45, 65, 95), width=2)
    # Distinct architectural focal shapes so zoom/pan produces unmistakable pixel motion.
    draw.rectangle([(180, 110), (width - 180, height - 110)], outline="#E0A63A", width=8)
    draw.ellipse([(width // 2 - 140, height // 2 - 140), (width // 2 + 140, height // 2 + 140)], fill="#2A4468")
    draw.ellipse([(width // 2 - 80, height // 2 - 80), (width // 2 + 80, height // 2 + 80)], fill="#E0A63A")
    draw.rectangle([(width // 2 - 220, height // 2 - 18), (width // 2 + 220, height // 2 + 18)], fill="#F3EAD7")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return path


def _make_blank_frame(
    path: Path,
    *,
    width: int = 640,
    height: int = 360,
    with_source_bar: bool = True,
    with_ai_badge: bool = False,
) -> Path:
    img = Image.new("RGB", (width, height), "#0E1626")
    draw = ImageDraw.Draw(img)
    if with_source_bar:
        # Bottom 6% runtime Source bar should NOT mask an empty scene!
        draw.rectangle([(32, int(height * 0.93)), (300, height - 4)], fill="#E2E8F0")
    if with_ai_badge:
        # Top-right AI badge should NOT mask an empty scene!
        draw.rectangle([(int(width * 0.72), 10), (width - 20, int(height * 0.11))], fill="#F8FAFC")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return path


def _make_populated_frame(path: Path, *, width: int = 640, height: int = 360, shift_x: int = 0) -> Path:
    img = Image.new("RGB", (width, height), "#0E1626")
    draw = ImageDraw.Draw(img)
    draw.rectangle([(48, 36), (width - 48, 76)], fill="#F3EAD7")
    draw.rectangle([(48 + shift_x, 120), (360 + shift_x, 220)], fill="#E0A63A")
    draw.rectangle([(48, 250), (min(width - 48, 420 + shift_x), 290)], fill="#9CC9E3")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return path


# ---------- 1. Reveal timing cap, Ken Burns & parallax math ----------


@pytest.mark.parametrize(
    ("dur_s", "expected"),
    [
        (1.5, 0.375),
        (3.0, 0.75),
        (4.0, 1.0),
        (4.8, 1.2),
        (6.0, 1.2),
        (15.0, 1.2),
    ],
)
def test_max_reveal_duration_respects_min_1_2s_and_25_percent(dur_s: float, expected: float):
    assert max_reveal_duration_s(dur_s) == pytest.approx(expected, abs=1e-4)


def test_ken_burns_transform_and_pillow_parallax_produce_bounded_motion(tmp_path: Path):
    still = _make_textured_still(tmp_path / "still.png")
    assert can_parallax_split(still) is True

    flat = tmp_path / "flat.png"
    Image.new("RGB", (640, 360), "#0E1626").save(flat, format="PNG")
    assert can_parallax_split(flat) is False

    tiny = tmp_path / "tiny.png"
    Image.new("RGB", (120, 80), "#E0A63A").save(tiny, format="PNG")
    assert can_parallax_split(tiny) is False

    for preset in ("push_right", "push_left", "pull_up", "pan_right", "pan_left"):
        xf0 = ken_burns_transform(0.0, preset=preset, parallax=True)
        xf1 = ken_burns_transform(1.0, preset=preset, parallax=True)
        assert xf0["scale"] >= 1.06 and xf1["scale"] >= 1.06
        assert abs(xf0["tx_ratio"]) <= (xf0["scale"] - 1.0) * 0.45
        assert abs(xf1["tx_ratio"]) <= (xf1["scale"] - 1.0) * 0.45
        assert (xf0["scale"], xf0["tx_ratio"], xf0["ty_ratio"]) != (xf1["scale"], xf1["tx_ratio"], xf1["ty_ratio"])
        assert xf1["parallax_scale"] > xf1["scale"]

    with Image.open(still) as raw:
        f0 = apply_ken_burns_pillow(raw, width=640, height=360, progress=0.0, preset="push_right", parallax=True)
        f1 = apply_ken_burns_pillow(raw, width=640, height=360, progress=1.0, preset="push_right", parallax=True)
    mean_diff, changed_ratio = measure_frame_change(f0, f1)
    assert mean_diff > 2.0
    assert changed_ratio > 0.15


# ---------- 2. Splitting 15 s still scene into 2+ beats ----------


def test_split_long_still_scene_15s_into_three_beats_and_preserves_words():
    words = [f"word{i}" for i in range(36)]
    timings = [
        {"word": w, "start_s": round(i * (15.0 / 36.0), 4), "end_s": round((i + 0.85) * (15.0 / 36.0), 4)}
        for i, w in enumerate(words)
    ]
    scene = StoryboardScene(
        scene_id="S03",
        beat_id="B03",
        act_index=2,
        act_mood="analytical tension",
        title="The 1920 Census Standoff",
        narration_text=" ".join(words),
        target_duration_s=15.0,
        kind="ai_illustration",
        ai_generated=True,
        ai_badge_text="ILLUSTRATION · AI-GENERATED",
        visual_prompt="Archival engraving of a 1920s legislative ledger desk",
        source_line="National Archives 1920 Census",
        word_timings=timings,
        cue_anchors=[{"cue_word": "word20", "start_s": timings[20]["start_s"]}],
    )

    expanded, records = split_long_still_scenes([scene], max_still_s=STILL_SPLIT_THRESHOLD_S)
    assert len(records) == 1
    assert len(expanded) == 3
    assert [s.scene_id for s in expanded] == ["S03a", "S03b", "S03c"]
    assert all(s.target_duration_s <= STILL_SPLIT_THRESHOLD_S + 0.05 for s in expanded)
    assert sum(s.target_duration_s for s in expanded) == pytest.approx(15.0, abs=0.05)

    # Beat 0: primary Ken Burns still; Beat 1: code-drawn callout card over still; Beat 2: second generated image
    assert expanded[0].data_spec["split_visual_strategy"] == "ken_burns_still"
    assert expanded[1].data_spec["split_visual_strategy"] == "still_callout_card"
    assert expanded[1].data_spec["split_needs_new_image"] is False
    assert expanded[1].data_spec["split_shared_image_from"] == "S03a"
    assert expanded[1].data_spec["callout_quote"]
    assert expanded[2].data_spec["split_visual_strategy"] == "second_generated_image"
    assert expanded[2].data_spec["split_needs_new_image"] is True
    assert expanded[2].visual_prompt != expanded[0].visual_prompt

    # Distinct Ken Burns presets across beats and zero dropped words
    assert len({s.data_spec["motion_preset"] for s in expanded}) == 3
    reconstructed = [w["word"] for s in expanded for w in s.word_timings]
    assert reconstructed == words
    assert all(w["start_s"] >= 0.0 for s in expanded for w in s.word_timings)


def test_split_real_person_licensed_archive_never_requests_ai_image():
    scene = StoryboardScene(
        scene_id="S04",
        beat_id="B04",
        act_index=2,
        act_mood="analytical",
        title="Historic Floor Debate",
        narration_text="Lawmakers debated apportionment rules across three sessions of Congress.",
        target_duration_s=14.0,
        kind="licensed_archive",
        ai_generated=False,
        depicts_real_person=True,
        licensed_media_source="Library of Congress Public Domain Photo (1929)",
    )
    expanded, records = split_long_still_scenes([scene])
    assert len(records) == 1
    assert len(expanded) == 3
    assert all(not s.ai_generated for s in expanded)
    assert all(s.data_spec["split_visual_strategy"] != "second_generated_image" for s in expanded)


# ---------- 3. Deterministic empty-after-0.8s & static-hold pixel detectors ----------


def test_empty_after_0_8s_detector_flags_blank_even_with_chrome(tmp_path: Path):
    blank = _make_blank_frame(tmp_path / "blank.png", with_source_bar=True, with_ai_badge=True)
    pop = _make_populated_frame(tmp_path / "pop.png")

    assert measure_frame_ink_coverage(blank, exclude_top_right_badge=True) < MIN_INK_COVERAGE
    assert measure_frame_ink_coverage(pop, exclude_top_right_badge=True) > MIN_INK_COVERAGE * 4

    # Empty at 0.0, 0.8, 1.5 -> MUST flag near_empty_after_0.8s
    defects_bad, metrics_bad = inspect_scene_pacing_frames(
        [(0.0, blank), (0.8, blank), (1.5, blank), (2.5, pop)],
        scene_id="S07",
        duration_s=3.0,
        exclude_top_right_badge=True,
    )
    assert metrics_bad["near_empty_defect"] is True
    assert any(d.startswith("near_empty_after_0.8s:") for d in defects_bad)
    assert 0.8 in metrics_bad["empty_timestamps_after_0_8s"]

    # Empty at 0.0 and 0.4, populated by 0.8 -> MUST pass!
    defects_ok, metrics_ok = inspect_scene_pacing_frames(
        [(0.0, blank), (0.4, blank), (0.8, pop), (1.6, pop), (2.4, pop)],
        scene_id="S07",
        duration_s=2.4,
        exclude_top_right_badge=True,
    )
    assert metrics_ok["near_empty_defect"] is False
    assert not any(d.startswith("near_empty_after_0.8s:") for d in defects_ok)


def test_static_hold_detector_flags_over_4s_and_passes_smooth_motion(tmp_path: Path):
    still = _make_populated_frame(tmp_path / "static.png", shift_x=0)

    # 6 s completely static -> MUST flag static_hold_exceeded
    static_samples = [(t * 0.5, still) for t in range(13)]  # 0.0 .. 6.0 s
    defects_static, metrics_static = inspect_scene_pacing_frames(static_samples, scene_id="S26", duration_s=6.0)
    assert metrics_static["static_hold_defect"] is True
    assert metrics_static["longest_static_hold_s"] == pytest.approx(6.0, abs=0.05)
    assert any(d.startswith("static_hold_exceeded:") for d in defects_static)

    # 3.5 s static -> <= 4.0 s -> passes!
    short_samples = [(t * 0.5, still) for t in range(8)]  # 0.0 .. 3.5 s
    defects_short, metrics_short = inspect_scene_pacing_frames(short_samples, scene_id="S27", duration_s=3.5)
    assert metrics_short["static_hold_defect"] is False
    assert metrics_short["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
    assert not defects_short

    # Animates 0..1 s then freezes 1..7 s -> 6 s hold -> MUST flag!
    moved_frames = [_make_populated_frame(tmp_path / f"mv_{i}.png", shift_x=i * 30) for i in range(3)]
    freeze_samples = [(0.0, moved_frames[0]), (0.5, moved_frames[1]), (1.0, moved_frames[2])]
    freeze_samples.extend((1.0 + i * 0.5, moved_frames[2]) for i in range(1, 13))
    defects_freeze, metrics_freeze = inspect_scene_pacing_frames(freeze_samples, scene_id="S28", duration_s=7.0)
    assert metrics_freeze["static_hold_defect"] is True
    assert metrics_freeze["longest_static_hold_s"] == pytest.approx(6.0, abs=0.05)
    assert any(d.startswith("static_hold_exceeded:") for d in defects_freeze)

    # 8 s smooth Ken Burns motion -> anchor resets regularly -> longest_static_hold_s <= 2.0 s!
    src_still = _make_textured_still(tmp_path / "kb_src.png")
    kb_samples: list[tuple[float, Image.Image]] = []
    with Image.open(src_still) as raw:
        for step in range(17):  # 0.0 .. 8.0 s
            t_s = step * 0.5
            kb_samples.append(
                (t_s, apply_ken_burns_pillow(raw, width=640, height=360, progress=t_s / 8.0, parallax=True))
            )
    defects_kb, metrics_kb = inspect_scene_pacing_frames(kb_samples, scene_id="S29", duration_s=8.0)
    assert metrics_kb["static_hold_defect"] is False
    assert metrics_kb["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
    assert not defects_kb


def test_inspect_clip_pacing_on_real_mp4(tmp_path: Path):
    """Verify MP4-level pacing probe distinguishes a 6s static clip from a 6s Ken Burns moving clip."""
    from video_studio.agentic_director.motion_sandbox import _encode_png_sequence_to_mp4

    # 1. Static 6s MP4
    static_dir = tmp_path / "static_frames"
    static_dir.mkdir()
    base = _make_populated_frame(tmp_path / "s.png")
    for idx in range(24):  # 6s @ 4 fps
        (static_dir / f"frame_{idx:06d}.png").write_bytes(base.read_bytes())
    static_mp4 = tmp_path / "static.mp4"
    _encode_png_sequence_to_mp4(static_dir, static_mp4, width=640, height=360, fps=4, dur=6.0, timeout_s=60.0)
    defects_s, metrics_s = inspect_clip_pacing(static_mp4, scene_id="S_STATIC", duration_s=6.0)
    assert metrics_s["static_hold_defect"] is True
    assert any(d.startswith("static_hold_exceeded:") for d in defects_s)

    # 2. Moving 6s Ken Burns MP4
    moving_dir = tmp_path / "moving_frames"
    moving_dir.mkdir()
    src = _make_textured_still(tmp_path / "src.png")
    with Image.open(src) as raw:
        for idx in range(24):
            frame = apply_ken_burns_pillow(raw, width=640, height=360, progress=idx / 23.0, parallax=True)
            frame.save(moving_dir / f"frame_{idx:06d}.png", format="PNG")
    moving_mp4 = tmp_path / "moving.mp4"
    _encode_png_sequence_to_mp4(moving_dir, moving_mp4, width=640, height=360, fps=4, dur=6.0, timeout_s=60.0)
    defects_m, metrics_m = inspect_clip_pacing(moving_mp4, scene_id="S_MOVING", duration_s=6.0)
    assert metrics_m["static_hold_defect"] is False
    assert metrics_m["near_empty_defect"] is False
    assert not defects_m


# ---------- 4. End-to-End 15 s still scene -> motion + split + pacing_summary ----------


class _LongStillBrain(FakeDirectorBrain):
    """Emits one 15+ second AI illustration beat (live run 3 regression) + one short data beat."""

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        del spec, style_frame
        long_narration = (
            "After the nineteen twenty census revealed urban districts surging past rural counties, "
            "lawmakers entered a bitter nine year standoff across four congressional sessions, "
            "refusing to pass a single reapportionment bill until nineteen twenty nine finally froze "
            "the chamber at four hundred thirty five permanent seats nationwide."
        )
        return "The 15 Second Still Regression", [
            BeatItem(
                beat_id="B01",
                act_index=1,
                act_mood="analytical tension",
                title="The 1920 Census Standoff",
                narration=long_narration,
                scene_kind="ai_illustration",
                visual_intent="1920s archival copperplate engraving of ledger desk and marble chamber, no people",
                source_line="National Archives 1920 Census Bulletin",
                reveal_cue_word="1920",
            ),
            BeatItem(
                beat_id="B02",
                act_index=2,
                act_mood="resolving",
                title="435 Permanent Seats",
                narration="The chamber remained fixed at 435 seats ever since.",
                scene_kind="code_graphics",
                visual_intent="Counter to 435 seats",
                source_line="2 U.S.C. 2a",
                data_spec={"chart_type": "counter", "target_number": 435, "suffix": " SEATS"},
                reveal_cue_word="435",
            ),
        ]


def test_15s_still_scene_end_to_end_motion_split_and_budget_fallback(tmp_path: Path):
    # A. Ample budget -> splits into 3 beats: primary still (Ken Burns) + callout card + second generated image!
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
        brain=_LongStillBrain(),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.05),
        vision_critic=DeterministicVisionCritic(),
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=30,
        budget_usd=5.0,
        fps=6,
        offline_fixture=False,  # Keep full ~15 s narration duration without fixture truncation
    )
    out_dir = tmp_path / "split_run_full_budget"
    res = engine.run(spec, output_dir=out_dir)
    assert res.status == "awaiting_approval"

    plog = res.production_log
    scene_ids = [s["scene_id"] for s in plog["scenes"]]
    # S01 (~16s still) split into S01a, S01b, S01c; S02 stayed S02
    assert scene_ids[:3] == ["S01a", "S01b", "S01c"]
    assert "S02" in scene_ids

    s01a, s01b, s01c = plog["scenes"][:3]
    assert s01a["target_duration_s"] <= STILL_SPLIT_THRESHOLD_S + 0.05
    assert s01b["target_duration_s"] <= STILL_SPLIT_THRESHOLD_S + 0.05
    assert s01c["target_duration_s"] <= STILL_SPLIT_THRESHOLD_S + 0.05
    assert s01a["data_spec"]["split_visual_strategy"] == "ken_burns_still"
    assert s01b["data_spec"]["split_visual_strategy"] == "still_callout_card"
    assert s01c["data_spec"]["split_visual_strategy"] == "second_generated_image"
    # S01b reused S01a's image; S01c generated a distinct second image!
    assert s01b["asset_path"] == s01a["asset_path"]
    assert s01c["asset_path"] != s01a["asset_path"]
    assert Path(s01a["asset_path"]).is_file() and Path(s01c["asset_path"]).is_file()

    # Verify pacing_summary in production_log
    ps = plog["pacing_summary"]
    assert ps["shot_count"] == len(plog["scenes"]) >= 4
    assert ps["split_scenes_count"] == 1
    assert ps["median_shot_length_s"] > 0
    assert ps["median_shot_length_s"] <= STILL_SPLIT_THRESHOLD_S
    assert ps["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
    assert ps["cuts_per_min"] > 0
    assert ps["scenes_with_static_hold_defect"] == []
    assert ps["scenes_with_near_empty_defect"] == []

    probe = verify_publish_master(Path(plog["publish_kit"]["master_mp4_path"]), expected_format="16:9")
    assert probe["duration_s"] >= 14.0

    # B. Tight budget (allows 1 AI image at $0.05, rejects 2nd) -> beat 3 falls back cleanly to callout card!
    tight_budget = CostBudget(max_usd=0.07)
    out_dir_tight = tmp_path / "split_run_tight_budget"
    res_tight = engine.run(spec, output_dir=out_dir_tight, budget=tight_budget)
    assert res_tight.status == "awaiting_approval"
    plog_t = res_tight.production_log
    s01a_t, s01b_t, s01c_t = plog_t["scenes"][:3]
    assert s01c_t["data_spec"]["split_visual_strategy"] == "still_callout_card"
    assert s01c_t["asset_path"] == s01a_t["asset_path"]
    assert any(d.get("action") == "split_second_image_budget_fallback_to_callout" for d in plog_t["decisions"])


# ---------- 5. Refine loop triggered by empty-after-0.8s & static-hold defects ----------


class _PacingDefectBrain(FakeDirectorBrain):
    """Produces a single 6s code_graphics beat so pass 1 can inject empty/static pixels and pass 2 fixes them."""

    def __init__(self) -> None:
        super().__init__()
        self.refined_defects: list[list[str]] = []

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        del spec, style_frame
        return "Pacing Refine Test", [
            BeatItem(
                beat_id="B01",
                act_index=1,
                act_mood="analytical",
                title="435 Seats Since 1929",
                narration=(
                    "Congress froze the House at four hundred thirty five seats in nineteen twenty nine "
                    "and has never expanded the chamber again."
                ),
                scene_kind="code_graphics",
                visual_intent="Counter",
                source_line="U.S. Census Bureau",
                data_spec={"chart_type": "counter", "target_number": 435},
                reveal_cue_word="435",
            )
        ]

    def refine_scene(
        self,
        scene: StoryboardScene,
        defects: list[str],
        fix_notes: str,
        *,
        style_frame: StyleFrame | None = None,
    ) -> StoryboardScene:
        self.refined_defects.append(list(defects))
        return super().refine_scene(scene, defects, fix_notes, style_frame=style_frame)


@pytest.mark.parametrize("mode", ["empty_after_0_8s", "static_hold"])
def test_pacing_defects_trigger_refine_loop_and_recover(tmp_path: Path, mode: str):
    brain = _PacingDefectBrain()
    capture_calls = {"n": 0}

    def fake_capture(
        html_path: Path,
        frames_dir: Path,
        width: int,
        height: int,
        fps: int,
        total_frames: int,
        timeout_s: float,
    ) -> int:
        del html_path, timeout_s
        capture_calls["n"] += 1
        frames_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(total_frames):
            t_s = idx / max(1, fps)
            fp = frames_dir / f"frame_{idx:06d}.png"
            if capture_calls["n"] == 1:
                if mode == "empty_after_0_8s":
                    if t_s < 2.0:
                        _make_blank_frame(fp, width=width, height=height, with_source_bar=True)
                    else:
                        _make_populated_frame(fp, width=width, height=height, shift_x=idx * 8)
                else:
                    # Completely static for the full ~8 s scene!
                    _make_populated_frame(fp, width=width, height=height, shift_x=0)
            else:
                # Pass 2 (refined): immediate reveal + continuous smooth motion!
                _make_populated_frame(fp, width=width, height=height, shift_x=idx * 10)
        return total_frames

    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="chromium"),
        brain=brain,
        media_provider=OfflineFixtureMediaProvider(),
        vision_critic=DeterministicVisionCritic(),
        chromium_capture_fn=fake_capture,
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=10,
        fps=4,
        offline_fixture=False,
    )
    res = engine.run(spec, output_dir=tmp_path / f"refine_{mode}")
    assert res.status == "awaiting_approval"
    plog = res.production_log

    # Pass 1 caught the pacing defect, triggered refine_scene, and Pass 2 passed cleanly!
    assert len(plog["vision_passes"]) == 2
    p1_defects = plog["vision_passes"][0]["critiques"][0]["defects"]
    p2_passed = plog["vision_passes"][1]["critiques"][0]["passed"]
    expected_prefix = "near_empty_after_0.8s:" if mode == "empty_after_0_8s" else "static_hold_exceeded:"
    assert any(d.startswith(expected_prefix) for d in p1_defects)
    assert len(brain.refined_defects) == 1
    assert any(d.startswith(expected_prefix) for d in brain.refined_defects[0])
    assert p2_passed is True
    assert plog["pacing_summary"]["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
    assert plog["pacing_summary"]["scenes_with_static_hold_defect"] == []
    assert plog["pacing_summary"]["scenes_with_near_empty_defect"] == []


# ---------- 6. run_summary.json & production_log.json pacing_summary ----------


def test_run_summary_and_production_log_include_pacing_summary(tmp_path: Path, capsys):
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "director_live_run.py"
    spec_mod = importlib.util.spec_from_file_location("director_live_run_pacing_test", script_path)
    assert spec_mod is not None and spec_mod.loader is not None
    mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(mod)

    out_dir = tmp_path / "summary_pacing_out"
    rc = mod.main(
        [
            "--brief",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--format",
            "16:9",
            "--duration",
            "8",
            "--budget",
            "5",
            "--fps",
            "6",
            "--offline-fixture",
            "--out-dir",
            str(out_dir),
            "--json",
        ],
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    run_summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    plog = json.loads((out_dir / "production_log.json").read_text(encoding="utf-8"))

    for doc in (stdout_doc, run_summary, plog):
        ps = doc["pacing_summary"]
        assert "median_shot_length_s" in ps
        assert "longest_static_hold_s" in ps
        assert "cuts_per_min" in ps
        assert ps["shot_count"] >= 4
        assert ps["median_shot_length_s"] > 0
        assert ps["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
        assert ps["cuts_per_min"] > 0
    assert run_summary["pacing_summary"] == plog["pacing_summary"]


# ---------- 7. build_pacing_summary unit check ----------


def test_build_pacing_summary_math():
    scenes = [
        StoryboardScene("S01", "B01", 1, "m", "code_graphics", "T1", "N1", target_duration_s=4.0),
        StoryboardScene("S02a", "B02a", 1, "m", "ai_illustration", "T2", "N2", target_duration_s=5.0),
        StoryboardScene("S02b", "B02b", 1, "m", "ai_illustration", "T2", "N2", target_duration_s=5.0),
        StoryboardScene("S03", "B03", 2, "m", "code_graphics", "T3", "N3", target_duration_s=6.0),
    ]
    metrics = {
        "S01": {"longest_static_hold_s": 0.5, "min_ink_coverage_after_0_8s": 0.22},
        "S02a": {"longest_static_hold_s": 1.0, "min_ink_coverage_after_0_8s": 0.65},
        "S02b": {"longest_static_hold_s": 1.5, "min_ink_coverage_after_0_8s": 0.58},
        "S03": {"longest_static_hold_s": 0.8, "min_ink_coverage_after_0_8s": 0.30},
    }
    ps = build_pacing_summary(scenes, metrics, split_scenes_count=1, total_duration_s=20.0)
    assert ps["shot_count"] == 4
    assert ps["median_shot_length_s"] == pytest.approx(5.0, abs=1e-4)
    assert ps["longest_static_hold_s"] == pytest.approx(1.5, abs=1e-4)
    # 3 interior cuts across 20 s (1/3 min) = 9.0 cuts/min
    assert ps["cuts_per_min"] == pytest.approx(9.0, abs=1e-4)
    assert ps["split_scenes_count"] == 1


# ---------- 8. Real Headless Chromium Tests (skip cleanly if Chromium absent) ----------


@pytest.mark.skipif(not is_chromium_available(), reason="Headless Chromium / Playwright binary not installed")
def test_real_chromium_still_ken_burns_parallax_and_callout_beats(tmp_path: Path):
    sf = _style_frame()
    still1 = _make_textured_still(tmp_path / "still_1.png", seed_offset=1)
    still2 = _make_textured_still(tmp_path / "still_2.png", seed_offset=7)

    scene_15s = StoryboardScene(
        scene_id="S03",
        beat_id="B03",
        act_index=2,
        act_mood="analytical tension",
        kind="ai_illustration",
        title="The 1920 Census Standoff",
        narration_text=(
            "After the 1920 census showed cities overtaking rural counties, lawmakers stalled "
            "for nearly nine years before fixing the House at 435 seats in 1929."
        ),
        target_duration_s=15.0,
        ai_generated=True,
        ai_badge_text="ILLUSTRATION · AI-GENERATED",
        visual_prompt="1920s engraving of ledger desk",
        source_line="National Archives 1920 Census",
        asset_path=str(still1),
    )
    beats, _ = split_long_still_scenes([scene_15s])
    assert len(beats) == 3
    beats[0].asset_path = str(still1)
    beats[1].asset_path = str(still1)
    beats[2].asset_path = str(still2)

    for beat in beats:
        art = render_motion_scene(
            beat,
            sf,
            output_dir=tmp_path / "chromium_beats",
            width=640,
            height=360,
            fps=4,
            renderer="chromium",
            offline_fixture=False,
        )
        assert art.renderer_kind == "html_canvas_chromium"
        assert art.html_bundle_path is not None
        html = art.html_bundle_path.read_text(encoding="utf-8")
        assert 'id="base-image-parallax"' in html
        assert art.pacing_metrics["static_hold_defect"] is False
        assert art.pacing_metrics["near_empty_defect"] is False
        assert art.pacing_metrics["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
        assert (art.pacing_metrics["min_ink_coverage_after_0_8s"] or 0.0) >= MIN_INK_COVERAGE
        assert not any(
            d.startswith("static_hold_exceeded:") or d.startswith("near_empty_after_0.8s:") for d in art.runtime_defects
        )


@pytest.mark.skipif(not is_chromium_available(), reason="Headless Chromium / Playwright binary not installed")
def test_real_chromium_detects_slow_reveal_and_static_hold_defects(tmp_path: Path):
    sf = _style_frame()

    # 1. Slow reveal JS: stays completely empty until t = 2.0 s (> 0.8 s)
    slow_code = """
    function frame(t, api) {
      const { ctx, width, height, palette } = api;
      ctx.fillStyle = palette.bg || "#0E1626";
      ctx.fillRect(0, 0, width, height);
      if (t >= 2.0) {
        ctx.fillStyle = palette.accent || "#E0A63A";
        ctx.fillRect(80, 120, Math.min(width - 160, 180 + (t - 2.0) * 120), 100);
      }
    }
    """.strip()
    slow_scene = StoryboardScene(
        scene_id="S_SLOW",
        beat_id="B_SLOW",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title="Slow Reveal",
        narration_text="Slow reveal test.",
        target_duration_s=3.0,
        motion_code=slow_code,
    )
    art_slow = render_motion_scene(
        slow_scene,
        sf,
        output_dir=tmp_path / "chromium_slow",
        width=640,
        height=360,
        fps=4,
        renderer="chromium",
        offline_fixture=False,
    )
    assert art_slow.pacing_metrics["near_empty_defect"] is True
    assert any(d.startswith("near_empty_after_0.8s:") for d in art_slow.runtime_defects)

    # 2. Static hold JS: draws one static rectangle with zero motion for 5.5 s (> 4.0 s)
    static_code = """
    function frame(t, api) {
      const { ctx, width, height, palette } = api;
      ctx.fillStyle = palette.bg || "#0E1626";
      ctx.fillRect(0, 0, width, height);
      ctx.fillStyle = palette.accent || "#E0A63A";
      ctx.fillRect(80, 100, 320, 140);
    }
    """.strip()
    static_scene = StoryboardScene(
        scene_id="S_STATIC",
        beat_id="B_STATIC",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title="Static Hold",
        narration_text="Static hold test.",
        target_duration_s=5.5,
        motion_code=static_code,
    )
    art_static = render_motion_scene(
        static_scene,
        sf,
        output_dir=tmp_path / "chromium_static",
        width=640,
        height=360,
        fps=4,
        renderer="chromium",
        offline_fixture=False,
    )
    assert art_static.pacing_metrics["static_hold_defect"] is True
    assert art_static.pacing_metrics["longest_static_hold_s"] > MAX_STATIC_HOLD_S
    assert any(d.startswith("static_hold_exceeded:") for d in art_static.runtime_defects)

    # 3. Default canvas motion code in real Chromium passes both detectors cleanly!
    good_scene = StoryboardScene(
        scene_id="S_GOOD",
        beat_id="B_GOOD",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title="435 Seats Since 1929",
        narration_text="The House has been fixed at 435 seats since 1929.",
        target_duration_s=5.5,
        data_spec={"chart_type": "counter", "target_number": 435, "suffix": " SEATS"},
        motion_code=DEFAULT_CANVAS_MOTION_CODE,
    )
    art_good = render_motion_scene(
        good_scene,
        sf,
        output_dir=tmp_path / "chromium_good",
        width=640,
        height=360,
        fps=4,
        renderer="chromium",
        offline_fixture=False,
    )
    assert art_good.pacing_metrics["static_hold_defect"] is False
    assert art_good.pacing_metrics["near_empty_defect"] is False
    assert art_good.pacing_metrics["longest_static_hold_s"] <= MAX_STATIC_HOLD_S
    assert (art_good.pacing_metrics["min_ink_coverage_after_0_8s"] or 0.0) >= MIN_INK_COVERAGE
    assert build_sandboxed_html(DEFAULT_CANVAS_MOTION_CODE, params={"title": "T"}, width=640, height=360, fps=30)
    assert MAX_EMPTY_FRAME_S == 0.8
