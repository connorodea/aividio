"""Tests for Agentic Director per-scene resilience, Chromium CDP error capture,
pre-flight validation (frame 0 and N//2), large base-image local staging, and still fallback.

All tests run completely offline (no .env, no paid API calls). Real headless Chromium tests
skip cleanly only if no Chromium/Playwright executable is installed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from video_studio.agentic_director import _chromium_capture
from video_studio.agentic_director.brain import OpenRouterDirectorBrain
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
    _STILL_SCENE_CODE,
    MotionSandboxError,
    build_sandboxed_html,
    discover_chromium_executable,
    is_chromium_available,
    render_motion_scene,
    stage_chromium_to_local_ssd,
    validate_motion_code,
)
from video_studio.agentic_director.providers import OfflineFixtureMediaProvider
from video_studio.agentic_director.publish_kit import verify_publish_master
from video_studio.agentic_director.vision_critic import DeterministicVisionCritic
from video_studio.config import Settings


def _write_fake_frames(frames_dir: Path, width: int, height: int, total_frames: int) -> int:
    frames_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(total_frames):
        img = Image.new("RGB", (width, height), "#0B1120")
        draw = ImageDraw.Draw(img)
        draw.rectangle([(60, height // 2 - 20), (160 + idx * 8, height // 2 + 20)], fill="#F59E0B")
        draw.rectangle([(60, 48), (min(width - 60, 420), 92)], fill="#F8FAFC")
        img.save(frames_dir / f"frame_{idx:06d}.png", format="PNG")
    return total_frames


def _two_scene_beats() -> list[BeatItem]:
    return [
        BeatItem(
            beat_id="B01",
            act_index=1,
            act_mood="investigative",
            title="435 Seats Since 1929",
            narration="Congress froze the House at 435 seats in 1929.",
            scene_kind="code_graphics",
            visual_intent="Animated counter to 435",
            source_line="U.S. Census Bureau Apportionment Tables",
            data_spec={"chart_type": "counter", "target_number": 435, "suffix": " SEATS"},
            reveal_cue_word="435",
        ),
        BeatItem(
            beat_id="B02",
            act_index=2,
            act_mood="resolving",
            title="Representation Ratio",
            narration="Each seat now represents more than seven hundred sixty thousand people.",
            scene_kind="code_graphics",
            visual_intent="Bar chart of district sizes",
            source_line="U.S. Census Bureau 2020",
            data_spec={
                "chart_type": "bar",
                "items": [
                    {"label": "1789", "value": 33000},
                    {"label": "2020", "value": 761000},
                ],
            },
            reveal_cue_word="seven",
        ),
    ]


class _RepairOnAttempt2Brain(FakeDirectorBrain):
    """Returns broken code for S01 on initial + repair #1, then working code on repair #2."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: dict[str, int] = {}
        self.repair_payloads: list[dict[str, Any]] = []

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        del spec, style_frame
        return "House Frozen at 435", _two_scene_beats()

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
        del style_frame
        count = self.calls.get(scene.scene_id, 0) + 1
        self.calls[scene.scene_id] = count
        if defects or fix_notes or runtime_error or console_errors:
            self.repair_payloads.append(
                {
                    "scene_id": scene.scene_id,
                    "call_num": count,
                    "defects": list(defects or []),
                    "fix_notes": fix_notes,
                    "runtime_error": runtime_error,
                    "console_errors": list(console_errors or []),
                    "previous_code": scene.motion_code,
                }
            )
        if scene.scene_id == "S01":
            if count == 1:
                return 'function frame(t, api) { console.error("v1-err"); throw new Error("runtime_boom_v1"); }'
            if count == 2:
                return 'function frame(t, api) { console.error("v2-err"); throw new Error("runtime_boom_v2"); }'
        return DEFAULT_CANVAS_MOTION_CODE


