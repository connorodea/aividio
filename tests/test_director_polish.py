"""Tests for Agentic Director harness polish fixes (live run 3 defects):

1. Single normalized `Source:` prefix (strips leading `Source:`/`Sources:` case-insensitive).
2. Runtime title-safe area enforcement (>= 5% top margin, auto-shrink width, never draw above safe_top)
   + deterministic pixel edge-clipping check in pixel review.
3. Safe numeric data binding (missing/undefined/NaN never render as 0 -> render nothing + log
   critique defect "missing value" so the critic/refine loop repairs it).
4. Deterministic WCAG-style luminance contrast check in pixel review (flags faint scenes like S01).
5. Cost controls: `VS_AGENTIC_DIRECTOR_REPAIR_MODEL` (default `anthropic/claude-sonnet-5.5`) for
   repair/refine attempts after first Opus draft, repair cap of 2 per scene, per-step cost breakdown
   + `cost_per_finished_minute_usd` in `production_log.json` and `run_summary.json`.

All tests run completely offline (no .env, zero paid API calls). Real Chromium tests skip only when
no Playwright/Chromium binary is installed.
"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont

from video_studio.agentic_director.brain import (
    DEFAULT_REPAIR_MODEL,
    OpenRouterDirectorBrain,
)
from video_studio.agentic_director.engine import (
    DEFAULT_CANVAS_MOTION_CODE,
    AgenticDirectorEngine,
    FakeDirectorBrain,
)
from video_studio.agentic_director.models import (
    BeatItem,
    CostLogEntry,
    DirectorRunSpec,
    StoryboardScene,
    StyleFrame,
    summarize_step_costs,
)
from video_studio.agentic_director.motion_sandbox import (
    build_sandboxed_html,
    compute_title_safe_box,
    format_bound_number,
    is_chromium_available,
    normalize_source_line,
    parse_bound_number,
    render_data_graphic_frame,
    render_motion_scene,
)
from video_studio.agentic_director.providers import OfflineFixtureMediaProvider
from video_studio.agentic_director.vision_critic import (
    MIN_CONTRAST_RATIO,
    DeterministicVisionCritic,
    build_contact_sheet,
    check_frame_edge_clipping,
    measure_frame_contrast,
    relative_luminance,
    wcag_contrast_ratio,
)
from video_studio.config import Settings
from video_studio.providers.budget import CostBudget


def _style_frame() -> StyleFrame:
    return StyleFrame(
        name="Archival Navy",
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
        illustration_style="archival engraving",
    )


def _scene(
    *,
    scene_id: str = "S01",
    title: str = "1911: The Last Expansion",
    source_line: str | None = "U.S. Census Bureau",
    data_spec: dict[str, Any] | None = None,
    motion_code: str | None = None,
) -> StoryboardScene:
    return StoryboardScene(
        scene_id=scene_id,
        beat_id="B01",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title=title,
        narration_text="In 1911 Congress set the House at 435 seats.",
        target_duration_s=1.5,
        source_line=source_line,
        data_spec=dict(data_spec or {}),
        motion_code=motion_code,
        word_timings=[{"word": "435", "start_s": 0.2, "end_s": 0.5}],
        cue_anchors=[{"cue_word": "435", "start_s": 0.2}],
    )


def _or_resp(content: Any, *, req_id: str = "or-1", cost: float = 0.02) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content)
    return httpx.Response(
        200,
        json={
            "id": req_id,
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 200, "cost": cost},
        },
    )


# ---------- 1. Doubled source prefix ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Source: U.S. Census Bureau", "U.S. Census Bureau"),
        ("source: U.S. Census Bureau", "U.S. Census Bureau"),
        ("SOURCES: 2 U.S.C. 2a; CRS", "2 U.S.C. 2a; CRS"),
        ("Source: Source: Sources: National Archives", "National Archives"),
        ("  SOURCE :  Apportionment Act of 1911  ", "Apportionment Act of 1911"),
        ("U.S. Constitution, Art. I, Sec. 2", "U.S. Constitution, Art. I, Sec. 2"),
        ("Source:   ", ""),
        (None, ""),
    ],
)
def test_normalize_source_line_strips_leading_prefixes(raw: str | None, expected: str):
    assert normalize_source_line(raw) == expected


def test_html_and_pillow_render_single_source_prefix(tmp_path: Path):
    html = build_sandboxed_html(
        "function frame(t, api) {}",
        params={"title": "Test", "source_line": "Source: Apportionment Act of 1911"},
        width=1280,
        height=720,
        fps=30,
        source_line="SOURCE: Source: Apportionment Act of 1911",
    )
    assert ">Source: Apportionment Act of 1911</div>" in html
    assert "Source: Source:" not in html
    assert '"source_line": "Apportionment Act of 1911"' in html

    empty_src_html = build_sandboxed_html(
        "function frame(t, api) {}",
        params={"title": "Test"},
        width=1280,
        height=720,
        fps=30,
        source_line="Sources:   ",
    )
    assert 'id="vs-source-line"' not in empty_src_html

    # Pillow fallback also succeeds with repeated prefix without doubling.
    out = render_data_graphic_frame(
        _scene(source_line="Source: National Archives", data_spec={"chart_type": "counter", "target_number": 435}),
        _style_frame(),
        width=960,
        height=540,
        progress=0.8,
        out_path=tmp_path / "pillow_src.png",
    )
    assert out.is_file()


# ---------- 2. Title clipping & edge-clipping pixel check ----------


def test_title_safe_box_and_contact_sheet_header_do_not_clip(tmp_path: Path):
    box_hd = compute_title_safe_box(1920, 1080)
    assert box_hd["top"] >= math.ceil(1080 * 0.05)
    assert box_hd["left"] >= math.ceil(1920 * 0.05)
    assert box_hd["max_width"] <= 1920 - 2 * box_hd["left"]

    box_916 = compute_title_safe_box(1080, 1920)
    assert box_916["top"] >= math.ceil(1920 * 0.05)

    # Pillow fallback with a very long headline shrinks to fit and stays clear of frame edges.
    long_title = "A Very Long Documentary Headline About Congressional Apportionment Math Since 1929"
    frame_path = render_data_graphic_frame(
        _scene(title=long_title, data_spec={"chart_type": "counter", "target_number": 435}),
        _style_frame(),
        width=960,
        height=540,
        progress=0.9,
        out_path=tmp_path / "long_title.png",
    )
    assert check_frame_edge_clipping(frame_path) == []

    # Contact sheet uses dedicated header strip so tile labels never paint over scene top titles.
    sheet = build_contact_sheet(
        [frame_path], tmp_path / "sheet.jpg", labels=["S04 v1"], tile_width=480, tile_height=270
    )
    with Image.open(sheet) as im:
        assert im.height > 270


def test_deterministic_edge_clipping_check_flags_top_edge_text_and_passes_safe_text(tmp_path: Path):
    font = ImageFont.load_default()
    # Clipped frame: bright title text painted right at y=0 touching the top edge.
    clipped = tmp_path / "clipped_top.png"
    img = Image.new("RGB", (640, 360), "#0E1626")
    draw = ImageDraw.Draw(img)
    draw.rectangle([(40, 0), (360, 12)], fill="#F8FAFC")
    draw.text((40, 0), "CLIPPED HEADLINE AT TOP EDGE", fill="#F8FAFC", font=font)
    img.save(clipped)

    assert "top" in check_frame_edge_clipping(clipped)

    critic = DeterministicVisionCritic()
    crit = critic.critique_scene(
        scene=_scene(scene_id="S04", title="The Census Congress Ignored"),
        pass_number=1,
        brief="Test",
        style_frame=_style_frame(),
        benchmark_profile={},
        frame_paths=[clipped],
    )
    assert crit.passed is False
    assert crit.action == "re_edit"
    assert any(d.startswith("edge_clipped_text:top:") for d in crit.defects)

    # Safe frame: text well inside >= 5% safe margin (y >= 18 on 360px height).
    safe = tmp_path / "safe_top.png"
    img2 = Image.new("RGB", (640, 360), "#0E1626")
    draw2 = ImageDraw.Draw(img2)
    draw2.rectangle([(48, 36), (380, 64)], fill="#F8FAFC")
    img2.save(safe)

    assert check_frame_edge_clipping(safe) == []
    crit_ok = critic.critique_scene(
        scene=_scene(scene_id="S04", title="The Census Congress Ignored"),
        pass_number=1,
        brief="Test",
        style_frame=_style_frame(),
        benchmark_profile={},
        frame_paths=[safe],
    )
    assert crit_ok.passed is True
    assert crit_ok.defects == []


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_real_chromium_runtime_enforces_title_safe_top_and_shrinks_wide_title(tmp_path: Path):
    """Hostile JS tries to draw a giant title at y=0; runtime must push it >= safe_top and shrink to fit width."""
    hostile_code = """
    function frame(t, api) {
      const { ctx, width, height, palette } = api;
      ctx.fillStyle = palette.bg || "#0E1626";
      ctx.fillRect(0, 0, width, height);
      ctx.fillStyle = "#F8FAFC";
      ctx.textAlign = "left";
      ctx.textBaseline = "alphabetic";
      // Attempt to draw giant text clipped above y=0 and overflowing width!
      ctx.font = "800 96px Georgia, serif";
      ctx.fillText("THIS EXTREMELY WIDE HEADLINE WOULD CLIP AT TOP AND RIGHT EDGES", 32, 8);
    }
    """.strip()
    sc = _scene(
        scene_id="S09", title="Unequal by Design", source_line="Source: Census Bureau", motion_code=hostile_code
    )
    art = render_motion_scene(
        sc,
        _style_frame(),
        output_dir=tmp_path / "chromium_safe",
        width=640,
        height=360,
        fps=4,
        renderer="chromium",
        timeout_s=45.0,
    )
    assert art.renderer_kind == "html_canvas_chromium"
    assert art.html_bundle_path is not None
    html = art.html_bundle_path.read_text(encoding="utf-8")
    assert ">Source: Census Bureau</div>" in html
    assert "Source: Source:" not in html
    assert len(art.review_frames) >= 1
    for fp in art.review_frames:
        assert check_frame_edge_clipping(fp) == [], f"Runtime failed to protect frame edge on {fp.name}"
        assert measure_frame_contrast(fp) >= MIN_CONTRAST_RATIO


# ---------- 3. Safe data binding ("missing value") ----------


def test_bound_number_helpers_never_default_missing_or_nan_to_zero():
    for bad in (None, "", "   ", float("nan"), float("inf"), float("-inf"), "not-a-number", True, False):
        defects: list[str] = []
        assert parse_bound_number(bad, defects=defects) is None
        assert "missing value" in defects
        defects2: list[str] = []
        assert format_bound_number(bad, defects=defects2) == ""
        assert "missing value" in defects2

    ok_defects: list[str] = []
    assert format_bound_number(0, defects=ok_defects) == "0"
    assert format_bound_number(210000, defects=ok_defects) == "210,000"
    assert ok_defects == []


def test_pillow_missing_value_logs_critique_defect_and_triggers_refine_loop(tmp_path: Path):
    """S01 starts with missing target_number -> renders nothing + logs 'missing value' -> refine fixes it."""

    class _MissingValueBrain(FakeDirectorBrain):
        def __init__(self) -> None:
            super().__init__()
            self.refine_calls: list[tuple[str, list[str]]] = []

        def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
            del spec, style_frame
            return (
                "1911 Apportionment",
                [
                    BeatItem(
                        beat_id="B01",
                        act_index=1,
                        act_mood="investigative",
                        title="1911: The Last Expansion",
                        narration="Each member then represented about two hundred ten thousand people.",
                        scene_kind="code_graphics",
                        visual_intent="Counter showing people per seat",
                        source_line="Source: Apportionment Act of 1911",
                        data_spec={"chart_type": "counter", "target_number": None, "suffix": " people per seat"},
                        reveal_cue_word="people",
                    )
                ],
            )

        def refine_scene(
            self,
            scene: StoryboardScene,
            defects: list[str],
            fix_notes: str,
            *,
            style_frame: StyleFrame | None = None,
        ) -> StoryboardScene:
            self.refine_calls.append((scene.scene_id, list(defects)))
            scene = super().refine_scene(scene, defects, fix_notes, style_frame=style_frame)
            scene.data_spec["target_number"] = 210000
            return scene

    brain = _MissingValueBrain()
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
        brain=brain,
        media_provider=OfflineFixtureMediaProvider(),
        vision_critic=DeterministicVisionCritic(),
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=4,
        fps=6,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "missing_val_run")
    assert res.status == "awaiting_approval"
    plog = res.production_log

    # Source prefix normalized once on the scene model too.
    assert plog["scenes"][0]["source_line"] == "Apportionment Act of 1911"
    # Pass 1 flagged "missing value" and triggered refine_scene; Pass 2 passed!
    assert len(plog["vision_passes"]) == 2
    assert "missing value" in plog["vision_passes"][0]["critiques"][0]["defects"]
    assert plog["vision_passes"][0]["critiques"][0]["passed"] is False
    assert brain.refine_calls and "missing value" in brain.refine_calls[0][1]
    assert plog["vision_passes"][1]["all_passed"] is True


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_real_chromium_missing_value_fmt_renders_nothing_and_logs_defect(tmp_path: Path):
    bad_binding_code = """
    function frame(t, api) {
      const { ctx, width, height, palette, params, fmt, bindValue } = api;
      ctx.fillStyle = palette.bg || "#0E1626";
      ctx.fillRect(0, 0, width, height);
      ctx.fillStyle = "#F3EAD7";
      ctx.font = "700 42px Georgia, serif";
      ctx.fillText(params.title || "1911", 64, 96);
      // Missing value passed to fmt() and bindValue() must return "" / null and log "missing value".
      const perSeat = bindValue("people_per_seat");
      const label = fmt(perSeat);
      ctx.font = "700 64px Georgia, serif";
      if (label) {
        ctx.fillText(label + " people per seat", 64, 220);
      }
      // Also guard direct NaN / undefined canvas fillText calls.
      ctx.fillText(NaN, 64, 280);
    }
    """.strip()
    sc = _scene(scene_id="S03", title="1911: The Last Expansion", data_spec={}, motion_code=bad_binding_code)
    art = render_motion_scene(
        sc,
        _style_frame(),
        output_dir=tmp_path / "chromium_missing_val",
        width=640,
        height=360,
        fps=4,
        renderer="chromium",
        timeout_s=45.0,
    )
    assert art.renderer_kind == "html_canvas_chromium"
    assert "missing value" in art.runtime_defects


# ---------- 4. Faint scene WCAG luminance contrast check ----------


def test_wcag_contrast_check_flags_faint_scene_even_with_bright_source_bar(tmp_path: Path):
    assert wcag_contrast_ratio(relative_luminance(255, 255, 255), relative_luminance(0, 0, 0)) == pytest.approx(
        21.0, abs=0.05
    )

    # Faint frame modeled on live run 3 S01: dark muted text on dark navy, plus bright white Source bar at bottom!
    faint = tmp_path / "faint_s01.png"
    img = Image.new("RGB", (640, 360), "#0E1626")
    draw = ImageDraw.Draw(img)
    draw.rectangle([(60, 80), (420, 140)], fill="#1B2332")  # ~1.3:1 contrast -> faint!
    # Bright runtime Source bar in bottom 5% must NOT mask the faint main scene.
    draw.rectangle([(32, 342), (380, 354)], fill="#E2E8F0")
    img.save(faint)

    ratio_faint = measure_frame_contrast(faint)
    assert ratio_faint < MIN_CONTRAST_RATIO

    critic = DeterministicVisionCritic()
    crit = critic.critique_scene(
        scene=_scene(scene_id="S01", title="Faint Scene"),
        pass_number=1,
        brief="Test",
        style_frame=_style_frame(),
        benchmark_profile={},
        frame_paths=[faint],
    )
    assert crit.passed is False
    assert crit.action == "re_edit"
    assert any(d.startswith("low_contrast:") for d in crit.defects)

    # Crisp frame passes comfortably above threshold.
    crisp = tmp_path / "crisp_s02.png"
    img2 = Image.new("RGB", (640, 360), "#0E1626")
    draw2 = ImageDraw.Draw(img2)
    draw2.rectangle([(60, 80), (420, 140)], fill="#F3EAD7")
    img2.save(crisp)

    assert measure_frame_contrast(crisp) > 10.0
    crit_ok = critic.critique_scene(
        scene=_scene(scene_id="S02", title="Crisp Scene"),
        pass_number=1,
        brief="Test",
        style_frame=_style_frame(),
        benchmark_profile={},
        frame_paths=[crisp],
    )
    assert crit_ok.passed is True
    assert crit_ok.defects == []


# ---------- 5. Cost split (Opus draft -> Sonnet 5.5 repair), cap=2, per-step cost + $/min ----------


def test_repair_model_config_default_and_env_override(monkeypatch):
    default_cfg = Settings(_env_file=None)
    assert default_cfg.agentic_director_model == "anthropic/claude-opus-5.5"
    assert default_cfg.agentic_director_repair_model == "anthropic/claude-sonnet-5.5"

    monkeypatch.setenv("VS_AGENTIC_DIRECTOR_REPAIR_MODEL", "anthropic/claude-haiku-5.5")
    override_cfg = Settings(_env_file=None)
    assert override_cfg.agentic_director_repair_model == "anthropic/claude-haiku-5.5"


def test_openrouter_brain_uses_opus_first_draft_and_sonnet_for_retries_repairs_and_refines():
    recorded: list[dict[str, Any]] = []
    call_idx = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        schema_name = (body.get("response_format") or {}).get("json_schema", {}).get("name", "")
        call_idx["n"] += 1
        recorded.append({"n": call_idx["n"], "model": body["model"], "schema": schema_name})

        # First write_motion_code attempt returns invalid JSON -> retry should switch to repair_model!
        if schema_name == "director_motion_code" and call_idx["n"] == 1:
            return _or_resp("not valid json {{{", req_id="req-1", cost=0.20)
        if schema_name == "director_motion_code":
            return _or_resp(
                {"code": "function frame(t, api) { api.ctx.fillRect(0, 0, 10, 10); }", "notes": "ok"},
                req_id=f"req-{call_idx['n']}",
                cost=0.04,
            )
        if schema_name == "director_scene_refine":
            return _or_resp(
                {
                    "title": "Refined Scene",
                    "visual_prompt": "High-contrast uncluttered engraving",
                    "ai_badge_text": "ILLUSTRATION · AI-GENERATED",
                    "notes": "fixed",
                },
                req_id=f"req-{call_idx['n']}",
                cost=0.03,
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    cost_log: list[CostLogEntry] = []
    budget = CostBudget(max_usd=5.0)
    brain = OpenRouterDirectorBrain(
        "or-test-key",
        model_name="anthropic/claude-opus-5.5",
        repair_model=DEFAULT_REPAIR_MODEL,
        http_client=http,
        budget=budget,
        cost_log=cost_log,
        run_id="cost-split",
    )
    sf = _style_frame()
    sc = _scene(scene_id="S01")

    # 1) First draft: attempt 0 = Opus, attempt 1 validation retry = Sonnet 5.5
    code1 = brain.write_motion_code(sc, sf)
    assert "function frame" in code1
    sc.motion_code = code1

    # 2) Clean first draft on S02 = Opus
    sc2 = _scene(scene_id="S02")
    brain.write_motion_code(sc2, sf)

    # 3) Runtime repair on S01 = Sonnet 5.5
    brain.write_motion_code(sc, sf, runtime_error="ReferenceError: x is not defined")

    # 4) Pixel-review refine_scene on code_graphics = Sonnet 5.5
    brain.refine_scene(sc, ["low_contrast"], "Raise text luminance", style_frame=sf)

    # 5) Pixel-review refine_scene on ai_illustration = Sonnet 5.5
    sc_ai = StoryboardScene(
        scene_id="S05",
        beat_id="B05",
        act_index=2,
        act_mood="tension",
        kind="ai_illustration",
        title="1920 Ledger",
        narration_text="Congress stalled.",
        target_duration_s=2.0,
        ai_generated=True,
        visual_prompt="1920 ledger desk",
    )
    brain.refine_scene(sc_ai, ["low_contrast"], "Boost contrast", style_frame=sf)

    assert [r["model"] for r in recorded] == [
        "anthropic/claude-opus-5.5",  # S01 v1 attempt 0 (first draft)
        "anthropic/claude-sonnet-5.5",  # S01 v1 attempt 1 (validation retry)
        "anthropic/claude-opus-5.5",  # S02 v1 attempt 0 (first draft)
        "anthropic/claude-sonnet-5.5",  # S01 runtime repair
        "anthropic/claude-sonnet-5.5",  # S01 refine_scene -> write_motion_code_repair
        "anthropic/claude-sonnet-5.5",  # S05 refine_scene (ai_illustration)
    ]

    steps = summarize_step_costs(cost_log)
    assert "write_motion_code" in steps
    assert "write_motion_code_repair" in steps
    assert "refine_scene" in steps
    assert steps["write_motion_code_repair"]["models"] == ["anthropic/claude-sonnet-5.5"]


def test_engine_caps_repairs_per_scene_at_two_across_motion_and_pixel_review(tmp_path: Path):
    class _CountingBrain(FakeDirectorBrain):
        def __init__(self) -> None:
            super().__init__()
            self.motion_calls: dict[str, int] = {}
            self.refine_calls: dict[str, int] = {}

        def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
            del spec, style_frame
            return (
                "Cap Test",
                [
                    BeatItem(
                        beat_id="B01",
                        act_index=1,
                        act_mood="analytical",
                        title="Scene One",
                        narration="Four hundred thirty five seats.",
                        scene_kind="code_graphics",
                        visual_intent="Counter",
                        source_line="U.S. Census",
                        data_spec={"chart_type": "counter", "target_number": 435},
                        reveal_cue_word="seats",
                    )
                ],
            )

        def write_motion_code(
            self,
            scene: StoryboardScene,
            style_frame: StyleFrame,
            *,
            defects: list[str] | None = None,
            fix_notes: str = "",
            runtime_error: str | None = None,
            console_errors: list[str] | None = None,
        ) -> str:
            del style_frame, defects, fix_notes, runtime_error, console_errors
            self.motion_calls[scene.scene_id] = self.motion_calls.get(scene.scene_id, 0) + 1
            return DEFAULT_CANVAS_MOTION_CODE

        def refine_scene(
            self,
            scene: StoryboardScene,
            defects: list[str],
            fix_notes: str,
            *,
            style_frame: StyleFrame | None = None,
        ) -> StoryboardScene:
            self.refine_calls[scene.scene_id] = self.refine_calls.get(scene.scene_id, 0) + 1
            return super().refine_scene(scene, defects, fix_notes, style_frame=style_frame)

    # Scripted failure on ALL 5 passes; cap of 2 repairs per scene must stop refining after 2!
    scripted = {(p, "S01"): (["low_contrast"], "re_edit", "Boost contrast") for p in range(1, 6)}
    brain = _CountingBrain()
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
        brain=brain,
        media_provider=OfflineFixtureMediaProvider(),
        vision_critic=DeterministicVisionCritic(scripted_failures=scripted),
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=4,
        fps=6,
        max_review_passes=5,
        max_repairs_per_scene=2,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "cap_run")
    assert res.status == "awaiting_approval"
    assert brain.refine_calls.get("S01", 0) == 2
    cap_decisions = [d for d in res.production_log["decisions"] if d.get("action") == "scene_repair_cap_reached"]
    assert len(cap_decisions) == 1
    assert cap_decisions[0]["cap"] == 2
    assert cap_decisions[0]["repairs_used"] == 2


def test_production_log_and_run_summary_record_per_step_cost_and_cost_per_finished_minute(tmp_path: Path, capsys):
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "director_live_run.py"
    spec_mod = importlib.util.spec_from_file_location("director_live_run_polish_test", script_path)
    assert spec_mod is not None and spec_mod.loader is not None
    mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(mod)

    models_seen: list[tuple[str, str]] = []
    req_n = {"n": 0}

    def or_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        schema_name = (body.get("response_format") or {}).get("json_schema", {}).get("name", "")
        models_seen.append((schema_name, body["model"]))
        req_n["n"] += 1
        rid = f"or-polish-{req_n['n']:03d}"

        if schema_name == "director_task_plan":
            return _or_resp(
                {
                    "tasks": [
                        {"id": "T01", "phase": "topic_gate", "title": "Topic gate"},
                        {"id": "T02", "phase": "research", "title": "Style frame"},
                        {"id": "T03", "phase": "beat_sheet", "title": "Beat sheet"},
                        {"id": "T04", "phase": "factcheck", "title": "Factcheck"},
                        {"id": "T05", "phase": "storyboard", "title": "Storyboard"},
                    ]
                },
                req_id=rid,
                cost=0.02,
            )
        if schema_name == "director_style_frame":
            return _or_resp(
                {
                    "name": "Editorial Navy",
                    "palette": {
                        "bg": "#0E1626",
                        "panel": "#1B2638",
                        "accent": "#E0A63A",
                        "accent2": "#9CC9E3",
                        "ink": "#F3EAD7",
                        "muted": "#8C97A8",
                    },
                    "font_display": "Georgia",
                    "font_body": "Inter",
                    "lighting": "crisp",
                    "illustration_style": "engraving",
                    "seed": 435,
                },
                req_id=rid,
                cost=0.02,
            )
        if schema_name == "director_beat_sheet":
            return _or_resp(
                {
                    "title": "435 Seats",
                    "beats": [
                        {
                            "beat_id": "B01",
                            "act_index": 1,
                            "act_mood": "analytical",
                            "title": "435 Seats Since 1929",
                            "narration": "Congress froze the House at 435 seats in 1929.",
                            "scene_kind": "code_graphics",
                            "visual_intent": "Counter",
                            "source_line": "Source: U.S. Census Bureau",
                            "data_spec": {"chart_type": "counter", "target_number": 435},
                            "depicts_real_person": False,
                            "reveal_cue_word": "435",
                        }
                    ],
                },
                req_id=rid,
                cost=0.05,
            )
        if schema_name == "director_factcheck":
            return _or_resp(
                {
                    "claims": [
                        {
                            "claim_id": "C01",
                            "beat_id": "B01",
                            "claim_text": "Congress froze the House at 435 seats in 1929.",
                            "verdict": "true",
                            "source_url": "https://openalex.org/W435",
                            "source_title": "Reapportionment Act of 1929",
                            "excerpt": "Fixed at 435 seats in 1929.",
                            "script_rewrite": None,
                        }
                    ]
                },
                req_id=rid,
                cost=0.03,
            )
        if schema_name == "director_motion_code":
            return _or_resp({"code": DEFAULT_CANVAS_MOTION_CODE, "notes": "ok"}, req_id=rid, cost=0.18)
        if schema_name == "director_vision_critique":
            user_blocks = body["messages"][1]["content"]
            meta = json.loads(user_blocks[0]["text"])
            if meta["pass_number"] == 1:
                return _or_resp(
                    {
                        "scores": {
                            "relevance": 8.0,
                            "composition": 5.5,
                            "legibility": 5.5,
                            "consistency": 8.0,
                            "pacing": 8.0,
                            "hook_strength": 8.0,
                        },
                        "defects": ["tighten_layout"],
                        "passed": False,
                        "action": "re_edit",
                        "fix_notes": "Tighten typography spacing.",
                    },
                    req_id=rid,
                    cost=0.04,
                )
            return _or_resp(
                {
                    "scores": {
                        "relevance": 9.0,
                        "composition": 9.0,
                        "legibility": 9.0,
                        "consistency": 9.0,
                        "pacing": 9.0,
                        "hook_strength": 9.0,
                    },
                    "defects": [],
                    "passed": True,
                    "action": "keep",
                    "fix_notes": "",
                },
                req_id=rid,
                cost=0.04,
            )
        if schema_name == "director_whole_video_review":
            return _or_resp(
                {
                    "scores": {
                        "relevance": 9.0,
                        "composition": 9.0,
                        "legibility": 9.0,
                        "consistency": 9.0,
                        "pacing": 9.0,
                        "hook_strength": 9.0,
                    },
                    "passed": True,
                    "defects": [],
                    "notes": "Looks great.",
                },
                req_id=rid,
                cost=0.03,
            )
        return httpx.Response(404)

    def research_handler(req: httpx.Request) -> httpx.Response:
        if "openalex.org" in req.url.host:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W435",
                            "display_name": "Reapportionment Act of 1929",
                            "publication_year": 2020,
                            "type": "article",
                            "abstract": "Congress fixed the House at 435 seats in 1929.",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"message": {"items": []}})

    def fake_capture(
        html_path: Path, frames_dir: Path, width: int, height: int, fps: int, total_frames: int, timeout_s: float
    ) -> int:
        del html_path, fps, timeout_s
        frames_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(total_frames):
            img = Image.new("RGB", (width, height), "#0E1626")
            draw = ImageDraw.Draw(img)
            draw.rectangle([(96, 84), (width - 96, 148)], fill="#F3EAD7")
            draw.rectangle([(96, height // 2), (96 + 240, height // 2 + 40)], fill="#E0A63A")
            img.save(frames_dir / f"frame_{idx:06d}.png", format="PNG")
        return total_frames

    out_dir = tmp_path / "live_summary_out"
    settings = Settings(
        _env_file=None,
        openrouter_api_key="or-test-key",
        data_dir=tmp_path,
        agentic_director_renderer="chromium",
    )
    rc = mod.main(
        [
            "--brief",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--format",
            "16:9",
            "--duration",
            "6",
            "--budget",
            "10",
            "--fps",
            "6",
            "--out-dir",
            str(out_dir),
            "--json",
        ],
        settings=settings,
        http_client=httpx.Client(transport=httpx.MockTransport(or_handler)),
        research_http_client=httpx.Client(transport=httpx.MockTransport(research_handler)),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.05),
        chromium_capture_fn=fake_capture,
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    run_summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    plog = json.loads((out_dir / "production_log.json").read_text(encoding="utf-8"))

    # Verify Opus for first motion code draft, Sonnet 5.5 for repair/refine!
    motion_models = [m for s, m in models_seen if s == "director_motion_code"]
    assert motion_models == ["anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5"]

    # Verify per-step cost & cost_per_finished_minute_usd in production_log + run_summary + stdout!
    assert run_summary["repair_model"] == "anthropic/claude-sonnet-5.5"
    assert run_summary["max_repairs_per_scene"] == 2
    assert plog["repair_model"] == "anthropic/claude-sonnet-5.5"
    assert "write_motion_code" in plog["cost_by_step"]
    assert "write_motion_code_repair" in plog["cost_by_step"]
    assert plog["cost_by_step"]["write_motion_code"]["models"] == ["anthropic/claude-opus-5.5"]
    assert plog["cost_by_step"]["write_motion_code_repair"]["models"] == ["anthropic/claude-sonnet-5.5"]
    assert run_summary["cost_by_step"] == plog["cost_by_step"]

    dur_s = float(plog["finished_duration_s"])
    assert dur_s > 0
    expected_per_min = round(float(plog["total_cost_usd"]) / (dur_s / 60.0), 6)
    assert plog["cost_per_finished_minute_usd"] == pytest.approx(expected_per_min, abs=1e-6)
    assert run_summary["cost_per_finished_minute_usd"] == pytest.approx(expected_per_min, abs=1e-6)
    assert stdout_doc["cost_per_finished_minute_usd"] == pytest.approx(expected_per_min, abs=1e-6)
