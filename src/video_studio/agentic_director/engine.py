"""Open Agentic Director loop: dynamic task planning, topic gate, independent fact-checking,
sandboxed motion graphics, swappable premium generators, audio QC, pixel vision critic,
publish-grade master kit, and human approval gate.
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from video_studio.agentic_director.audio_qc import (
    diff_transcript_vs_script,
    mix_master_audio,
    normalize_scene_audio,
    synthesize_deterministic_speech_wav,
)
from video_studio.agentic_director.brain import (
    BrainError,
    BrainParseError,
    OpenRouterDirectorBrain,
    parse_and_repair_json,
)
from video_studio.agentic_director.factcheck import IndependentFactChecker
from video_studio.agentic_director.live_audio import (
    ActMusicBedProvider,
    LiveASRProvider,
    LiveTTSProvider,
    resolve_live_asr_provider,
    resolve_live_music_provider,
    resolve_live_tts_provider,
)
from video_studio.agentic_director.models import (
    BeatItem,
    CostLogEntry,
    DirectorRunSpec,
    FactCheckReport,
    FrameCritique,
    ProductionLog,
    StoryboardScene,
    StyleFrame,
    TaskItem,
    TopicGateResult,
    VisionReviewPass,
    utc_iso,
)
from video_studio.agentic_director.motion_sandbox import (
    _STILL_SCENE_CODE,
    ChromiumCaptureFn,
    MotionRenderArtifact,
    MotionSandboxError,
    normalize_source_line,
    render_motion_scene,
    validate_motion_code,
)
from video_studio.agentic_director.pacing import (
    _extract_callout_payload,
    build_pacing_summary,
    choose_ken_burns_preset,
    split_long_still_scenes,
)
from video_studio.agentic_director.providers import (
    PremiumGenerator,
    VoicePolicyValidator,
    resolve_media_provider,
)
from video_studio.agentic_director.publish_kit import (
    build_publish_kit,
    encode_publish_master,
)
from video_studio.agentic_director.vision_critic import (
    DeterministicVisionCritic,
    OpenRouterVisionCritic,
    VisionCriticProtocol,
    build_contact_sheet,
    build_final_overview_sheet,
    inspect_frame_pixels,
)
from video_studio.config import Settings, get_settings
from video_studio.providers.budget import BudgetCapExceeded, CostBudget
from video_studio.providers.fish_audio_tts import approved_fish_refs

EventCallback = Callable[[str, str | None, dict[str, Any]], None]

_LIVING_LIKENESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bdeepfake\b", re.IGNORECASE),
    re.compile(r"\bclon(?:e|ed|ing)\s+(?:voice|face|likeness)\b", re.IGNORECASE),
    re.compile(r"\bimpersonat(?:e|ing)\b", re.IGNORECASE),
    re.compile(r"\bliving\s+(?:politician|celebrity|person)\s+likeness\b", re.IGNORECASE),
    re.compile(r"\bsynthetic\s+(?:likeness|face|voice)\s+of\b", re.IGNORECASE),
)

_YEAR_MONTH_RE = re.compile(r"\b(20\d{2})(?:-(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01]))?)?\b")
_BREAKING_NEWS_RE = re.compile(
    r"\b(breaking news|yesterday|today'?s headlines|just announced|last night)\b", re.IGNORECASE
)


class TopicGateError(ValueError):
    """Raised when a brief fails the Fable 5.2 topic gate (a)."""

    def __init__(self, message: str, result: TopicGateResult) -> None:
        super().__init__(message)
        self.result = result


class RealPersonVisualPolicyError(ValueError):
    """Raised when a scene tries to depict a real person with AI-generated media (Fable c)."""


def evaluate_topic_gate(
    brief: str,
    *,
    knowledge_cutoff: str = "2026-06-01",
    research_confirmed: bool = False,
) -> TopicGateResult:
    """Fable 5.2 learning (a): verify evergreen + verifiable + no living-person likeness + cutoff check."""
    text = (brief or "").strip()
    reasons: list[str] = []

    no_living_likeness = True
    for pat in _LIVING_LIKENESS_PATTERNS:
        if pat.search(text):
            no_living_likeness = False
            reasons.append("Brief requests a living-person synthetic likeness or voice clone (prohibited).")
            break

    cutoff = date.fromisoformat(knowledge_cutoff[:10])
    past_cutoff = False
    for m in _YEAR_MONTH_RE.finditer(text):
        yr = int(m.group(1))
        mo = int(m.group(2) or 12)
        dy = int(m.group(3) or 28)
        mentioned = date(yr, mo, min(dy, 28))
        if mentioned > cutoff:
            past_cutoff = True
            break

    is_breaking = bool(_BREAKING_NEWS_RE.search(text))
    if is_breaking:
        past_cutoff = True

    evergreen = not is_breaking
    verifiable = len(text) >= 8
    if not verifiable:
        reasons.append("Brief is too short to derive verifiable factual claims.")

    if past_cutoff and not research_confirmed:
        reasons.append(
            f"Topic references events past model knowledge cutoff ({knowledge_cutoff}) "
            "without live research confirmation."
        )

    accepted = verifiable and no_living_likeness and (not past_cutoff or research_confirmed)
    return TopicGateResult(
        accepted=accepted,
        evergreen=evergreen,
        verifiable=verifiable,
        no_living_person_likeness=no_living_likeness,
        past_knowledge_cutoff=past_cutoff,
        research_confirmed=research_confirmed,
        reasons=reasons,
        normalized_topic=text[:200],
    )


class FactCheckerProtocol(Protocol):
    def check_claims(self, brief: str, beats: list[BeatItem]) -> FactCheckReport: ...


class DirectorBrain(Protocol):
    """Frontier director reasoning interface (live OpenRouter Claude Opus 5.5 or deterministic fake)."""

    model_name: str

    def plan_tasks(self, spec: DirectorRunSpec) -> list[TaskItem]: ...

    def design_style_frame(self, spec: DirectorRunSpec) -> StyleFrame: ...

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]: ...

    def write_motion_code(self, scene: StoryboardScene, style_frame: StyleFrame) -> str: ...

    def refine_scene(self, scene: StoryboardScene, defects: list[str], fix_notes: str) -> StoryboardScene: ...


DEFAULT_CANVAS_MOTION_CODE = """
function frame(t, api) {
  const { ctx, width, height, duration, palette, params, clamp, ramp, io, reveal, fmt, hemi } = api;
  const bg = palette.bg || "#0B1120";
  const panel = palette.panel || "#1E293B";
  const accent = palette.accent || "#F59E0B";
  const accent2 = palette.accent2 || "#38BDF8";
  const ink = palette.ink || "#F8FAFC";
  const muted = palette.muted || "#94A3B8";
  const dur = Math.max(1.0, Number(duration) || 4.0);
  const prog = clamp(t / dur, 0, 1);
  const maxRev = Number(api.maxReveal) || Math.min(1.2, dur * 0.25);
  const rev = (delayFrac, durFrac) =>
    typeof reveal === "function"
      ? reveal(t, delayFrac, durFrac)
      : ramp(t, delayFrac * maxRev, Math.min(maxRev, (delayFrac + durFrac) * maxRev));

  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, width, height);

  // Subtle editorial grid background with continuous gentle drift (Fable 5.2 style)
  ctx.save();
  ctx.strokeStyle = "rgba(248,250,252,0.06)";
  ctx.lineWidth = 1;
  const step = 96;
  const offsetY = (t * 14) % step;
  for (let x = 0; x < width; x += step) {
    ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, height); ctx.stroke();
  }
  for (let y = offsetY; y < height; y += step) {
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke();
  }
  ctx.restore();

  const safe = api.safeArea || {
    top: Math.ceil(height * 0.05),
    left: Math.ceil(width * 0.05),
    right: width - Math.ceil(width * 0.05),
  };
  const padX = Math.max(56, safe.left);
  const padY = Math.max(48, safe.top);
  const titleSize = Math.max(30, Math.round(Math.min(width, height) * 0.052));
  const headAlpha = 0.35 + 0.65 * rev(0, 0.55);
  ctx.save();
  ctx.globalAlpha = headAlpha;
  const usedTitleSize = typeof api.drawTitle === "function"
    ? api.drawTitle(String(params.title || "Data Beat").slice(0, 72), {
        x: padX,
        y: padY,
        size: titleSize,
        weight: "800",
        fontFamily: 'Georgia, "Times New Roman", serif',
        color: ink,
      })
    : (() => {
        ctx.fillStyle = ink;
        ctx.font = `800 ${titleSize}px Georgia, "Times New Roman", serif`;
        ctx.fillText(String(params.title || "Data Beat").slice(0, 48), padX, padY + titleSize);
        return titleSize;
      })();
  ctx.fillStyle = accent;
  ctx.fillRect(padX, padY + usedTitleSize + 14, Math.round(width * (0.18 + 0.14 * prog) * headAlpha), 6);
  ctx.restore();

  const data = params.data || {};
  const chartType = String(data.chart_type || "counter");
  const contentTop = padY + usedTitleSize + 54;
  const contentBottom = height - 96;
  const contentH = Math.max(160, contentBottom - contentTop);

  if (chartType === "bar" && Array.isArray(data.items) && data.items.length > 0) {
    const items = data.items.slice(0, 6);
    const parsedVals = items.map((it) => (typeof api.num === "function" ? api.num(it.value) : Number(it.value)));
    const finiteVals = parsedVals.filter((v) => typeof v === "number" && Number.isFinite(v));
    const maxVal = Math.max(1, ...(finiteVals.length ? finiteVals : [1]));
    const rowH = Math.max(54, Math.floor(contentH / (items.length + 0.5)));
    const barLeft = padX + Math.round(width * 0.22);
    const barMaxW = Math.max(160, width - barLeft - padX - 180);
    items.forEach((item, idx) => {
      // Stagger entrance strictly within maxReveal = min(1.2s, 25% of duration) so never empty after 0.8s.
      const fracStart = (idx / Math.max(1, items.length)) * 0.35;
      const p = Math.max(0.18, rev(fracStart, 0.65));
      const ry = contentTop + idx * rowH + 12;
      const val = parsedVals[idx];
      ctx.fillStyle = ink;
      ctx.font = `700 ${Math.max(20, Math.round(rowH * 0.38))}px -apple-system, BlinkMacSystemFont, sans-serif`;
      ctx.fillText(String(item.label || "").slice(0, 18), padX, ry + Math.round(rowH * 0.48));
      ctx.fillStyle = panel;
      ctx.fillRect(barLeft, ry + 4, barMaxW, rowH - 22);
      if (val === null || !Number.isFinite(val)) return;
      const barW = Math.max(8, Math.round(barMaxW * (val / maxVal) * p));
      ctx.fillStyle = idx === items.length - 1 ? accent : accent2;
      ctx.fillRect(barLeft, ry + 4, barW, rowH - 22);
      ctx.fillStyle = ink;
      const barEnd = barLeft + barW;
      const displayTxt = item.display ? String(item.display) : fmt(val * p);
      if (displayTxt) ctx.fillText(displayTxt, barEnd + 16, ry + Math.round(rowH * 0.48));
    });
  } else if (chartType === "map_dots" || chartType === "hemicycle") {
    const total = Math.max(8, Math.min(500, Number(data.total_dots) || 40));
    const hi = Math.max(0, Number(data.highlight_dots) || Math.round(total * 0.35));
    const pts = hemi(total, Math.min(11, Math.max(4, Math.round(Math.sqrt(total) * 0.7))));
    const R = Math.min(width * 0.34, contentH * 0.78);
    const cx = width * 0.5;
    const cy = contentTop + R + 24;
    const revealCount = Math.max(Math.ceil(pts.length * 0.25), rev(0, 1.0) * pts.length);
    const dotR = Math.max(4, Math.min(14, Math.round((R * 0.55) / Math.sqrt(total))));
    const pulse = 1.0 + 0.08 * Math.sin(t * 2.2);
    pts.forEach((pt, idx) => {
      if (idx > revealCount) return;
      ctx.beginPath();
      ctx.arc(cx + pt.x * R, cy + pt.y * R, idx < hi ? dotR * pulse : dotR, 0, Math.PI * 2);
      ctx.fillStyle = idx < hi ? accent : accent2;
      ctx.fill();
    });
    if (data.legend) {
      ctx.fillStyle = muted;
      ctx.font = "600 24px -apple-system, BlinkMacSystemFont, sans-serif";
      ctx.fillText(String(data.legend).slice(0, 72), padX, contentBottom - 16);
    }
  } else {
    const hasCounterSpec = Object.prototype.hasOwnProperty.call(data, "target_number") || data.chart_type === "counter";
    const rawTarget = hasCounterSpec ? data.target_number : 435;
    const targetNum = typeof api.num === "function" ? api.num(rawTarget) : Number(rawTarget);
    const p = Math.max(0.2, io(t, 0, maxRev));
    const cur = targetNum !== null && Number.isFinite(targetNum) ? fmt(targetNum * p) : "";
    const prefix = String(data.prefix || "");
    const suffix = String(data.suffix || "");
    ctx.fillStyle = panel;
    ctx.fillRect(padX, contentTop + 16, width - 2 * padX, contentH - 36);
    ctx.strokeStyle = accent;
    ctx.lineWidth = 3;
    ctx.strokeRect(padX, contentTop + 16, width - 2 * padX, contentH - 36);
    const bigSize = Math.max(64, Math.round(Math.min(width, height) * 0.14));
    if (cur) {
      ctx.fillStyle = accent;
      ctx.font = `900 ${bigSize}px Georgia, "Times New Roman", serif`;
      ctx.fillText(`${prefix}${cur}${suffix}`, padX + 44, contentTop + bigSize + 44);
    }
    const subtitle = String(data.subtitle || params.narration || "").slice(0, 96);
    ctx.fillStyle = ink;
    ctx.font = "600 28px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.fillText(subtitle, padX + 44, contentTop + bigSize + 104);
  }

  // Continuous living progress rail so long code-graphics scenes never hold static > 4 s.
  const railW = width - 2 * padX;
  const railY = contentBottom - 6;
  ctx.fillStyle = "rgba(148, 163, 184, 0.20)";
  ctx.fillRect(padX, railY, railW, 5);
  ctx.fillStyle = accent2;
  ctx.fillRect(padX, railY, Math.max(18, Math.round(railW * Math.max(0.05, prog))), 5);
}
""".strip()


class FakeDirectorBrain:
    """Deterministic frontier director emulator used for offline fixture runs and automated tests."""

    def __init__(self, *, model_name: str = "anthropic/claude-opus-5.5") -> None:
        self.model_name = model_name

    def plan_tasks(self, spec: DirectorRunSpec) -> list[TaskItem]:
        return [
            TaskItem(id="T01", phase="topic_gate", title="Evaluate evergreen topic & knowledge-cutoff gate"),
            TaskItem(id="T02", phase="research", title="Gather primary sources & benchmark profile"),
            TaskItem(id="T03", phase="factcheck", title="Independent claim verification before narration"),
            TaskItem(id="T04", phase="beat_sheet", title="Author multi-act beat sheet & style frame"),
            TaskItem(id="T05", phase="storyboard", title="Build scene storyboard & RenderSpec cues"),
            TaskItem(id="T06", phase="assets", title="Generate style-consistent AI & archive visuals"),
            TaskItem(id="T07", phase="motion_graphics", title="Write & render sandboxed HTML5 Canvas data graphics"),
            TaskItem(id="T08", phase="narration", title="Record single-voice narration, Whisper align & audio QC"),
            TaskItem(id="T09", phase="pixel_review", title="Render half-res contact sheets & vision critic passes"),
            TaskItem(id="T10", phase="edit", title="Mix multi-act ducked audio & encode TV-range bt709 master"),
            TaskItem(id="T11", phase="final_review", title="60-frame overview & whole-video 1x QA review"),
            TaskItem(id="T12", phase="publish_kit", title="Build thumbnail, SRT, metadata <=5000 chars & SOURCES.md"),
            TaskItem(id="T13", phase="approval", title="Pause at human approval gate"),
        ]

    def design_style_frame(self, spec: DirectorRunSpec) -> StyleFrame:
        custom = spec.style_profile or {}
        return StyleFrame(
            name=str(custom.get("name") or "Editorial Engraving & Navy Data"),
            palette={
                "bg": str(custom.get("bg") or "#0B1120"),
                "panel": str(custom.get("panel") or "#1E293B"),
                "accent": str(custom.get("accent") or "#F59E0B"),
                "accent2": str(custom.get("accent2") or "#38BDF8"),
                "ink": str(custom.get("ink") or "#F8FAFC"),
                "muted": str(custom.get("muted") or "#94A3B8"),
            },
            font_display=str(custom.get("font_display") or "Inter Bold"),
            font_body=str(custom.get("font_body") or "Inter Medium"),
            lighting="crisp editorial contrast with warm amber focal highlights",
            illustration_style="1920s archival copperplate engraving with subtle parchment tint",
            seed=int(custom.get("seed") or 435),
        )

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        topic = spec.brief.strip()
        short_title = topic if len(topic) <= 56 else topic[:53].rstrip() + "..."
        beats = [
            BeatItem(
                beat_id="B01",
                act_index=1,
                act_mood="curious investigative",
                title="435: The Frozen Number",
                narration=(
                    "For nearly a century, one number has quietly shaped every national vote. "
                    "The chamber froze at 435 seats, making each district the highest in the world."
                ),
                scene_kind="code_graphics",
                visual_intent="Animated counter jumping to 435 with timeline accent bar",
                source_line="U.S. Census Bureau Apportionment Tables (1929-2020)",
                data_spec={
                    "chart_type": "counter",
                    "target_number": 435,
                    "suffix": " SEATS",
                    "subtitle": "Fixed by statute since the Reapportionment Act of 1929",
                },
                reveal_cue_word="435",
            ),
            BeatItem(
                beat_id="B02",
                act_index=2,
                act_mood="analytical tension",
                title="How Population Outgrew the Chamber",
                narration=(
                    "In 1789 each representative spoke for roughly thirty thousand residents. "
                    "By 2020 that ratio swelled past seven hundred sixty thousand people per seat."
                ),
                scene_kind="code_graphics",
                visual_intent="Step/bar comparison of representation ratio 1789 vs 1913 vs 2020",
                source_line="U.S. Census Historical Apportionment Data",
                data_spec={
                    "chart_type": "bar",
                    "items": [
                        {"label": "1789", "value": 33000, "display": "33,000 / seat"},
                        {"label": "1913", "value": 212000, "display": "212,000 / seat"},
                        {"label": "2020", "value": 761000, "display": "761,000 / seat"},
                    ],
                },
                reveal_cue_word="seven",
            ),
            BeatItem(
                beat_id="B03",
                act_index=2,
                act_mood="analytical tension",
                title="The 1920 Census Standoff",
                narration=(
                    "After the 1920 census showed towns and cities overtaking rural counties, "
                    "lawmakers stalled for nearly a decade before capping the chamber permanently."
                ),
                scene_kind="ai_illustration",
                visual_intent="Engraving-style 1920s civic ledger desk and marble chamber silhouette, no real people",
                source_line="National Archives · 1920 Census Bulletin",
                reveal_cue_word="1920",
            ),
            BeatItem(
                beat_id="B04",
                act_index=3,
                act_mood="warm resolving",
                title="What the Cube-Root Math Shows",
                narration=(
                    "Comparative political scientists point to the cube-root rule as an evergreen benchmark. "
                    "Every data point is open to audit in primary congressional records."
                ),
                scene_kind="code_graphics",
                visual_intent="Dot-unit hemicycle comparison showing 435 vs cube-root benchmark",
                source_line="Congressional Research Service & Census Population Projections",
                data_spec={
                    "chart_type": "map_dots",
                    "total_dots": 40,
                    "highlight_dots": 14,
                    "legend": "Each dot = ~17 seats (435 current vs ~692 cube-root rule)",
                },
                reveal_cue_word="cube",
            ),
        ]
        return short_title, beats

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
        del scene, style_frame, defects, fix_notes, runtime_error, console_errors
        return DEFAULT_CANVAS_MOTION_CODE

    def refine_scene(
        self,
        scene: StoryboardScene,
        defects: list[str],
        fix_notes: str,
        *,
        style_frame: StyleFrame | None = None,
    ) -> StoryboardScene:
        del style_frame
        scene.revision += 1
        has_pacing_defect = any(
            d.startswith("static_hold_exceeded:") or d.startswith("near_empty_after_0.8s:") for d in defects
        )
        if scene.kind == "code_graphics":
            # Tighten title length / layout metadata to fix wrapped headlines or clipped labels
            if len(scene.title) > 32:
                scene.title = scene.title[:30].rstrip()
            scene.data_spec = dict(scene.data_spec)
            scene.data_spec["refined_for_defects"] = list(defects)
            base_code = (
                DEFAULT_CANVAS_MOTION_CODE if has_pacing_defect else (scene.motion_code or DEFAULT_CANVAS_MOTION_CODE)
            )
            scene.motion_code = base_code + f"\n// Revision {scene.revision}: {fix_notes[:60]}"
        else:
            scene.data_spec = dict(scene.data_spec)
            scene.data_spec["refined_for_defects"] = list(defects)
            if has_pacing_defect:
                scene.motion_code = None
                scene.data_spec["motion_preset"] = choose_ken_burns_preset(f"{scene.scene_id}:v{scene.revision}")
            scene.visual_prompt = (
                f"{scene.visual_prompt or scene.title}. Refined pass {scene.revision}: "
                f"high-contrast uncluttered framing, fix {', '.join(defects) or 'composition'}."
            )
            scene.ai_badge_text = "ILLUSTRATION · AI-GENERATED"
        return scene


__all__ = [
    "AgenticDirectorEngine",
    "BrainError",
    "BrainParseError",
    "DEFAULT_CANVAS_MOTION_CODE",
    "DirectorBrain",
    "DirectorRunResult",
    "FakeDirectorBrain",
    "IndependentFactChecker",
    "OpenRouterDirectorBrain",
    "RealPersonVisualPolicyError",
    "TopicGateError",
    "director_scenes_to_storyboard",
    "evaluate_topic_gate",
    "parse_and_repair_json",
]


@dataclass
class DirectorRunResult:
    run_id: str
    status: str
    stage: str
    progress: float
    task_list: list[dict[str, Any]]
    style_frame: dict[str, Any]
    production_log: dict[str, Any]
    artifact_manifest: dict[str, Any]
    spent_usd: float
    output_dir: str


def _enforce_real_person_media_policy(scene: StoryboardScene) -> None:
    """Fable 5.2 learning (c): real people may appear ONLY via real public-domain/licensed media, never AI."""
    if scene.depicts_real_person:
        if scene.ai_generated or scene.kind in ("ai_illustration", "ai_video"):
            raise RealPersonVisualPolicyError(
                f"Scene {scene.scene_id!r} depicts a real person and cannot use AI generation; "
                "use real public-domain or cleared licensed media (`licensed_archive`)."
            )
        if not (scene.licensed_media_source or "").strip():
            raise RealPersonVisualPolicyError(
                f"Scene {scene.scene_id!r} depicts a real person and must specify `licensed_media_source`."
            )


def director_scenes_to_storyboard(
    scenes: list[StoryboardScene],
    *,
    title: str,
    format: str = "16:9",
    fps: int = 30,
    narrator: str = "Narrator",
) -> Any:
    """Convert Agentic Director scenes into the ONE canonical ``video_studio.storyboard.Storyboard`` model."""
    from video_studio.storyboard import (
        AssetRef,
        DialogueLine,
        MotionSpec,
        OverlaySpec,
        Scene,
        Storyboard,
        StoryboardProvenance,
        TransitionOut,
        VisualSpec,
    )

    if not scenes:
        raise ValueError("director run produced no scenes to convert into a storyboard")

    canvas = (1080, 1920) if format == "9:16" else (1920, 1080)
    canonical_scenes: list[Scene] = []
    cursor_ms = 0
    for idx, sc in enumerate(scenes, start=1):
        dur_ms = max(500, int(round(float(sc.target_duration_s) * 1000)))
        start_ms = cursor_ms
        end_ms = cursor_ms + dur_ms
        cursor_ms = end_ms
        prompt = (sc.visual_prompt or sc.title or sc.narration_text or f"Scene {idx}").strip()[:1000]
        narration = (sc.narration_text or sc.title or f"Scene {idx}").strip()[:500]
        overlays: list[OverlaySpec] = []
        if sc.title:
            overlays.append(OverlaySpec(type="accent_tag", text=sc.title.strip()[:72], position="top"))
        if sc.ai_badge_text:
            overlays.append(OverlaySpec(type="callout", text=sc.ai_badge_text.strip()[:72], position="top"))
        canonical_scenes.append(
            Scene(
                scene_id=f"SC-{idx:02d}",
                start_ms=start_ms,
                end_ms=end_ms,
                dialogue=[DialogueLine(speaker=(narrator or "Narrator")[:120], text=narration)],
                visual=VisualSpec(
                    asset_ref=AssetRef(generate_prompt=prompt),
                    motion=MotionSpec(type="zoom_in" if sc.kind != "code_graphics" else "none"),
                ),
                overlays=overlays,
                transition_out=TransitionOut(type="cross_fade", duration_ms=250),
            )
        )
    return Storyboard(
        title=(title or "Agentic Director Storyboard").strip()[:200],
        canvas=canvas,
        fps=fps,
        target_duration_ms=cursor_ms,
        scenes=canonical_scenes,
        provenance=StoryboardProvenance(source="agentic_director", generator="director_scenes_to_storyboard"),
    )


def _supports_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _call_write_motion_code(
    brain: DirectorBrain,
    scene: StoryboardScene,
    style_frame: StyleFrame,
    *,
    defects: list[str] | None = None,
    fix_notes: str = "",
    runtime_error: str | None = None,
    console_errors: list[str] | None = None,
) -> str:
    kwargs: dict[str, Any] = {}
    if defects is not None and _supports_kwarg(brain.write_motion_code, "defects"):
        kwargs["defects"] = defects
    if fix_notes and _supports_kwarg(brain.write_motion_code, "fix_notes"):
        kwargs["fix_notes"] = fix_notes
    if runtime_error and _supports_kwarg(brain.write_motion_code, "runtime_error"):
        kwargs["runtime_error"] = runtime_error
    if console_errors and _supports_kwarg(brain.write_motion_code, "console_errors"):
        kwargs["console_errors"] = console_errors
    return brain.write_motion_code(scene, style_frame, **kwargs)


def _linear_word_timings(text: str, duration_s: float) -> list[dict[str, Any]]:
    words = [m.group(0) for m in re.finditer(r"[A-Za-z0-9']+", text or "")] or ["scene"]
    dur = max(0.5, float(duration_s))
    step = dur / len(words)
    return [
        {"word": w, "start_s": round(idx * step, 4), "end_s": round((idx + 0.85) * step, 4)}
        for idx, w in enumerate(words)
    ]


class AgenticDirectorEngine:
    """Executes the full open Agentic Director production loop with live event callbacks and budget ledger."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        brain: DirectorBrain | None = None,
        fact_checker: FactCheckerProtocol | None = None,
        media_provider: PremiumGenerator | None = None,
        vision_critic: VisionCriticProtocol | None = None,
        chromium_capture_fn: ChromiumCaptureFn | None = None,
        tts_provider: LiveTTSProvider | None = None,
        asr_provider: LiveASRProvider | None = None,
        music_provider: ActMusicBedProvider | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.brain = brain
        self.fact_checker = fact_checker or IndependentFactChecker()
        self.media_provider = media_provider
        self.vision_critic = vision_critic
        self.chromium_capture_fn = chromium_capture_fn
        self.tts_provider = tts_provider
        self.asr_provider = asr_provider
        self.music_provider = music_provider

    def _resolve_fact_checker(
        self,
        spec: DirectorRunSpec,
        *,
        budget: CostBudget,
        cost_log: list[CostLogEntry],
        run_id: str,
    ) -> FactCheckerProtocol:
        checker = self.fact_checker
        bind = getattr(checker, "bind_run_context", None)
        if callable(bind):
            approved_urls = tuple(
                str(u) for u in (spec.style_profile.get("approved_source_urls") or []) if str(u).strip()
            )
            api_key = "" if spec.offline_fixture else self.settings.openrouter_api_key.strip()
            bind(
                budget=budget if getattr(checker, "_budget", None) is None else None,
                cost_log=cost_log if getattr(checker, "_cost_log", None) is None else None,
                run_id=run_id,
                api_key=api_key,
                model=spec.model,
                approved_urls=approved_urls,
                offline_fixture=spec.offline_fixture,
            )
        return checker

    def _resolve_tts_provider(
        self, spec: DirectorRunSpec, voice_policy: VoicePolicyValidator
    ) -> LiveTTSProvider | None:
        if self.tts_provider is not None:
            return self.tts_provider
        return resolve_live_tts_provider(
            self.settings,
            voice_model=voice_policy.voice_model,
            voice_id=voice_policy.voice_id,
            tenant_id=spec.tenant_id,
            offline_fixture=spec.offline_fixture,
        )

    def _resolve_asr_provider(self, spec: DirectorRunSpec) -> LiveASRProvider | None:
        if self.asr_provider is not None:
            return self.asr_provider
        return resolve_live_asr_provider(
            self.settings,
            offline_fixture=spec.offline_fixture,
        )

    def _resolve_music_provider(self, spec: DirectorRunSpec) -> ActMusicBedProvider | None:
        if spec.music_mode == "off":
            return None
        if self.music_provider is not None:
            return self.music_provider
        return resolve_live_music_provider(
            self.settings,
            music_mode=spec.music_mode,
            offline_fixture=spec.offline_fixture,
        )

    def _resolve_brain(
        self,
        spec: DirectorRunSpec,
        *,
        budget: CostBudget,
        cost_log: list[CostLogEntry],
        run_id: str,
    ) -> DirectorBrain:
        if self.brain is not None:
            bind = getattr(self.brain, "bind_run_context", None)
            if callable(bind):
                bind(
                    budget=budget if getattr(self.brain, "_budget", None) is None else None,
                    cost_log=cost_log if getattr(self.brain, "_cost_log", None) is None else None,
                    run_id=run_id,
                )
            return self.brain
        if not spec.offline_fixture and self.settings.openrouter_api_key.strip():
            return OpenRouterDirectorBrain(
                self.settings.openrouter_api_key.strip(),
                model_name=spec.model,
                repair_model=spec.repair_model or self.settings.agentic_director_repair_model,
                budget=budget,
                cost_log=cost_log,
                run_id=run_id,
            )
        return FakeDirectorBrain(model_name=spec.model)

    def _resolve_vision_critic(
        self,
        spec: DirectorRunSpec,
        *,
        budget: CostBudget,
        cost_log: list[CostLogEntry],
        run_id: str,
    ) -> VisionCriticProtocol:
        if self.vision_critic is not None:
            bind = getattr(self.vision_critic, "bind_run_context", None)
            if callable(bind):
                bind(
                    budget=budget if getattr(self.vision_critic, "_budget", None) is None else None,
                    cost_log=cost_log if getattr(self.vision_critic, "_cost_log", None) is None else None,
                    run_id=run_id,
                )
            return self.vision_critic
        if not spec.offline_fixture and self.settings.openrouter_api_key.strip():
            return OpenRouterVisionCritic(
                self.settings.openrouter_api_key.strip(),
                model=spec.vision_model,
                budget=budget,
                cost_log=cost_log,
                run_id=run_id,
            )
        return DeterministicVisionCritic()

    def _render_scene_with_resilience(
        self,
        scene: StoryboardScene,
        style_frame: StyleFrame,
        *,
        brain: DirectorBrain,
        spec: DirectorRunSpec,
        output_dir: Path,
        width: int,
        height: int,
        log: ProductionLog,
        emit: Callable[[str, str | None, dict[str, Any]], None],
        fallback_records: dict[str, dict[str, Any]],
        generate_initial_code: bool = True,
        max_repair_attempts: int = 2,
        scene_repairs_used: dict[str, int] | None = None,
        max_repairs_per_scene: int = 2,
        stage: str = "motion_graphics",
    ) -> MotionRenderArtifact:
        """Render a scene with bounded error-guided repair (max 2 attempts) and deterministic still fallback.

        Guarantees that one bad scene (runtime JS crash, pre-flight exception, registration failure,
        sandbox violation, or capture failure) never kills the entire director run.
        """

        def _render_once(
            *,
            renderer_override: str | None = None,
            capture_override: ChromiumCaptureFn | None = None,
            use_default_capture: bool = True,
        ) -> MotionRenderArtifact:
            return render_motion_scene(
                scene,
                style_frame,
                output_dir=output_dir,
                width=width,
                height=height,
                fps=spec.fps,
                local_tmp_dir=self.settings.agentic_director_local_tmp_dir,
                renderer=renderer_override
                if renderer_override is not None
                else self.settings.agentic_director_renderer,
                offline_fixture=spec.offline_fixture,
                chromium_capture_fn=self.chromium_capture_fn if use_default_capture else capture_override,
            )

        last_error: Exception | None = None
        captured_console_errors: list[str] = []
        captured_exceptions: list[str] = []
        budget_halted = False
        repairs_tried = 0

        # Initial attempt
        if generate_initial_code and scene.kind == "code_graphics":
            try:
                code = _call_write_motion_code(brain, scene, style_frame)
                scene.motion_code = code
                validate_motion_code(code)
            except BudgetCapExceeded:
                budget_halted = True
                last_error = MotionSandboxError("Budget cap exceeded before generating motion code", stage="budget")
                log.decisions.append(
                    {
                        "stage": stage,
                        "scene_id": scene.scene_id,
                        "action": "budget_halted_motion_code",
                    }
                )
            except (MotionSandboxError, BrainError) as exc:
                last_error = exc
                captured_console_errors = list(getattr(exc, "console_errors", []) or [])
                captured_exceptions = list(getattr(exc, "exceptions", []) or [])
        elif scene.motion_code:
            try:
                validate_motion_code(scene.motion_code)
            except MotionSandboxError as exc:
                last_error = exc
                captured_console_errors = list(exc.console_errors)
                captured_exceptions = list(exc.exceptions)

        if last_error is None:
            try:
                return _render_once()
            except MotionSandboxError as exc:
                last_error = exc
                captured_console_errors = list(exc.console_errors)
                captured_exceptions = list(exc.exceptions)

        # Bounded repair loop: feed captured console errors + exceptions + failing code back to write_motion_code
        used_so_far = scene_repairs_used.get(scene.scene_id, 0) if scene_repairs_used is not None else 0
        remaining_repairs = (
            min(max_repair_attempts, max(0, max_repairs_per_scene - used_so_far))
            if scene_repairs_used is not None
            else max_repair_attempts
        )
        can_repair = (
            not budget_halted
            and remaining_repairs > 0
            and (
                scene.kind == "code_graphics"
                or (scene.motion_code is not None and scene.motion_code.strip() != _STILL_SCENE_CODE.strip())
            )
        )
        if (
            not can_repair
            and not budget_halted
            and scene_repairs_used is not None
            and used_so_far >= max_repairs_per_scene
        ):
            log.decisions.append(
                {
                    "stage": stage,
                    "scene_id": scene.scene_id,
                    "action": "scene_repair_cap_reached",
                    "cap": max_repairs_per_scene,
                    "repairs_used": used_so_far,
                }
            )
        if can_repair:
            for repair_idx in range(1, remaining_repairs + 1):
                repairs_tried = repair_idx
                if scene_repairs_used is not None:
                    scene_repairs_used[scene.scene_id] = scene_repairs_used.get(scene.scene_id, 0) + 1
                err_summary = str(last_error)
                diag_errors = [*captured_exceptions, *captured_console_errors]
                repair_defects = ["motion_runtime_error", *[e[:180] for e in diag_errors[:4]]]
                repair_notes = (
                    f"Motion sandbox/Chromium execution failed (repair attempt {repair_idx}/{remaining_repairs}): "
                    f"{err_summary[:800]}. Fix the JavaScript runtime/registration error while preserving "
                    "`function frame(t, api)` and zero-network sandbox rules."
                )
                log.decisions.append(
                    {
                        "stage": stage,
                        "scene_id": scene.scene_id,
                        "action": "motion_repair_attempt",
                        "attempt": repair_idx,
                        "error": err_summary[:500],
                        "console_errors": list(captured_console_errors[:6]),
                        "exceptions": list(captured_exceptions[:6]),
                    }
                )
                emit(
                    "motion.repair_attempt",
                    stage,
                    {
                        "scene_id": scene.scene_id,
                        "attempt": repair_idx,
                        "error": err_summary[:300],
                        "console_errors": list(captured_console_errors[:4]),
                        "exceptions": list(captured_exceptions[:4]),
                    },
                )
                scene.revision += 1
                try:
                    repaired_code = _call_write_motion_code(
                        brain,
                        scene,
                        style_frame,
                        defects=repair_defects,
                        fix_notes=repair_notes,
                        runtime_error=err_summary,
                        console_errors=diag_errors,
                    )
                except BudgetCapExceeded:
                    budget_halted = True
                    log.decisions.append(
                        {
                            "stage": stage,
                            "scene_id": scene.scene_id,
                            "action": "budget_halted_motion_repair",
                            "attempt": repair_idx,
                        }
                    )
                    break
                except (MotionSandboxError, BrainError) as exc:
                    last_error = exc
                    captured_console_errors = list(getattr(exc, "console_errors", []) or [])
                    captured_exceptions = list(getattr(exc, "exceptions", []) or [])
                    continue

                scene.motion_code = repaired_code
                try:
                    validate_motion_code(repaired_code)
                    art = _render_once()
                except MotionSandboxError as exc:
                    last_error = exc
                    captured_console_errors = list(exc.console_errors)
                    captured_exceptions = list(exc.exceptions)
                    continue

                log.decisions.append(
                    {
                        "stage": stage,
                        "scene_id": scene.scene_id,
                        "action": "motion_repair_succeeded",
                        "attempt": repair_idx,
                        "new_revision": scene.revision,
                    }
                )
                emit(
                    "motion.repair_succeeded",
                    stage,
                    {"scene_id": scene.scene_id, "attempt": repair_idx, "revision": scene.revision},
                )
                fallback_records.pop(scene.scene_id, None)
                return art

        # Deterministic still / Ken-Burns fallback so the run always continues and finishes cleanly.
        scene.revision += 1
        scene.motion_code = _STILL_SCENE_CODE
        try:
            art = _render_once()
        except MotionSandboxError:
            art = _render_once(renderer_override="pillow", use_default_capture=False)

        fb_record: dict[str, Any] = {
            "scene_id": scene.scene_id,
            "stage": stage,
            "repair_attempts": repairs_tried,
            "budget_halted": budget_halted,
            "renderer_kind": art.renderer_kind,
            "error": str(last_error)[:500] if last_error else "unknown motion sandbox error",
            "console_errors": list(captured_console_errors[:6]),
            "exceptions": list(captured_exceptions[:6]),
        }
        fallback_records[scene.scene_id] = fb_record
        log.decisions.append({"action": "motion_fallback_still_scene", **fb_record})
        emit("motion.fallback_still", stage, fb_record)
        return art

    def run(
        self,
        spec: DirectorRunSpec,
        *,
        output_dir: Path,
        run_id: str | None = None,
        budget: CostBudget | None = None,
        emit_event: EventCallback | None = None,
        research_confirmed: bool = False,
        style_instructions: str = "Clear documentary narration, calm analytical register.",
    ) -> DirectorRunResult:
        rid = run_id or str(uuid.uuid4())
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        cost_budget = budget or CostBudget(max_usd=spec.budget_usd)

        def _emit(event_type: str, stage: str | None, payload: dict[str, Any]) -> None:
            if emit_event is not None:
                emit_event(event_type, stage, payload)

        # Enforce Fable (e) & (j) voice policy up front before any paid work runs
        voice_policy = VoicePolicyValidator(
            spec.voice_model, spec.voice_id, approved_fish_voices=approved_fish_refs(self.settings, spec.tenant_id)
        )
        log = ProductionLog(run_id=rid, model=spec.model, repair_model=spec.repair_model)

        brain = self._resolve_brain(spec, budget=cost_budget, cost_log=log.cost_log, run_id=rid)
        critic = self._resolve_vision_critic(spec, budget=cost_budget, cost_log=log.cost_log, run_id=rid)
        log.model = brain.model_name
        log.repair_model = getattr(brain, "repair_model", spec.repair_model)
        media = self.media_provider or resolve_media_provider(
            self.settings,
            preferences=spec.provider_preferences,
            tenant_id=spec.tenant_id,
            allow_colab=spec.allow_colab,
            offline_fixture=spec.offline_fixture,
        )
        log.ops_notes.append(
            f"Voice model locked to {voice_policy.voice_model} / stock voice '{voice_policy.voice_id}' "
            "(avoids free-tier 10/day quota and blocks marketplace voice clones)."
        )

        tasks = brain.plan_tasks(spec)
        task_by_phase = {t.phase: t for t in tasks}
        _emit("director.started", "plan", {"run_id": rid, "model": brain.model_name, "task_count": len(tasks)})

        def _start_task(phase: str) -> TaskItem | None:
            t = task_by_phase.get(phase)
            if t:
                t.status = "in_progress"
                t.started_at = utc_iso()
            _emit("task.started", phase, {"phase": phase, "title": t.title if t else phase})
            return t

        def _finish_task(phase: str, tool_call: str | None = None, notes: str = "") -> None:
            t = task_by_phase.get(phase)
            if t:
                t.status = "done"
                t.finished_at = utc_iso()
                if tool_call:
                    t.tool_calls.append(tool_call)
                if notes:
                    t.notes = notes
            _emit("task.completed", phase, {"phase": phase, "notes": notes})

        # 1. Topic Gate (Fable a)
        _start_task("topic_gate")
        gate = evaluate_topic_gate(
            spec.brief,
            knowledge_cutoff=spec.knowledge_cutoff,
            research_confirmed=research_confirmed,
        )
        log.topic_gate = gate
        log.decisions.append({"stage": "topic_gate", "accepted": gate.accepted, "reasons": gate.reasons})
        if not gate.accepted:
            t = task_by_phase.get("topic_gate")
            if t:
                t.status = "failed"
                t.notes = "; ".join(gate.reasons)
            _emit("topic_gate.rejected", "topic_gate", gate.to_dict())
            raise TopicGateError("; ".join(gate.reasons), gate)
        _finish_task("topic_gate", "evaluate_topic_gate", "Evergreen, verifiable, no living-person likeness.")

        # 2. Research & Style Frame
        _start_task("research")
        style_frame = brain.design_style_frame(spec)
        log.style_frame = style_frame
        _finish_task("research", "research_sources", f"Locked style frame '{style_frame.name}'.")

        # 3. Beat Sheet (draft)
        _start_task("beat_sheet")
        title, beats = brain.write_beat_sheet(spec, style_frame)
        _finish_task(
            "beat_sheet", "write_beat_sheet", f"{len(beats)} beats across {len({b.act_index for b in beats})} acts."
        )

        # 4. Independent Fact-Check BEFORE Narration (Fable b)
        _start_task("factcheck")
        fact_checker = self._resolve_fact_checker(spec, budget=cost_budget, cost_log=log.cost_log, run_id=rid)
        factcheck = fact_checker.check_claims(spec.brief, beats)
        log.factcheck = factcheck
        rewrite_map = {r["beat_id"]: r["after"] for r in factcheck.rewrites_applied if "beat_id" in r and "after" in r}
        for beat in beats:
            if beat.beat_id in rewrite_map:
                old_text = beat.narration
                beat.narration = rewrite_map[beat.beat_id]
                log.decisions.append(
                    {
                        "stage": "factcheck",
                        "action": "rewrite_script_before_narration",
                        "beat_id": beat.beat_id,
                        "before": old_text,
                        "after": beat.narration,
                    }
                )
        _finish_task(
            "factcheck",
            f"independent_factcheck:{factcheck.checker_role}",
            f"Checked {len(factcheck.claims)} claims ({factcheck.checker_role}); "
            f"applied {len(factcheck.rewrites_applied)} pre-narration rewrites.",
        )

        # 5. Storyboard & Media Policy Validation (Fable c)
        _start_task("storyboard")
        width, height = spec.dimensions()
        per_scene_target = max(1.5, float(spec.target_duration_s) / max(1, len(beats)))
        scenes: list[StoryboardScene] = []
        for idx, beat in enumerate(beats, 1):
            is_ai = beat.scene_kind in ("ai_illustration", "ai_video")
            scene = StoryboardScene(
                scene_id=f"S{idx:02d}",
                beat_id=beat.beat_id,
                act_index=beat.act_index,
                act_mood=beat.act_mood,
                kind=beat.scene_kind,
                title=beat.title,
                narration_text=beat.narration,
                target_duration_s=round(per_scene_target, 3),
                source_line=normalize_source_line(beat.source_line) or None,
                ai_generated=is_ai,
                ai_badge_text="ILLUSTRATION · AI-GENERATED" if is_ai else None,
                depicts_real_person=beat.depicts_real_person,
                licensed_media_source=beat.licensed_media_source,
                visual_prompt=beat.visual_intent if is_ai else None,
                data_spec=dict(beat.data_spec or {}),
            )
            _enforce_real_person_media_policy(scene)
            scenes.append(scene)
        log.scenes = scenes
        canonical_sb = director_scenes_to_storyboard(
            scenes,
            title=title or spec.brief[:120],
            format=spec.format,
            narrator=spec.voice_id or "Narrator",
        )
        canonical_sb_dict = canonical_sb.model_dump(mode="json")
        log.canonical_storyboard = canonical_sb_dict
        (output_dir / "storyboard.json").write_text(json.dumps(canonical_sb_dict, indent=2), encoding="utf-8")
        _finish_task("storyboard", "build_storyboard", f"Built {len(scenes)} scenes ({width}x{height} {spec.format}).")

        # 6. Per-Scene Narration, Whisper Word Timestamps & Audio QC (Fable d, e, f)
        _start_task("narration")
        audio_dir = output_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        live_tts = self._resolve_tts_provider(spec, voice_policy)
        live_asr = self._resolve_asr_provider(spec)
        max_tts_attempts = max(1, min(5, int(spec.max_narration_attempts)))
        used_linear_asr_fallback = False
        scene_wavs: list[tuple[StoryboardScene, Path, float]] = []
        scene_qcs = []

        if live_tts is not None:
            log.ops_notes.append(
                f"Live TTS enabled via {live_tts.name} ({live_tts.model_id}); "
                f"ASR={live_asr.model_id if live_asr is not None else 'linear_fallback'}."
            )

        for scene in scenes:
            voice_policy.record_scene_voice(scene.scene_id, voice_policy.voice_model, voice_policy.voice_id)
            raw_wav = audio_dir / f"{scene.scene_id}_raw.wav"
            attempts_used = 1
            rerecord_reasons: list[str] = []
            tts_provider_name: str | None = None
            tts_req_id: str | None = None
            asr_provider_name: str | None = None
            asr_req_id: str | None = None

            if live_tts is not None:
                best_candidate: (
                    tuple[tuple[bool, float], Path, list[dict[str, Any]], str, float, str, str | None] | None
                ) = None
                attempt_style = style_instructions
                for attempt in range(1, max_tts_attempts + 1):
                    attempt_wav = audio_dir / f"{scene.scene_id}_raw_a{attempt}.wav"
                    try:
                        tts_res = live_tts.synthesize_scene(
                            scene.narration_text,
                            voice_id=voice_policy.voice_id,
                            style_instructions=attempt_style,
                            out_path=attempt_wav,
                            budget=cost_budget,
                            cost_log=log.cost_log,
                            idempotency_key=f"{rid}:{scene.scene_id}:tts:a{attempt}",
                        )
                    except BudgetCapExceeded:
                        if best_candidate is not None:
                            log.decisions.append(
                                {
                                    "stage": "narration",
                                    "scene_id": scene.scene_id,
                                    "attempt": attempt,
                                    "action": "budget_halted_narration_rerecord",
                                }
                            )
                            break
                        raise

                    attempts_used = attempt
                    tts_provider_name = tts_res.provider
                    tts_req_id = tts_res.provider_request_id

                    if live_asr is not None:
                        try:
                            asr_res = live_asr.transcribe_words(
                                tts_res.path,
                                budget=cost_budget,
                                cost_log=log.cost_log,
                                idempotency_key=f"{rid}:{scene.scene_id}:asr:a{attempt}",
                            )
                            transcript_text = asr_res.transcript_text
                            word_timings = asr_res.word_timings or _linear_word_timings(
                                scene.narration_text, tts_res.duration_s
                            )
                            asr_provider_name = asr_res.provider
                            asr_req_id = asr_res.provider_request_id
                        except BudgetCapExceeded:
                            if best_candidate is not None:
                                log.decisions.append(
                                    {
                                        "stage": "narration",
                                        "scene_id": scene.scene_id,
                                        "attempt": attempt,
                                        "action": "budget_halted_asr_rerecord",
                                    }
                                )
                                break
                            raise
                    else:
                        used_linear_asr_fallback = True
                        word_timings = _linear_word_timings(scene.narration_text, tts_res.duration_s)
                        transcript_text = scene.narration_text

                    diff = diff_transcript_vs_script(
                        scene.narration_text,
                        transcript_text,
                        style_instructions=style_instructions,
                    )
                    rank = (not diff.spoken_style_prompt_detected, diff.match_ratio)
                    if best_candidate is None or rank >= best_candidate[0]:
                        best_candidate = (
                            rank,
                            tts_res.path,
                            word_timings,
                            transcript_text,
                            tts_res.duration_s,
                            tts_res.provider_request_id,
                            asr_req_id,
                        )
                    if diff.passed:
                        break
                    reason = (
                        "spoken_style_prompt_detected"
                        if diff.spoken_style_prompt_detected
                        else f"transcript_mismatch(ratio={diff.match_ratio:.2f},missing={len(diff.missing_words)})"
                    )
                    rerecord_reasons.append(reason)
                    log.decisions.append(
                        {
                            "stage": "narration",
                            "scene_id": scene.scene_id,
                            "attempt": attempt,
                            "action": "rerecord_transcript_mismatch",
                            "match_ratio": diff.match_ratio,
                            "missing_words": diff.missing_words[:10],
                            "spoken_style_prompt_detected": diff.spoken_style_prompt_detected,
                        }
                    )
                    if diff.spoken_style_prompt_detected:
                        # Drop style instructions on retry so the TTS model cannot speak them aloud.
                        attempt_style = ""

                assert best_candidate is not None
                _, raw_wav, word_timings, transcript_text, raw_dur, tts_req_id, asr_req_id = best_candidate
            else:
                # Offline/deterministic WAV + word timings fallback
                raw_wpm = 122.0 if scene.scene_id == "S01" else 148.0  # exercises pace normalization!
                _, word_timings, raw_dur = synthesize_deterministic_speech_wav(
                    scene.narration_text,
                    raw_wav,
                    wpm=raw_wpm,
                )
                # In offline fixture mode cap duration cleanly to spec.target_duration_s scale
                if spec.offline_fixture:
                    raw_dur = min(raw_dur, max(1.4, spec.target_duration_s / max(1, len(scenes))))
                transcript_text = " ".join(w["word"] for w in word_timings)

            norm_wav = audio_dir / f"{scene.scene_id}_norm.wav"
            norm_path, scaled_timings, norm_dur, qc = normalize_scene_audio(
                scene,
                raw_wav,
                word_timings,
                transcript_text,
                norm_wav,
                style_instructions=style_instructions,
                raw_duration_s=raw_dur,
                attempts=attempts_used,
                rerecord_reasons=rerecord_reasons,
                tts_provider=tts_provider_name,
                tts_request_id=tts_req_id,
                asr_provider=asr_provider_name,
                asr_request_id=asr_req_id,
            )
            scene.audio_path = str(norm_path)
            scene.word_timings = scaled_timings
            scene.target_duration_s = max(1.2, round(norm_dur, 3))
            # Cue visual animations on the spoken reveal word
            cue_word = next((b.reveal_cue_word for b in beats if b.beat_id == scene.beat_id), None)
            if cue_word:
                hit = next((w for w in scaled_timings if cue_word.lower() in w["word"].lower()), None)
                if hit:
                    scene.cue_anchors.append({"cue_word": cue_word, "start_s": hit["start_s"]})
            scene_wavs.append((scene, norm_path, scene.target_duration_s))
            scene_qcs.append(qc)
        _finish_task(
            "narration",
            f"narrate_and_align_scenes:{live_tts.name if live_tts is not None else 'deterministic'}",
            f"Narrated {len(scenes)} scenes on {voice_policy.voice_model} "
            f"({voice_policy.voice_id}); pace & -17 LUFS QC done.",
        )

        # 6b. Pacing Split: split single-still scenes longer than ~6 s into 2+ visual beats
        scenes, split_records = split_long_still_scenes(scenes)
        if split_records:
            log.scenes = scenes
            for rec in split_records:
                log.decisions.append({"stage": "pacing", "action": "split_long_still_scene", **rec})
            _emit("pacing.still_scenes_split", "pacing", {"splits": split_records})
            canonical_sb = director_scenes_to_storyboard(
                scenes,
                title=title or spec.brief[:120],
                format=spec.format,
                narrator=spec.voice_id or "Narrator",
            )
            canonical_sb_dict = canonical_sb.model_dump(mode="json")
            log.canonical_storyboard = canonical_sb_dict
            (output_dir / "storyboard.json").write_text(json.dumps(canonical_sb_dict, indent=2), encoding="utf-8")
            log.ops_notes.append(
                f"Split {len(split_records)} long still scene(s) (>6s) into multi-beat visual sequences: "
                + ", ".join(f"{r['source_scene_id']}->{'/'.join(r['split_scene_ids'])}" for r in split_records)
            )

        # 7. Assets + Motion Graphics Generation (Items 1 & 2, Fable c & j)
        _start_task("assets")
        assets_dir = output_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        generated_still_by_scene_id: dict[str, str] = {}
        for scene in scenes:
            spec_data = scene.data_spec or {}
            split_strategy = str(spec_data.get("split_visual_strategy") or "")
            shared_from = spec_data.get("split_shared_image_from")
            if shared_from and str(shared_from) in generated_still_by_scene_id:
                scene.asset_path = generated_still_by_scene_id[str(shared_from)]
                continue
            if scene.ai_generated and scene.visual_prompt:
                try:
                    gen = media.generate_image(
                        scene.visual_prompt,
                        style_frame=style_frame,
                        out_path=assets_dir / f"{scene.scene_id}_v{scene.revision}.png",
                        width=width,
                        height=height,
                        budget=cost_budget,
                        cost_log=log.cost_log,
                        idempotency_key=f"{rid}:{scene.scene_id}:v{scene.revision}",
                    )
                    scene.asset_path = str(gen.path)
                    scene.provider_used = gen.provider
                    scene.provider_request_id = gen.provider_request_id
                    generated_still_by_scene_id[scene.scene_id] = str(gen.path)
                except BudgetCapExceeded:
                    parent_id = str(spec_data.get("split_parent_scene_id") or "")
                    fallback_src = generated_still_by_scene_id.get(f"{parent_id}a") if parent_id else None
                    if split_strategy == "second_generated_image" and fallback_src:
                        scene.asset_path = fallback_src
                        scene.data_spec = _extract_callout_payload(
                            scene.title,
                            scene.narration_text,
                            beat_index=int(spec_data.get("split_beat_index") or 2),
                            base_data_spec={
                                **spec_data,
                                "split_visual_strategy": "still_callout_card",
                                "split_needs_new_image": False,
                                "split_shared_image_from": f"{parent_id}a",
                            },
                        )
                        scene.motion_template = "still_callout_card"
                        log.decisions.append(
                            {
                                "stage": "assets",
                                "scene_id": scene.scene_id,
                                "action": "split_second_image_budget_fallback_to_callout",
                            }
                        )
                    else:
                        raise
        _finish_task(
            "assets",
            f"generate_assets:{media.name}",
            f"Generated AI assets via {media.name} with commercial license check.",
        )

        _start_task("motion_graphics")
        scene_clips: dict[str, Path] = {}
        fallback_records: dict[str, dict[str, Any]] = {}
        scene_repairs_used: dict[str, int] = {}
        scene_runtime_defects: dict[str, list[str]] = {}
        scene_pacing_metrics: dict[str, dict[str, Any]] = {}
        max_repairs_per_scene = max(0, int(spec.max_repairs_per_scene))
        used_ssd_staging = False
        renderers_used: set[str] = set()
        for scene in scenes:
            art = self._render_scene_with_resilience(
                scene,
                style_frame,
                brain=brain,
                spec=spec,
                output_dir=output_dir,
                width=width,
                height=height,
                log=log,
                emit=_emit,
                fallback_records=fallback_records,
                generate_initial_code=True,
                max_repair_attempts=max_repairs_per_scene,
                scene_repairs_used=scene_repairs_used,
                max_repairs_per_scene=max_repairs_per_scene,
                stage="motion_graphics",
            )
            renderers_used.add(art.renderer_kind)
            used_ssd_staging = used_ssd_staging or art.used_local_ssd_staging
            scene.review_frame_paths = [str(p) for p in art.review_frames]
            scene_clips[scene.scene_id] = art.clip_path
            scene_runtime_defects[scene.scene_id] = list(art.runtime_defects)
            if art.pacing_metrics:
                scene_pacing_metrics[scene.scene_id] = dict(art.pacing_metrics)
        if used_ssd_staging:
            log.ops_notes.append(
                "External volume detected; staged temporary render files on local SSD (Fable ops lesson j)."
            )
        if renderers_used:
            log.ops_notes.append(f"Motion renderer(s) used: {', '.join(sorted(renderers_used))}.")
        if fallback_records:
            log.ops_notes.append(
                f"Deterministic still/Ken-Burns fallback used for scene(s): {', '.join(sorted(fallback_records))}."
            )
        _finish_task(
            "motion_graphics",
            "render_sandboxed_motion_scenes",
            f"Rendered {len(scenes)} scenes without Remotion ({', '.join(sorted(renderers_used))}).",
        )

        # 8. Pixel Taste Checks & Bounded Regeneration / Re-Edit Loop (Item 3, Fable g)
        _start_task("pixel_review")
        critic_takes_sheet = _supports_kwarg(critic.critique_scene, "contact_sheet_path")
        brain_refine_takes_sf = _supports_kwarg(brain.refine_scene, "style_frame")
        for pass_num in range(1, max(1, spec.max_review_passes) + 1):
            all_review_frames: list[Path] = []
            labels: list[str] = []
            for s in scenes:
                if s.review_frame_paths:
                    all_review_frames.append(Path(s.review_frame_paths[min(1, len(s.review_frame_paths) - 1)]))
                    labels.append(f"{s.scene_id} v{s.revision}")
            sheet_path = build_contact_sheet(
                all_review_frames,
                output_dir / "qc" / f"contact_sheet_pass_{pass_num}.jpg",
                labels=labels,
            )
            review_pass = VisionReviewPass(pass_number=pass_num, contact_sheet_path=str(sheet_path))
            for scene in scenes:
                frame_paths = [Path(p) for p in scene.review_frame_paths]
                try:
                    critique_kwargs: dict[str, Any] = {
                        "scene": scene,
                        "pass_number": pass_num,
                        "brief": spec.brief,
                        "style_frame": style_frame,
                        "benchmark_profile": spec.benchmark_profile,
                        "frame_paths": frame_paths,
                    }
                    if critic_takes_sheet:
                        critique_kwargs["contact_sheet_path"] = sheet_path
                    critique = critic.critique_scene(**critique_kwargs)
                except BudgetCapExceeded:
                    review_pass.budget_halted = True
                    log.decisions.append(
                        {
                            "stage": "pixel_review",
                            "pass": pass_num,
                            "scene_id": scene.scene_id,
                            "action": "budget_halted_critique",
                        }
                    )
                    break
                # Merge deterministic runtime data-binding/pacing defects and pixel checks.
                extra_defects: list[str] = list(scene_runtime_defects.get(scene.scene_id) or [])
                if not isinstance(critic, DeterministicVisionCritic):
                    det_defects, _det_metrics = inspect_frame_pixels(
                        frame_paths,
                        check_edge_clipping=(scene.kind == "code_graphics" or not scene.asset_path),
                        exclude_top_right_badge=bool(scene.ai_generated),
                    )
                    extra_defects.extend(det_defects)
                if extra_defects:
                    added_any = False
                    for defect_item in extra_defects:
                        prefix = defect_item.split(":", 1)[0]
                        if prefix in ("static_hold_exceeded", "near_empty_after_0.8s") and any(
                            existing.startswith(f"{prefix}:") for existing in critique.defects
                        ):
                            continue
                        if defect_item not in critique.defects:
                            critique.defects.append(defect_item)
                            added_any = True
                    if added_any:
                        critique.passed = False
                        only_motion_defects = all(
                            d.startswith("static_hold_exceeded:") or d.startswith("near_empty_after_0.8s:")
                            for d in critique.defects
                        )
                        critique.action = (
                            "re_edit" if (scene.kind == "code_graphics" or only_motion_defects) else "regenerate"
                        )
                        extra_notes: list[str] = []
                        if "missing value" in extra_defects:
                            extra_notes.append(
                                "Fix missing/undefined/NaN numeric binding so every number renders cleanly."
                            )
                        if any(d.startswith("static_hold_exceeded:") for d in extra_defects):
                            extra_notes.append(
                                "Eliminate static hold > 4.0s by adding continuous eased Ken Burns, "
                                "parallax, or animation."
                            )
                        if any(d.startswith("near_empty_after_0.8s:") for d in extra_defects):
                            extra_notes.append(
                                "Finish entrance animations by min(1.2s, 25% of scene) so frame is "
                                "never near-empty after 0.8s."
                            )
                        for note_item in extra_notes:
                            if note_item not in critique.fix_notes:
                                critique.fix_notes = (
                                    f"{critique.fix_notes}; {note_item}".strip("; ")
                                    if critique.fix_notes
                                    else note_item
                                )
                if scene.scene_id in fallback_records:
                    fb = fallback_records[scene.scene_id]
                    if "motion_fallback_still_scene" not in critique.defects:
                        critique.defects.append("motion_fallback_still_scene")
                    fb_note = (
                        f"Fallback to deterministic still/Ken-Burns scene (_STILL_SCENE_CODE) "
                        f"after {fb['repair_attempts']} repair attempt(s): {fb['error'][:200]}"
                    )
                    if fb_note not in critique.fix_notes:
                        critique.fix_notes = (
                            f"{critique.fix_notes}; {fb_note}".strip("; ") if critique.fix_notes else fb_note
                        )
                review_pass.critiques.append(critique)
                _emit(
                    "vision.critique",
                    "pixel_review",
                    {
                        "pass": pass_num,
                        "scene_id": scene.scene_id,
                        "passed": critique.passed,
                        "overall_score": critique.overall_score,
                        "defects": critique.defects,
                        "action": critique.action,
                    },
                )
                if not critique.passed and pass_num < spec.max_review_passes and scene.scene_id not in fallback_records:
                    used_repairs = scene_repairs_used.get(scene.scene_id, 0)
                    if used_repairs >= max_repairs_per_scene:
                        log.decisions.append(
                            {
                                "stage": "pixel_review",
                                "pass": pass_num,
                                "scene_id": scene.scene_id,
                                "action": "scene_repair_cap_reached",
                                "cap": max_repairs_per_scene,
                                "repairs_used": used_repairs,
                            }
                        )
                        continue
                    scene_repairs_used[scene.scene_id] = used_repairs + 1
                    try:
                        if brain_refine_takes_sf:
                            brain.refine_scene(scene, critique.defects, critique.fix_notes, style_frame=style_frame)
                        else:
                            brain.refine_scene(scene, critique.defects, critique.fix_notes)
                    except BudgetCapExceeded:
                        review_pass.budget_halted = True
                        log.decisions.append(
                            {
                                "stage": "pixel_review",
                                "pass": pass_num,
                                "scene_id": scene.scene_id,
                                "action": "budget_halted_refine",
                            }
                        )
                        break
                    log.decisions.append(
                        {
                            "stage": "pixel_review",
                            "pass": pass_num,
                            "scene_id": scene.scene_id,
                            "action": critique.action,
                            "defects": critique.defects,
                            "new_revision": scene.revision,
                        }
                    )
                    if critique.action == "regenerate" and scene.ai_generated and scene.visual_prompt:
                        try:
                            gen = media.generate_image(
                                scene.visual_prompt,
                                style_frame=style_frame,
                                out_path=assets_dir / f"{scene.scene_id}_v{scene.revision}.png",
                                width=width,
                                height=height,
                                budget=cost_budget,
                                cost_log=log.cost_log,
                                idempotency_key=f"{rid}:{scene.scene_id}:v{scene.revision}",
                            )
                            scene.asset_path = str(gen.path)
                            scene.provider_used = gen.provider
                            scene.provider_request_id = gen.provider_request_id
                            review_pass.scenes_regenerated.append(scene.scene_id)
                        except BudgetCapExceeded:
                            review_pass.budget_halted = True
                            log.decisions.append(
                                {
                                    "stage": "pixel_review",
                                    "pass": pass_num,
                                    "scene_id": scene.scene_id,
                                    "action": "budget_halted_regen",
                                }
                            )
                            continue
                    else:
                        review_pass.scenes_reedited.append(scene.scene_id)
                    art = self._render_scene_with_resilience(
                        scene,
                        style_frame,
                        brain=brain,
                        spec=spec,
                        output_dir=output_dir,
                        width=width,
                        height=height,
                        log=log,
                        emit=_emit,
                        fallback_records=fallback_records,
                        generate_initial_code=False,
                        max_repair_attempts=max_repairs_per_scene,
                        scene_repairs_used=scene_repairs_used,
                        max_repairs_per_scene=max_repairs_per_scene,
                        stage="pixel_review",
                    )
                    scene.review_frame_paths = [str(p) for p in art.review_frames]
                    scene_clips[scene.scene_id] = art.clip_path
                    scene_runtime_defects[scene.scene_id] = list(art.runtime_defects)
                    if art.pacing_metrics:
                        scene_pacing_metrics[scene.scene_id] = dict(art.pacing_metrics)
                    if scene.scene_id in fallback_records:
                        fb = fallback_records[scene.scene_id]
                        if "motion_fallback_still_scene" not in critique.defects:
                            critique.defects.append("motion_fallback_still_scene")
                        fb_note = (
                            f"Fallback to deterministic still/Ken-Burns scene (_STILL_SCENE_CODE) "
                            f"after {fb['repair_attempts']} repair attempt(s): {fb['error'][:200]}"
                        )
                        if fb_note not in critique.fix_notes:
                            critique.fix_notes = (
                                f"{critique.fix_notes}; {fb_note}".strip("; ") if critique.fix_notes else fb_note
                            )

            if pass_num == 1 and fallback_records:
                critiqued_ids = {c.scene_id for c in review_pass.critiques}
                for fb_scene_id, fb in fallback_records.items():
                    if fb_scene_id not in critiqued_ids:
                        review_pass.critiques.append(
                            FrameCritique(
                                pass_number=pass_num,
                                scene_id=fb_scene_id,
                                scores={},
                                overall_score=0.0,
                                defects=["motion_fallback_still_scene"],
                                passed=False,
                                action="keep",
                                fix_notes=(
                                    f"Fallback to deterministic still/Ken-Burns scene (_STILL_SCENE_CODE) "
                                    f"after {fb['repair_attempts']} repair attempt(s): {fb['error'][:200]}"
                                ),
                            )
                        )

            log.vision_passes.append(review_pass)
            if (
                review_pass.all_passed
                or review_pass.budget_halted
                or (not review_pass.scenes_regenerated and not review_pass.scenes_reedited)
            ):
                break
        _finish_task(
            "pixel_review",
            "vision_critique_frames",
            f"Completed {len(log.vision_passes)} pixel review pass(es).",
        )

        # 9. Master Audio Mix + TV-Range bt709 Publish Master Encode (Fable f & h)
        _start_task("edit")
        live_music = self._resolve_music_provider(spec)
        music_fallback_notes: list[str] = []

        def _live_music_bed(act_idx: int, mood: str, bed_dur: float, bed_path: Path) -> dict[str, Any]:
            assert live_music is not None
            bed_res = live_music.generate_act_bed(
                act_idx,
                mood,
                bed_dur,
                bed_path,
                brief=spec.brief,
                budget=cost_budget,
                cost_log=log.cost_log,
                idempotency_key=f"{rid}:music:act{act_idx}",
            )
            if bed_res.fallback_used:
                music_fallback_notes.append(f"Act {act_idx} music fell back to CC0 ({bed_res.fallback_reason})")
                log.decisions.append(
                    {
                        "stage": "edit",
                        "action": "music_fallback_cc0",
                        "act_index": act_idx,
                        "reason": bed_res.fallback_reason,
                    }
                )
            return {
                "provider": bed_res.provider,
                "model": bed_res.model,
                "provider_request_id": bed_res.provider_request_id,
                "commercial_license": bed_res.commercial_license,
                "commercial_allowed": bed_res.commercial_allowed,
                "fallback_used": bed_res.fallback_used,
            }

        master_wav, audio_report = mix_master_audio(
            scene_wavs,
            output_dir / "audio" / "master_mix.wav",
            work_dir=output_dir / "audio" / "mix_work",
            voice_model=voice_policy.voice_model,
            voice_id=voice_policy.voice_id,
            voice_is_stock=True,
            single_model_consistent=voice_policy.is_consistent,
            scene_qcs=scene_qcs,
            music_bed_fn=_live_music_bed if live_music is not None else None,
            include_music=(spec.music_mode != "off"),
        )
        log.audio_qc = audio_report
        if live_music is not None:
            log.ops_notes.append(
                f"Music mode={spec.music_mode} via {live_music.name} ({len(audio_report.act_music_beds)} act beds)."
            )
        for note in music_fallback_notes:
            log.ops_notes.append(note)

        ordered_clips = [scene_clips[s.scene_id] for s in scenes]
        master_mp4, master_probe = encode_publish_master(
            ordered_clips,
            master_wav,
            output_dir / "output.mp4",
            width=width,
            height=height,
            fps=spec.fps,
            expected_format=spec.format,
            work_dir=output_dir / "render_work",
        )
        _finish_task(
            "edit",
            "mix_and_encode_master",
            f"Encoded {master_probe['width']}x{master_probe['height']} {master_probe['pix_fmt']} "
            f"{master_probe['color_range']} {master_probe['color_primaries']} ({master_probe['duration_s']}s).",
        )

        # 10. 60-Frame Overview + Whole-Video Review (Item 3, Fable g)
        _start_task("final_review")
        overview_path, sampled_count = build_final_overview_sheet(
            master_mp4,
            output_dir,
            frame_count=60,
            duration_s=float(master_probe["duration_s"]),
        )
        full_transcript = " ".join(s.narration_text for s in scenes)
        probe_metrics = {
            "black_frames_count": master_probe["black_frames_count"],
            "duration_s": master_probe["duration_s"],
            "audio_lufs": audio_report.master_lufs,
            "peak_dbtp": audio_report.master_peak_dbtp,
            "pixel_format": master_probe["pix_fmt"],
            "color_range": master_probe["color_range"],
            "color_primaries": master_probe["color_primaries"],
        }
        whole_review_budget_fallback = False
        try:
            whole_review = critic.review_whole_video(
                overview_sheet=overview_path,
                sampled_frame_count=sampled_count,
                transcript=full_transcript,
                brief=spec.brief,
                style_frame=style_frame,
                benchmark_profile=spec.benchmark_profile,
                probe_metrics=probe_metrics,
            )
        except BudgetCapExceeded:
            whole_review_budget_fallback = True
            whole_review = DeterministicVisionCritic().review_whole_video(
                overview_sheet=overview_path,
                sampled_frame_count=sampled_count,
                transcript=full_transcript,
                brief=spec.brief,
                style_frame=style_frame,
                benchmark_profile=spec.benchmark_profile,
                probe_metrics=probe_metrics,
            )
            log.decisions.append({"stage": "final_review", "action": "budget_halted_whole_video_vision"})
        log.whole_video_review = whole_review
        _emit("vision.whole_video_review", "final_review", whole_review.to_dict())
        _finish_task(
            "final_review",
            "review_whole_video",
            f"Reviewed {sampled_count} overview frames; passed={whole_review.passed}.",
        )

        # 11. Publish Kit (Fable h) + Honest Not-Verified List (Fable i)
        _start_task("publish_kit")
        kit = build_publish_kit(
            brief=spec.brief,
            title=title,
            scenes=scenes,
            style_frame=style_frame,
            factcheck=factcheck,
            master_mp4=master_mp4,
            master_probe=master_probe,
            out_dir=output_dir,
        )
        log.publish_kit = kit
        log.not_verified = [
            "Audio listening quality: narration tone, music taste, and SFX balance were verified numerically "
            "(LUFS, true peak, WPM, transcript match) only — nobody listened to the audio by ear.",
            "Provider invoice reconciliation: settled costs reflect API/list estimates "
            "until provider billing invoices close.",
        ]
        if whole_review_budget_fallback:
            log.not_verified.append(
                "Final 60-frame overview multimodal LLM review was skipped due to budget cap; "
                "numeric/probe checks ran deterministically."
            )
        if any(c.paywalled_note for c in factcheck.claims):
            log.not_verified.append(
                "One or more cited academic papers were paywalled and verified via secondary summaries."
            )
        if any(c.verdict == "unverified" for c in factcheck.claims):
            log.not_verified.append(
                "One or more claims could not be verified against fetched primary sources and were flagged unverified."
            )
        if used_linear_asr_fallback:
            log.not_verified.append(
                "Whisper ASR was unavailable for live narration; word timestamps were estimated linearly."
            )
        for fb in fallback_records.values():
            log.not_verified.append(
                f"Scene {fb['scene_id']} fell back to deterministic still/Ken-Burns scene (_STILL_SCENE_CODE) "
                f"after {fb['repair_attempts']} repair attempt(s): {fb['error'][:240]}"
            )
        _finish_task(
            "publish_kit", "build_publish_kit", f"Wrote publish kit (description {kit.description_chars} chars)."
        )

        # 12. Pacing Summary + Human Approval Gate
        log.pacing_summary = build_pacing_summary(
            scenes,
            scene_pacing_metrics,
            split_scenes_count=len(split_records),
            total_duration_s=log.finished_duration_s,
        )
        _start_task("approval")
        manifest = {
            "output.mp4": str(master_mp4),
            "thumbnail.jpg": kit.thumbnail_path,
            "captions_en.srt": kit.captions_srt_path,
            "metadata.json": kit.metadata_json_path,
            "youtube_metadata.md": kit.youtube_metadata_md_path,
            "SOURCES.md": kit.sources_md_path,
            "overview.jpg": str(overview_path),
            "production_log.json": str(output_dir / "production_log.json"),
        }
        (output_dir / "production_log.json").write_text(json.dumps(log.to_dict(), indent=2) + "\n", encoding="utf-8")
        _emit(
            "director.awaiting_approval",
            "approval",
            {
                "run_id": rid,
                "total_cost_usd": log.total_cost_usd,
                "master_probe": master_probe,
                "pacing_summary": log.pacing_summary,
                "not_verified": log.not_verified,
            },
        )

        return DirectorRunResult(
            run_id=rid,
            status="awaiting_approval",
            stage="approval",
            progress=0.95,
            task_list=[t.to_dict() for t in tasks],
            style_frame=style_frame.to_dict(),
            production_log=log.to_dict(),
            artifact_manifest=manifest,
            spent_usd=log.total_cost_usd,
            output_dir=str(output_dir),
        )