class _NeverRegistersBrain(FakeDirectorBrain):
    """Always produces broken code for S01 that never registers window.__vsRenderFrame."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: dict[str, int] = {}

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        del spec, style_frame
        return "House Frozen at 435", _two_scene_beats()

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
        self.calls[scene.scene_id] = self.calls.get(scene.scene_id, 0) + 1
        if scene.scene_id == "S01":
            return 'console.error("broken-init"); missingGlobalBootstrap(); function frame(t, api) {}'
        return DEFAULT_CANVAS_MOTION_CODE


def test_scene_runtime_exception_repaired_on_attempt_2_fake_brain(tmp_path: Path):
    brain = _RepairOnAttempt2Brain()

    def fake_capture(
        html_path: Path,
        frames_dir: Path,
        width: int,
        height: int,
        fps: int,
        total_frames: int,
        timeout_s: float,
    ) -> int:
        del fps, timeout_s
        html = html_path.read_text(encoding="utf-8")
        if "runtime_boom_v1" in html:
            raise MotionSandboxError(
                "Pre-flight JS error at frame 0: Error: runtime_boom_v1",
                console_errors=["[console.error] v1-err"],
                exceptions=["Error: runtime_boom_v1"],
                stage="preflight",
            )
        if "runtime_boom_v2" in html:
            raise MotionSandboxError(
                "Pre-flight JS error at frame 0: Error: runtime_boom_v2",
                console_errors=["[console.error] v2-err"],
                exceptions=["Error: runtime_boom_v2"],
                stage="preflight",
            )
        return _write_fake_frames(frames_dir, width, height, total_frames)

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
        target_duration_s=6,
        fps=6,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "repaired_run")
    assert res.status == "awaiting_approval"
    plog = res.production_log

    # S01 was called 3 times: initial + repair attempt 1 + repair attempt 2 (succeeded)
    assert brain.calls["S01"] == 3
    assert brain.calls["S02"] == 1
    assert len(brain.repair_payloads) == 2
    assert "runtime_boom_v1" in (brain.repair_payloads[0]["runtime_error"] or "")
    assert any("v1-err" in e for e in brain.repair_payloads[0]["console_errors"])
    assert "runtime_boom_v1" in (brain.repair_payloads[0]["previous_code"] or "")
    assert "runtime_boom_v2" in (brain.repair_payloads[1]["runtime_error"] or "")
    assert any("v2-err" in e for e in brain.repair_payloads[1]["console_errors"])
    assert "runtime_boom_v2" in (brain.repair_payloads[1]["previous_code"] or "")

    actions = [d.get("action") for d in plog["decisions"] if d.get("scene_id") == "S01"]
    assert actions.count("motion_repair_attempt") == 2
    assert "motion_repair_succeeded" in actions
    assert "motion_fallback_still_scene" not in actions
    assert not any("fell back" in item for item in plog["not_verified"])

    probe = verify_publish_master(Path(plog["publish_kit"]["master_mp4_path"]), expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080
    assert probe["pix_fmt"] == "yuv420p" and probe["color_range"] == "tv"


def test_scene_never_registers_falls_back_to_still_and_completes_valid_mp4(tmp_path: Path):
    brain = _NeverRegistersBrain()
    saw_still_fallback = {"called": False}

    def fake_capture(
        html_path: Path,
        frames_dir: Path,
        width: int,
        height: int,
        fps: int,
        total_frames: int,
        timeout_s: float,
    ) -> int:
        del fps, timeout_s
        html = html_path.read_text(encoding="utf-8")
        if "missingGlobalBootstrap" in html:
            raise MotionSandboxError(
                "Sandboxed scene HTML failed to register window.__vsRenderFrame: "
                "ReferenceError: missingGlobalBootstrap is not defined",
                console_errors=["[console.error] broken-init"],
                exceptions=["ReferenceError: missingGlobalBootstrap is not defined"],
                stage="register",
            )
        if "baseImg.style.transform" in html:
            saw_still_fallback["called"] = True
        return _write_fake_frames(frames_dir, width, height, total_frames)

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
        target_duration_s=6,
        fps=6,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "fallback_run")
    assert res.status == "awaiting_approval"
    plog = res.production_log

    # 1 initial + max 2 repair attempts = 3 calls, then deterministic _STILL_SCENE_CODE fallback
    assert brain.calls["S01"] == 3
    assert saw_still_fallback["called"] is True
    assert plog["scenes"][0]["motion_code"] == _STILL_SCENE_CODE

    # Recorded in production_log.not_verified AND vision_passes[*].critiques AND decisions
    assert any("S01" in item and "_STILL_SCENE_CODE" in item for item in plog["not_verified"])
    s01_critiques = [c for vp in plog["vision_passes"] for c in vp["critiques"] if c["scene_id"] == "S01"]
    assert s01_critiques
    assert any("motion_fallback_still_scene" in c["defects"] for c in s01_critiques)
    assert any("_STILL_SCENE_CODE" in c["fix_notes"] for c in s01_critiques)

    fb_decisions = [d for d in plog["decisions"] if d.get("action") == "motion_fallback_still_scene"]
    assert len(fb_decisions) == 1
    assert fb_decisions[0]["scene_id"] == "S01"
    assert fb_decisions[0]["repair_attempts"] == 2
    assert any("broken-init" in e for e in fb_decisions[0]["console_errors"])
    assert any("missingGlobalBootstrap" in e for e in fb_decisions[0]["exceptions"])

    probe = verify_publish_master(Path(plog["publish_kit"]["master_mp4_path"]), expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080
    assert probe["duration_s"] >= 2.0


def test_repair_loop_respects_budget_cap_and_falls_back_cleanly(tmp_path: Path):
    """When budget runs out before a repair call, repair halts cleanly and falls back to _STILL_SCENE_CODE."""
    motion_calls = {"count": 0}

    def _or(content: dict[str, Any], req_id: str, cost: float = 0.05) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": req_id,
                "choices": [{"message": {"role": "assistant", "content": json.dumps(content)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 100, "cost": cost},
            },
        )

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        schema = (body.get("response_format") or {}).get("json_schema", {}).get("name", "")
        if schema == "director_task_plan":
            return _or(
                {
                    "tasks": [
                        {"id": "T01", "phase": "topic_gate", "title": "Check topic"},
                        {"id": "T02", "phase": "research", "title": "Research"},
                        {"id": "T03", "phase": "beat_sheet", "title": "Beats"},
                        {"id": "T04", "phase": "factcheck", "title": "Factcheck"},
                        {"id": "T05", "phase": "storyboard", "title": "Storyboard"},
                    ]
                },
                "r-plan",
                cost=0.05,
            )
        if schema == "director_style_frame":
            return _or(
                {
                    "name": "Navy",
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
                    "seed": 435,
                },
                "r-sf",
                cost=0.05,
            )
        if schema == "director_beat_sheet":
            return _or(
                {
                    "title": "House 435",
                    "beats": [
                        {
                            "beat_id": "B01",
                            "act_index": 1,
                            "act_mood": "analytical",
                            "title": "435 Seats",
                            "narration": "Congress froze the House at 435 seats in 1929.",
                            "scene_kind": "code_graphics",
                            "visual_intent": "Counter to 435",
                            "source_line": "U.S. Census Bureau",
                            "data_spec": {"chart_type": "counter", "target_number": 435},
                            "depicts_real_person": False,
                            "reveal_cue_word": "435",
                        }
                    ],
                },
                "r-beats",
                cost=0.05,
            )
        if schema == "director_motion_code":
            motion_calls["count"] += 1
            return _or(
                {"code": 'function frame(t, api) { throw new Error("always_broken"); }', "notes": "broken"},
                f"r-motion-{motion_calls['count']}",
                cost=0.05,
            )
        return httpx.Response(404)

    def failing_for_broken(
        html_path: Path,
        frames_dir: Path,
        width: int,
        height: int,
        fps: int,
        total_frames: int,
        timeout_s: float,
    ) -> int:
        del fps, timeout_s
        if "always_broken" in html_path.read_text(encoding="utf-8"):
            raise MotionSandboxError(
                "Pre-flight JS error at frame 0: Error: always_broken",
                exceptions=["Error: always_broken"],
                stage="preflight",
            )
        return _write_fake_frames(frames_dir, width, height, total_frames)

    # Budget = 0.22: plan(0.05) + sf(0.05) + beats(0.05) + initial motion(0.05) = 0.20 settled.
    # Remaining = 0.02 < estimated_usd_per_call (0.05) -> repair attempt 1 halts on BudgetCapExceeded!
    brain = OpenRouterDirectorBrain(
        "or-test-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        estimated_usd_per_call=0.05,
    )
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="chromium"),
        brain=brain,
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.0),
        vision_critic=DeterministicVisionCritic(),
        chromium_capture_fn=failing_for_broken,
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=4,
        budget_usd=0.22,
        fps=6,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "budget_fallback")
    assert res.status == "awaiting_approval"
    assert motion_calls["count"] == 1  # Repair HTTP call was blocked fail-closed by CostBudget!
    actions = [d.get("action") for d in res.production_log["decisions"]]
    assert "budget_halted_motion_repair" in actions
    assert "motion_fallback_still_scene" in actions
    assert any("S01" in x and "_STILL_SCENE_CODE" in x for x in res.production_log["not_verified"])


def test_chromium_total_failure_falls_back_to_pillow_and_completes(tmp_path: Path):
    """Even if Chromium fails on _STILL_SCENE_CODE itself, Pillow fallback saves the run."""

    def always_crash(*_args: Any, **_kwargs: Any) -> int:
        raise MotionSandboxError("Chromium binary crashed", stage="capture")

    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="chromium"),
        brain=FakeDirectorBrain(),
        media_provider=OfflineFixtureMediaProvider(),
        vision_critic=DeterministicVisionCritic(),
        chromium_capture_fn=always_crash,
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=6,
        fps=6,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "pillow_rescue")
    assert res.status == "awaiting_approval"
    assert any("canvas_code_cpu" in note for note in res.production_log["ops_notes"])
    probe = verify_publish_master(Path(res.production_log["publish_kit"]["master_mp4_path"]), expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080


def test_sandbox_blocks_file_urls_in_scene_code():
    with pytest.raises(MotionSandboxError, match="file URL"):
        validate_motion_code('function frame(t, api) { const x = "file:///etc/passwd"; }')


# ---------- Real headless Chromium tests ----------


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_real_chromium_preflight_captures_console_errors_and_aborts_before_full_capture(tmp_path: Path):
    """Frame N//2 throws -> pre-flight catches it, captures console.error + exception, writes ZERO PNG frames."""
    discovered = discover_chromium_executable()
    assert discovered is not None
    exe, is_shell = discovered
    staged_exe, _ = stage_chromium_to_local_ssd(exe)

    html = build_sandboxed_html(
        (
            "function frame(t, api) { if (api.frameIdx >= 6) { "
            'console.error("mid-frame-console-err"); throw new Error("mid_frame_crash"); } }'
        ),
        params={"title": "Mid Crash"},
        width=320,
        height=180,
        fps=6,
        duration_s=2.0,
    )
    html_path = tmp_path / "mid_crash.html"
    html_path.write_text(html, encoding="utf-8")
    frames_dir = tmp_path / "frames"

    with pytest.raises(_chromium_capture._CaptureFailure) as exc_info:
        _chromium_capture.capture_frames(
            {
                "executable": str(staged_exe),
                "is_headless_shell": is_shell,
                "html_path": str(html_path),
                "frames_dir": str(frames_dir),
                "user_data_dir": str(tmp_path / "profile"),
                "width": 320,
                "height": 180,
                "fps": 6,
                "total_frames": 12,
                "timeout_s": 30.0,
            }
        )

    err = exc_info.value
    assert err.stage == "preflight"
    assert any("mid_frame_crash" in e for e in err.exceptions)
    assert any("mid-frame-console-err" in e for e in err.console_errors)
    # Pre-flight aborted BEFORE full capture: zero PNG screenshots written!
    assert list(frames_dir.glob("frame_*.png")) == []


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_real_chromium_registration_failure_captures_exception_and_console_error(tmp_path: Path):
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
        title="Unregistered Scene",
        narration_text="Throws before registration.",
        target_duration_s=1.0,
        motion_code='console.error("top-level-console-fail"); undefinedTopLevelFn(); function frame(t, api) {}',
    )
    with pytest.raises(MotionSandboxError) as exc_info:
        render_motion_scene(
            scene,
            sf,
            output_dir=tmp_path / "out_unreg",
            width=320,
            height=180,
            fps=4,
            renderer="chromium",
            timeout_s=30.0,
        )
    err = exc_info.value
    assert err.stage == "register"
    assert any("undefinedTopLevelFn" in e for e in err.exceptions)
    assert any("top-level-console-fail" in e for e in err.console_errors)


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_real_chromium_large_base_image_staged_locally_avoids_2mb_url_limit(tmp_path: Path):
    """Reproduces live run 2 S04 (>2.2 MB base PNG -> >3 MB data URI -> >4 MB data URL rejected by Chromium)."""
    # Build an incompressible >2.3 MB PNG (random RGB bytes) so base64 would exceed Chromium's 2 MiB URL limit.
    w, h = 1024, 768
    raw_rgb = os.urandom(w * h * 3)
    big_png = tmp_path / "S04_big.png"
    Image.frombytes("RGB", (w, h), raw_rgb).save(big_png, format="PNG")
    assert big_png.stat().st_size > 2_100_000

    sf = StyleFrame(
        name="Archival Navy",
        palette={
            "bg": "#0E1626",
            "panel": "#1C2638",
            "accent": "#E0A43A",
            "accent2": "#8FC9E8",
            "ink": "#F3EBDD",
            "muted": "#8E9AAE",
        },
        font_display="Georgia",
        font_body="Inter",
        lighting="crisp",
        illustration_style="engraving",
    )
    scene = StoryboardScene(
        scene_id="S04",
        beat_id="B04",
        act_index=2,
        act_mood="tension",
        kind="ai_illustration",
        title="The Freeze",
        narration_text="The Reapportionment Act of 1929 fixed the House at 435 seats.",
        target_duration_s=1.0,
        source_line="Reapportionment Act of 1929, 46 Stat. 21",
        ai_generated=True,
        ai_badge_text="ILLUSTRATION · AI-GENERATED",
        asset_path=str(big_png),
    )

    art = render_motion_scene(
        scene,
        sf,
        output_dir=tmp_path / "out_big",
        width=640,
        height=360,
        fps=4,
        renderer="chromium",
        timeout_s=45.0,
    )
    assert art.renderer_kind == "html_canvas_chromium"
    assert art.html_bundle_path is not None and art.html_bundle_path.is_file()
    # Base image is staged beside the HTML instead of inlined as a 3 MB data URI.
    assert art.html_bundle_path.stat().st_size < 30_000
    html_text = art.html_bundle_path.read_text(encoding="utf-8")
    assert "connect-src 'none'" in html_text
    assert "./S04_v1_base.png" in html_text
    assert (art.html_bundle_path.parent / "S04_v1_base.png").is_file()
    assert art.clip_path.is_file() and art.clip_path.stat().st_size > 1000
    assert len(art.review_frames) == 3


