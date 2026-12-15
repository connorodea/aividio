"""Unit & integration tests for the live Agentic Director brain, sandboxed Chromium renderer,
OpenRouter vision critic -> refine_scene loop, and `scripts/director_live_run.py`.

All LLM/vision HTTP traffic uses `httpx.MockTransport` (zero real spend). The real headless
Chromium integration test skips cleanly if no Chromium/Playwright binary is installed.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from video_studio.agentic_director.brain import (
    BrainError,
    BrainParseError,
    OpenRouterDirectorBrain,
    parse_and_repair_json,
)
from video_studio.agentic_director.engine import AgenticDirectorEngine
from video_studio.agentic_director.models import (
    DirectorRunSpec,
    StoryboardScene,
    StyleFrame,
)
from video_studio.agentic_director.motion_sandbox import (
    SANDBOX_CSP,
    MotionSandboxError,
    build_sandboxed_html,
    is_chromium_available,
    render_motion_scene,
    resolve_motion_renderer,
    validate_motion_code,
)
from video_studio.agentic_director.providers import OfflineFixtureMediaProvider
from video_studio.agentic_director.publish_kit import verify_publish_master
from video_studio.agentic_director.vision_critic import OpenRouterVisionCritic
from video_studio.config import Settings
from video_studio.providers.budget import BudgetCapExceeded, CostBudget

SAMPLE_FRAME_CODE = """
function frame(t, api) {
  const { ctx, width, height, palette, params, io, fmt, cueAt } = api;
  ctx.fillStyle = palette.bg || "#0B1120";
  ctx.fillRect(0, 0, width, height);
  const startAt = cueAt("435", 0.1);
  const p = io(t, startAt, startAt + 0.8, 0, 1);
  ctx.fillStyle = palette.accent || "#F59E0B";
  ctx.fillRect(60, Math.round(height * 0.45), Math.max(12, Math.round((width - 120) * p)), 36);
  ctx.fillStyle = palette.ink || "#F8FAFC";
  ctx.font = "bold 48px sans-serif";
  ctx.fillText(String(params.title || "435") + " " + fmt(435 * p), 60, 120);
}
""".strip()

REFINED_FRAME_CODE = """
function frame(t, api) {
  const { ctx, width, height, palette, params, ramp } = api;
  ctx.fillStyle = palette.bg || "#0B1120";
  ctx.fillRect(0, 0, width, height);
  const p = ramp(t, 0.0, 0.7, 0, 1);
  ctx.fillStyle = palette.accent2 || "#38BDF8";
  ctx.fillRect(80, Math.round(height * 0.52), Math.max(20, Math.round((width - 160) * p)), 28);
  ctx.fillStyle = palette.ink || "#F8FAFC";
  ctx.font = "bold 36px sans-serif";
  ctx.fillText(String(params.title || "Refined").slice(0, 28), 80, 108);
}
""".strip()


def _or_response(content: Any, *, req_id: str = "gen-test-001", cost: float = 0.012) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content)
    return httpx.Response(
        200,
        json={
            "id": req_id,
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 250, "cost": cost},
        },
    )


def _fake_chromium_capture(
    html_path: Path,
    frames_dir: Path,
    width: int,
    height: int,
    fps: int,
    total_frames: int,
    timeout_s: float,
) -> int:
    """Fast deterministic fake Chromium capture that verifies HTML bundle presence and writes PNG frames."""
    del fps, timeout_s
    html = html_path.read_text(encoding="utf-8")
    assert "connect-src 'none'" in html
    assert "__vsRenderFrame" in html
    frames_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(total_frames):
        img = Image.new("RGB", (width, height), "#0B1120")
        draw = ImageDraw.Draw(img)
        frac = (idx + 1) / max(1, total_frames)
        bar_w = max(12, int((width - 120) * frac))
        draw.rectangle([(60, height // 2 - 20), (60 + bar_w, height // 2 + 20)], fill="#F59E0B")
        draw.rectangle([(60, 48), (min(width - 60, 420), 92)], fill="#F8FAFC")
        img.save(frames_dir / f"frame_{idx:06d}.png", format="PNG")
    return total_frames


def _make_full_openrouter_mock(*, fail_s01_pass1: bool = True) -> tuple[httpx.Client, list[dict[str, Any]]]:
    """Stateful MockTransport simulating all OpenRouterDirectorBrain + OpenRouterVisionCritic calls."""
    calls: list[dict[str, Any]] = []
    counter = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer or-live-test-key"
        body = json.loads(req.content)
        schema_name = (body.get("response_format") or {}).get("json_schema", {}).get("name", "")
        calls.append({"schema_name": schema_name, "model": body["model"], "messages": body["messages"]})
        counter["n"] += 1
        rid = f"or-req-{counter['n']:03d}"

        if schema_name == "director_task_plan":
            return _or_response(
                {
                    "tasks": [
                        {"id": "T01", "phase": "topic_gate", "title": "Verify evergreen topic"},
                        {"id": "T02", "phase": "research", "title": "Lock style frame"},
                        {"id": "T03", "phase": "beat_sheet", "title": "Write 2-act beat sheet"},
                        {"id": "T04", "phase": "factcheck", "title": "Verify primary claims"},
                        {"id": "T05", "phase": "storyboard", "title": "Assemble storyboard"},
                    ]
                },
                req_id=rid,
                cost=0.01,
            )

        if schema_name == "director_style_frame":
            return _or_response(
                {
                    "name": "Fable Archival Navy",
                    "palette": {
                        "bg": "#0A1020",
                        "panel": "#121B33",
                        "accent": "#F0B94A",
                        "accent2": "#8FD0FF",
                        "ink": "#F3ECDD",
                        "muted": "#9AA6C0",
                    },
                    "font_display": "Playfair Display",
                    "font_body": "Inter",
                    "lighting": "warm editorial contrast",
                    "illustration_style": "1920s archival copperplate engraving",
                    "seed": 435,
                },
                req_id=rid,
                cost=0.01,
            )

        if schema_name == "director_beat_sheet":
            return _or_response(
                {
                    "title": "The Number That Shrank Your Vote",
                    "beats": [
                        {
                            "beat_id": "B01",
                            "act_index": 1,
                            "act_mood": "curious investigative",
                            "title": "435 Seats Since 1929",
                            "narration": (
                                "In 1929 Congress froze the House at 435 seats, "
                                "making districts the highest in the world."
                            ),
                            "scene_kind": "code_graphics",
                            "visual_intent": "Animated counter jumping to 435 on the spoken word",
                            "source_line": "U.S. Census Bureau Apportionment Tables (1929-2020)",
                            "data_spec": {"chart_type": "counter", "target_number": 435, "suffix": " SEATS"},
                            "depicts_real_person": False,
                            "reveal_cue_word": "435",
                        },
                        {
                            "beat_id": "B02",
                            "act_index": 2,
                            "act_mood": "analytical tension",
                            "title": "1920 Census Ledger Desk",
                            "narration": "After the 1920 census, lawmakers stalled for nearly a decade.",
                            "scene_kind": "ai_illustration",
                            "visual_intent": "Engraving of a 1920s wooden ledger desk and brass lamp, no people",
                            "source_line": "National Archives 1920 Census Bulletin",
                            "depicts_real_person": False,
                            "reveal_cue_word": "1920",
                        },
                    ],
                },
                req_id=rid,
                cost=0.02,
            )

        if schema_name == "director_motion_code":
            user_payload = json.loads(body["messages"][1]["content"])
            code = REFINED_FRAME_CODE if user_payload.get("vision_critic_defects") else SAMPLE_FRAME_CODE
            return _or_response({"code": code, "notes": "self-contained frame(t, api) module"}, req_id=rid, cost=0.015)

        if schema_name == "director_scene_refine":
            return _or_response(
                {
                    "title": "1920 Census Standoff",
                    "visual_prompt": (
                        "High-contrast dark archival engraving of ledger books, uncluttered top-right corner"
                    ),
                    "ai_badge_text": "ILLUSTRATION · AI-GENERATED",
                    "notes": "Darkened top-right for badge contrast",
                },
                req_id=rid,
                cost=0.01,
            )

        if schema_name == "director_vision_critique":
            user_blocks = body["messages"][1]["content"]
            assert isinstance(user_blocks, list)
            text_meta = json.loads(user_blocks[0]["text"])
            image_blocks = [b for b in user_blocks if b.get("type") == "image_url"]
            assert len(image_blocks) >= 1  # contact sheet + review frames sent!
            assert text_meta["has_contact_sheet"] is True
            if fail_s01_pass1 and text_meta["pass_number"] == 1 and text_meta["scene_id"] == "S01":
                return _or_response(
                    {
                        "scores": {
                            "relevance": 8.5,
                            "composition": 5.5,
                            "legibility": 5.0,
                            "consistency": 8.2,
                            "pacing": 8.0,
                            "hook_strength": 8.1,
                        },
                        "defects": ["wrapped_headlines", "clipped_labels"],
                        "passed": False,
                        "action": "re_edit",
                        "fix_notes": "Shorten headline font size and add 80px safe left/right margins.",
                    },
                    req_id=rid,
                    cost=0.015,
                )
            return _or_response(
                {
                    "scores": {
                        "relevance": 9.0,
                        "composition": 8.8,
                        "legibility": 9.1,
                        "consistency": 8.9,
                        "pacing": 8.6,
                        "hook_strength": 8.7,
                    },
                    "defects": [],
                    "passed": True,
                    "action": "keep",
                    "fix_notes": "",
                },
                req_id=rid,
                cost=0.015,
            )

        if schema_name == "director_factcheck":
            return _or_response(
                {
                    "claims": [
                        {
                            "claim_id": "C01",
                            "beat_id": "B01",
                            "claim_text": (
                                "In 1929 Congress froze the House at 435 seats, "
                                "making districts the highest in the world."
                            ),
                            "verdict": "partly",
                            "source_url": "https://openalex.org/W4351929",
                            "source_title": "Reapportionment Act of 1929 and Representation Ratios",
                            "excerpt": (
                                "The Permanent Apportionment Act of 1929 fixed the House at 435 seats; "
                                "U.S. districts are the largest among major democracies except India."
                            ),
                            "script_rewrite": (
                                "In 1929 Congress froze the House at 435 seats, "
                                "making districts the largest among major democracies except India."
                            ),
                        },
                        {
                            "claim_id": "C02",
                            "beat_id": "B02",
                            "claim_text": "After the 1920 census, lawmakers stalled for nearly a decade.",
                            "verdict": "true",
                            "source_url": "https://openalex.org/W4351929",
                            "source_title": "Reapportionment Act of 1929 and Representation Ratios",
                            "excerpt": "Following the 1920 Census, Congress failed to reapportion until 1929.",
                            "script_rewrite": None,
                        },
                    ]
                },
                req_id=rid,
                cost=0.01,
            )

        if schema_name == "director_whole_video_review":
            return _or_response(
                {
                    "scores": {
                        "relevance": 9.1,
                        "composition": 8.9,
                        "legibility": 9.2,
                        "consistency": 9.0,
                        "pacing": 8.7,
                        "hook_strength": 8.8,
                    },
                    "defects": [],
                    "passed": True,
                    "notes": "All 60 overview frames crisp and consistent.",
                },
                req_id=rid,
                cost=0.015,
            )

        return httpx.Response(404, json={"error": f"unexpected schema {schema_name}"})

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


# ---------- 1. JSON parsing & repair ----------


def test_parse_and_repair_json_handles_fences_prose_trailing_commas_and_newlines():
    assert parse_and_repair_json('{"ok": true, "n": 435}') == {"ok": True, "n": 435}
    assert parse_and_repair_json('```json\n{"a": 1, "b": [2, 3,],}\n```') == {"a": 1, "b": [2, 3]}
    assert parse_and_repair_json('Here is the JSON:\n{"title": "Line 1\nLine 2",}\nThanks!') == {
        "title": "Line 1\nLine 2"
    }
    with pytest.raises(BrainParseError):
        parse_and_repair_json("not json at all")
    with pytest.raises(BrainParseError):
        parse_and_repair_json("")


# ---------- 2. OpenRouterDirectorBrain all methods + retries + budget reservation ----------


def test_openrouter_director_brain_implements_all_methods_with_budget_ledger_and_cost_log():
    http, calls = _make_full_openrouter_mock()
    budget = CostBudget(max_usd=1.0)
    cost_log: list[Any] = []
    brain = OpenRouterDirectorBrain(
        "or-live-test-key",
        model_name="anthropic/claude-opus-5.5",
        http_client=http,
        budget=budget,
        cost_log=cost_log,
        run_id="run-123",
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=180,
        budget_usd=1.0,
    )

    tasks = brain.plan_tasks(spec)
    assert len(tasks) >= 13
    assert any(t.phase == "motion_graphics" for t in tasks)

    sf = brain.design_style_frame(spec)
    assert sf.name == "Fable Archival Navy"
    assert sf.palette["accent"] == "#F0B94A"

    title, beats = brain.write_beat_sheet(spec, sf)
    assert title == "The Number That Shrank Your Vote"
    assert len(beats) == 2

    scene_code_gfx = StoryboardScene(
        scene_id="S01",
        beat_id="B01",
        act_index=1,
        act_mood="curious",
        kind="code_graphics",
        title="435 Seats Since 1929",
        narration_text=beats[0].narration,
        target_duration_s=3.0,
        source_line=beats[0].source_line,
        data_spec=beats[0].data_spec or {},
        word_timings=[{"word": "435", "start_s": 0.4, "end_s": 0.7}],
        cue_anchors=[{"cue_word": "435", "start_s": 0.4}],
    )
    code = brain.write_motion_code(scene_code_gfx, sf)
    assert "function frame(t, api)" in code
    validate_motion_code(code, require_entry=True)
    scene_code_gfx.motion_code = code

    # Refine code_graphics -> feeds defects back to write_motion_code!
    brain.refine_scene(scene_code_gfx, ["wrapped_headlines"], "Shrink title font", style_frame=sf)
    assert scene_code_gfx.revision == 2
    assert "Refined" in (scene_code_gfx.motion_code or "")
    assert scene_code_gfx.data_spec["refined_for_defects"] == ["wrapped_headlines"]

    # Refine ai_illustration -> rewrites visual_prompt via OpenRouter!
    scene_ai = StoryboardScene(
        scene_id="S02",
        beat_id="B02",
        act_index=2,
        act_mood="tension",
        kind="ai_illustration",
        title="1920 Ledger",
        narration_text=beats[1].narration,
        target_duration_s=3.0,
        ai_generated=True,
        ai_badge_text="ILLUSTRATION · AI-GENERATED",
        visual_prompt="Bright ledger",
    )
    brain.refine_scene(scene_ai, ["unreadable_text_on_bright_art"], "Darken top right", style_frame=sf)
    assert scene_ai.revision == 2
    assert "uncluttered top-right" in (scene_ai.visual_prompt or "")

    assert len(calls) == 6
    # First 4 calls (plan, style, beat_sheet, first draft write_motion_code) stay on Opus;
    # repair/refine calls switch to the configured repair model (default anthropic/claude-sonnet-5.5).
    assert all(c["model"] == "anthropic/claude-opus-5.5" for c in calls[:4])
    assert all(c["model"] == "anthropic/claude-sonnet-5.5" for c in calls[4:])
    assert len(cost_log) == 6
    assert all(e.provider == "openrouter" and e.commercial_allowed and e.provider_request_id for e in cost_log)
    expected_spent = round(0.01 + 0.01 + 0.02 + 0.015 + 0.015 + 0.01, 6)
    assert budget.spent_usd == pytest.approx(expected_spent, abs=1e-6)


def test_openrouter_director_brain_retries_malformed_json_and_sandbox_violations():
    attempts = {"style": 0, "motion": 0}
    seen_repair_prompts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        schema_name = (body.get("response_format") or {}).get("json_schema", {}).get("name", "")
        if len(body["messages"]) > 2:
            seen_repair_prompts.append(str(body["messages"][-1]["content"]))

        if schema_name == "director_style_frame":
            attempts["style"] += 1
            if attempts["style"] == 1:
                return _or_response("sorry I broke JSON {{{", req_id="r-bad-json", cost=0.005)
            return _or_response(
                {
                    "name": "Repaired Style",
                    "palette": {
                        "bg": "#0B1120",
                        "panel": "#1E293B",
                        "accent": "#F59E0B",
                        "accent2": "#38BDF8",
                        "ink": "#F8FAFC",
                        "muted": "#94A3B8",
                    },
                    "font_display": "Georgia",
                    "font_body": "Inter",
                    "lighting": "crisp",
                    "illustration_style": "engraving",
                    "seed": 7,
                },
                req_id="r-good-json",
                cost=0.005,
            )

        if schema_name == "director_motion_code":
            attempts["motion"] += 1
            if attempts["motion"] == 1:
                # Forbidden Remotion + network fetch should be rejected and retried!
                return _or_response(
                    {"code": "import { AbsoluteFill } from 'remotion'; fetch('https://evil.test');"},
                    req_id="r-bad-code",
                    cost=0.005,
                )
            return _or_response({"code": SAMPLE_FRAME_CODE}, req_id="r-good-code", cost=0.005)

        return httpx.Response(404)

    brain = OpenRouterDirectorBrain(
        "or-live-test-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        budget=CostBudget(max_usd=1.0),
        max_retries=2,
    )
    spec = DirectorRunSpec(brief="Why the U.S. House is frozen at 435 seats")
    sf = brain.design_style_frame(spec)
    assert sf.name == "Repaired Style"
    assert attempts["style"] == 2

    scene = StoryboardScene(
        scene_id="S01",
        beat_id="B01",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title="435 Seats",
        narration_text="435 seats since 1929.",
        target_duration_s=2.0,
    )
    code = brain.write_motion_code(scene, sf)
    assert "function frame(t, api)" in code
    assert attempts["motion"] == 2
    assert any("Remotion" in p for p in seen_repair_prompts)


def test_openrouter_director_brain_enforces_budget_cap_before_http_and_releases_on_http_error():
    called = {"count": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        called["count"] += 1
        return httpx.Response(400, json={"error": "bad request"})

    tiny_budget = CostBudget(max_usd=0.02)
    brain = OpenRouterDirectorBrain(
        "or-live-test-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        budget=tiny_budget,
        estimated_usd_per_call=0.08,
    )
    spec = DirectorRunSpec(brief="Why the U.S. House is frozen at 435 seats")
    with pytest.raises(BudgetCapExceeded):
        brain.plan_tasks(spec)
    assert called["count"] == 0  # Fail-closed BEFORE HTTP call leaves process!

    # On non-retryable HTTP 400, reservation is released (0 USD charged).
    ok_budget = CostBudget(max_usd=1.0)
    brain2 = OpenRouterDirectorBrain(
        "or-live-test-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        budget=ok_budget,
        estimated_usd_per_call=0.08,
    )
    with pytest.raises(BrainError, match="HTTP 400"):
        brain2.plan_tasks(spec)
    assert called["count"] == 1
    assert ok_budget.spent_usd == 0.0


# ---------- 3. Motion sandbox & tiny runtime HTML ----------


@pytest.mark.parametrize(
    ("bad_code", "match"),
    [
        ("import { AbsoluteFill } from 'remotion';", "Remotion"),
        ("import { loadFont } from '@remotion/google-fonts/Inter';", "Remotion"),
        ("function frame(t){ useCurrentFrame(); }", "Remotion"),
        ("function frame(t){ staticFile('a.png'); }", "Remotion"),
        ("function frame(t){ fetch('x'); }", "fetch"),
        ("function frame(t){ new XMLHttpRequest(); }", "XMLHttpRequest"),
        ("function frame(t){ new WebSocket('wss://x'); }", "WebSocket"),
        ("function frame(t){ const x = 'https://cdn.example/a.js'; }", "external URL"),
        ("function frame(t){ eval('1+1'); }", "eval"),
        ("function frame(t){ new Function('return 1'); }", "Function"),
        ("function frame(t){ require('fs'); }", "fs"),
        ("function frame(t){ const s = '</script><script>alert(1)'; }", "script tag escape"),
    ],
)
def test_motion_sandbox_rejects_remotion_network_and_escapes(bad_code: str, match: str):
    with pytest.raises(MotionSandboxError, match=match):
        validate_motion_code(bad_code)


def test_motion_sandbox_require_entry_and_builds_tiny_runtime_html():
    with pytest.raises(MotionSandboxError, match="function frame"):
        validate_motion_code("const x = 42;", require_entry=True)

    html = build_sandboxed_html(
        SAMPLE_FRAME_CODE,
        params={"title": "435 Seats", "data": {"target_number": 435}},
        width=640,
        height=360,
        fps=10,
        duration_s=2.0,
        word_timings=[{"word": "435", "start_s": 0.4, "end_s": 0.7}],
        cue_anchors=[{"cue_word": "435", "start_s": 0.4}],
        source_line="U.S. Census Bureau",
        ai_badge_text="ILLUSTRATION · AI-GENERATED",
    )
    assert SANDBOX_CSP in html
    assert "window.VS = VS" in html
    assert "cueAt" in html
    assert "hemi" in html
    assert '"cue_word": "435"' in html
    assert "Source: U.S. Census Bureau" in html
    assert "ILLUSTRATION · AI-GENERATED" in html


# ---------- 4. Chromium renderer path (fake + real) and Pillow fallback ----------


def test_motion_renderer_selection_fake_chromium_and_pillow_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VS_AGENTIC_DIRECTOR_RENDERER", "pillow")
    assert resolve_motion_renderer() == "pillow"
    monkeypatch.setenv("VS_AGENTIC_DIRECTOR_RENDERER", "chromium")
    assert resolve_motion_renderer() == "chromium"
    monkeypatch.delenv("VS_AGENTIC_DIRECTOR_RENDERER", raising=False)
    assert resolve_motion_renderer(offline_fixture=True) == "pillow"

    sf = StyleFrame(
        name="Test",
        palette={
            "bg": "#0B1120",
            "panel": "#1E293B",
            "accent": "#F59E0B",
            "accent2": "#38BDF8",
            "ink": "#F8FAFC",
            "muted": "#94A3B8",
        },
        font_display="Georgia",
        font_body="Inter",
        lighting="crisp",
        illustration_style="editorial",
    )
    scene = StoryboardScene(
        scene_id="S01",
        beat_id="B01",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title="435 Seats",
        narration_text="Frozen at 435 seats since 1929.",
        target_duration_s=1.2,
        source_line="U.S. Census Bureau",
        motion_code=SAMPLE_FRAME_CODE,
        word_timings=[{"word": "435", "start_s": 0.3, "end_s": 0.6}],
        cue_anchors=[{"cue_word": "435", "start_s": 0.3}],
    )

    # Chromium path using fake capture hook
    art_chr = render_motion_scene(
        scene,
        sf,
        output_dir=tmp_path / "chromium_fake",
        width=640,
        height=360,
        fps=6,
        renderer="chromium",
        chromium_capture_fn=_fake_chromium_capture,
    )
    assert art_chr.renderer_kind == "html_canvas_chromium"
    assert art_chr.clip_path.is_file()
    assert art_chr.html_bundle_path is not None and art_chr.html_bundle_path.is_file()
    assert len(art_chr.review_frames) == 3

    # Pillow fallback path
    art_pil = render_motion_scene(
        scene,
        sf,
        output_dir=tmp_path / "pillow_fallback",
        width=640,
        height=360,
        fps=6,
        renderer="pillow",
    )
    assert art_pil.renderer_kind == "canvas_code_cpu"
    assert art_pil.clip_path.is_file()
    assert len(art_pil.review_frames) == 3


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_motion_renderer_real_headless_chromium_executes_frame_api(tmp_path: Path):
    sf = StyleFrame(
        name="Real Chromium Test",
        palette={
            "bg": "#0B1120",
            "panel": "#1E293B",
            "accent": "#F59E0B",
            "accent2": "#38BDF8",
            "ink": "#F8FAFC",
            "muted": "#94A3B8",
        },
        font_display="Georgia",
        font_body="Inter",
        lighting="crisp",
        illustration_style="editorial",
    )
    scene = StoryboardScene(
        scene_id="S01",
        beat_id="B01",
        act_index=1,
        act_mood="analytical",
        kind="code_graphics",
        title="435 Seats",
        narration_text="Frozen at 435 seats.",
        target_duration_s=1.0,
        source_line="U.S. Census Bureau",
        motion_code=SAMPLE_FRAME_CODE,
        word_timings=[{"word": "435", "start_s": 0.1, "end_s": 0.4}],
        cue_anchors=[{"cue_word": "435", "start_s": 0.1}],
    )
    art = render_motion_scene(
        scene,
        sf,
        output_dir=tmp_path / "chromium_real",
        width=640,
        height=360,
        fps=6,
        renderer="chromium",
        timeout_s=45.0,
    )
    assert art.renderer_kind == "html_canvas_chromium"
    assert art.clip_path.is_file() and art.clip_path.stat().st_size > 1000
    assert len(art.review_frames) == 3
    # Confirm actual frame-by-frame animation executed in Chromium (frame 0 != last frame pixels!)
    first_bytes = art.review_frames[0].read_bytes()
    last_bytes = art.review_frames[-1].read_bytes()
    assert first_bytes != last_bytes


# ---------- 5. Live OpenRouterVisionCritic -> refine_scene -> write_motion_code loop ----------


def test_live_critic_to_refine_loop_and_budget_aware_halt(tmp_path: Path):
    http, calls = _make_full_openrouter_mock(fail_s01_pass1=True)
    brain = OpenRouterDirectorBrain("or-live-test-key", http_client=http)
    critic = OpenRouterVisionCritic("or-live-test-key", http_client=http)
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="chromium"),
        brain=brain,
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.05),
        vision_critic=critic,
        chromium_capture_fn=_fake_chromium_capture,
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=6,
        budget_usd=5.0,
        fps=6,
        offline_fixture=False,
    )
    res = engine.run(spec, output_dir=tmp_path / "live_loop")
    assert res.status == "awaiting_approval"
    plog = res.production_log

    # Pass 1 failed S01 -> refine_scene fed defects back to write_motion_code -> Pass 2 passed all!
    assert len(plog["vision_passes"]) == 2
    assert "S01" in plog["vision_passes"][0]["scenes_reedited"]
    assert plog["vision_passes"][1]["all_passed"] is True
    assert plog["scenes"][0]["revision"] == 2
    assert "Refined" in plog["scenes"][0]["motion_code"]
    assert any("html_canvas_chromium" in note for note in plog["ops_notes"])
    # Verify OpenRouter calls were metered into cost_log alongside media provider calls
    assert any(c["provider"] == "openrouter" for c in plog["cost_log"])
    assert any(c["schema_name"] == "director_vision_critique" for c in calls)

    probe = verify_publish_master(Path(plog["publish_kit"]["master_mp4_path"]), expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080
    assert probe["pix_fmt"] == "yuv420p" and probe["color_range"] == "tv"

    # Now verify budget-aware halt during pixel review when budget runs out before pass 1 refine!
    http2, _ = _make_full_openrouter_mock(fail_s01_pass1=True)
    # 4 initial brain calls (~$0.055 settled, $0.08 reservation) + 1 media ($0.05) + 1 critique ($0.015) = ~$0.12
    # Budget of $0.16 lets plan/style/beat/motion/media/critique run, then halts on refine!
    brain2 = OpenRouterDirectorBrain("or-live-test-key", http_client=http2, estimated_usd_per_call=0.06)
    critic2 = OpenRouterVisionCritic("or-live-test-key", http_client=http2, estimated_usd_per_call=0.06)
    engine2 = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
        brain=brain2,
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.05),
        vision_critic=critic2,
    )
    spec2 = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=6,
        budget_usd=0.16,
        fps=6,
        offline_fixture=False,
    )
    res2 = engine2.run(spec2, output_dir=tmp_path / "live_budget_halt")
    assert res2.status == "awaiting_approval"
    assert res2.production_log["vision_passes"][0]["budget_halted"] is True


# ---------- 6. Standalone scripts/director_live_run.py (mock transport + fake Chromium) ----------


def _load_live_script():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "director_live_run.py"
    spec = importlib.util.spec_from_file_location("director_live_run", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_director_live_run_script_in_process_with_mock_transport_and_fake_chromium(tmp_path: Path, capsys):
    mod = _load_live_script()
    http, calls = _make_full_openrouter_mock(fail_s01_pass1=False)

    def _research_handler(req: httpx.Request) -> httpx.Response:
        if "openalex.org" in req.url.host:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W4351929",
                            "display_name": "Reapportionment Act of 1929 and Representation Ratios",
                            "publication_year": 2021,
                            "type": "article",
                            "abstract": (
                                "The Permanent Apportionment Act of 1929 fixed the House at 435 seats; "
                                "following the 1920 Census, Congress failed to reapportion until 1929, "
                                "leaving U.S. districts the largest among major democracies except India."
                            ),
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"message": {"items": []}})

    research_http = httpx.Client(transport=httpx.MockTransport(_research_handler))
    out_dir = tmp_path / "script_out"
    settings = Settings(
        _env_file=None,
        openrouter_api_key="or-live-test-key",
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
            "15",
            "--fps",
            "6",
            "--out-dir",
            str(out_dir),
            "--json",
        ],
        settings=settings,
        http_client=http,
        research_http_client=research_http,
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.05),
        chromium_capture_fn=_fake_chromium_capture,
    )
    assert rc == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["status"] == "awaiting_approval"
    assert doc["spent_usd"] > 0
    assert (out_dir / "output.mp4").is_file()
    assert (out_dir / "production_log.json").is_file()
    assert (out_dir / "budget_ledger.json").is_file()
    assert (out_dir / "run_summary.json").is_file()
    assert (out_dir / "SOURCES.md").is_file()
    assert len(calls) >= 5


def test_director_live_run_script_fails_cleanly_without_openrouter_key(tmp_path: Path, capsys, monkeypatch):
    mod = _load_live_script()
    monkeypatch.delenv("VS_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    settings = Settings(_env_file=None, openrouter_api_key="", data_dir=tmp_path)
    rc = mod.main(
        [
            "--brief",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--out-dir",
            str(tmp_path / "no_key"),
            "--json",
        ],
        settings=settings,
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)
    assert err["type"] == "BrainError"