@pytest.mark.skipif(not is_chromium_available(), reason="Playwright/Chromium browser not installed")
def test_real_chromium_end_to_end_repair_and_fallback_complete_valid_mp4(tmp_path: Path):
    """Real Chromium end-to-end: S01 repairs on attempt 2, S02 never registers -> still fallback -> valid MP4."""

    class _MixedRealChromiumBrain(FakeDirectorBrain):
        def __init__(self) -> None:
            super().__init__()
            self.calls: dict[str, int] = {}
            self.seen_errors: list[str] = []

        def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
            del spec, style_frame
            return "House Frozen at 435", _two_scene_beats()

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
            del style_frame, defects, fix_notes
            c = self.calls.get(scene.scene_id, 0) + 1
            self.calls[scene.scene_id] = c
            if runtime_error:
                self.seen_errors.append(runtime_error)
            if console_errors:
                self.seen_errors.extend(console_errors)
            if scene.scene_id == "S01":
                if c == 1:
                    return 'function frame(t, api) { console.error("s01-crash-1"); throw new Error("s01_boom_1"); }'
                if c == 2:
                    return 'function frame(t, api) { console.error("s01-crash-2"); throw new Error("s01_boom_2"); }'
                return DEFAULT_CANVAS_MOTION_CODE
            # S02 always fails to register window.__vsRenderFrame
            return 'console.error("s02-unreg"); missingBootstrapS02(); function frame(t, api) {}'

    brain = _MixedRealChromiumBrain()
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="chromium"),
        brain=brain,
        media_provider=OfflineFixtureMediaProvider(),
        vision_critic=DeterministicVisionCritic(),
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=4,
        fps=4,
        offline_fixture=True,
    )
    res = engine.run(spec, output_dir=tmp_path / "real_e2e")
    assert res.status == "awaiting_approval"
    plog = res.production_log

    # S01 repaired on attempt 2; S02 exhausted 2 repairs and fell back to _STILL_SCENE_CODE
    assert brain.calls == {"S01": 3, "S02": 3}
    assert any("s01_boom_1" in e for e in brain.seen_errors)
    assert any("s01-crash-1" in e for e in brain.seen_errors)
    assert any("missingBootstrapS02" in e for e in brain.seen_errors)
    assert any("S02" in item and "_STILL_SCENE_CODE" in item for item in plog["not_verified"])
    assert not any("S01" in item and "_STILL_SCENE_CODE" in item for item in plog["not_verified"])
    s02_critiques = [c for vp in plog["vision_passes"] for c in vp["critiques"] if c["scene_id"] == "S02"]
    assert any("motion_fallback_still_scene" in c["defects"] for c in s02_critiques)

    probe = verify_publish_master(Path(plog["publish_kit"]["master_mp4_path"]), expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080
    assert probe["pix_fmt"] == "yuv420p" and probe["color_range"] == "tv"
