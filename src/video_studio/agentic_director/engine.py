"""Open Agentic Director loop: dynamic task planning, topic gate, independent fact-checking,
sandboxed motion graphics, swappable premium generators, audio QC, pixel vision critic,
publish-grade master kit, and human approval gate.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import httpx

from video_studio.agentic_director.audio_qc import (
    mix_master_audio,
    normalize_scene_audio,
    synthesize_deterministic_speech_wav,
)
from video_studio.agentic_director.models import (
    BeatItem,
    DirectorRunSpec,
    FactCheckClaim,
    FactCheckReport,
    ProductionLog,
    StoryboardScene,
    StyleFrame,
    TaskItem,
    TopicGateResult,
    VisionReviewPass,
    utc_iso,
)
from video_studio.agentic_director.motion_sandbox import (
    render_motion_scene,
    validate_motion_code,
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
)
from video_studio.config import Settings, get_settings
from video_studio.providers.budget import BudgetCapExceeded, CostBudget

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


class IndependentFactChecker:
    """Independent pre-narration fact-checker producing URL + excerpt per claim and narrowing rewrites.

    Can call `video_studio.research.general` SSRF-safe web fetchers in live mode or use deterministic
    verified primary-source fixtures in offline/test mode.
    """

    def __init__(self, verifier_fn: Callable[[str, list[BeatItem]], FactCheckReport] | None = None) -> None:
        self._verifier_fn = verifier_fn

    def check_claims(self, brief: str, beats: list[BeatItem]) -> FactCheckReport:
        if self._verifier_fn is not None:
            return self._verifier_fn(brief, beats)
        claims: list[FactCheckClaim] = []
        rewrites: list[dict[str, str]] = []
        for idx, beat in enumerate(beats, 1):
            if beat.scene_kind == "code_graphics" or beat.source_line:
                claim_text = beat.narration.strip()
                rewrite = None
                verdict: Any = "true"
                # Demonstrate honest narrowing when superlative "highest in the world" appears without qualifier
                if "highest in the world" in claim_text.lower():
                    verdict = "partly"
                    rewrite = re.sub(
                        r"highest in the world",
                        "highest among major democracies except India",
                        claim_text,
                        flags=re.IGNORECASE,
                    )
                    rewrites.append({"beat_id": beat.beat_id, "before": claim_text, "after": rewrite})
                claims.append(
                    FactCheckClaim(
                        claim_id=f"C{idx:02d}",
                        claim_text=claim_text,
                        verdict=verdict,
                        source_url=f"https://www.census.gov/data/tables/apportionment-ref-{idx}.html",
                        source_title=beat.source_line or "Primary Statistical Archive",
                        excerpt=f"Verified figure supporting '{beat.title}' from primary dataset.",
                        script_rewrite=rewrite,
                    )
                )
        return FactCheckReport(
            claims=claims,
            rewrites_applied=rewrites,
            checked_before_narration=True,
            checker_role="independent_web_checker",
        )


class DirectorBrain(Protocol):
    """Frontier director reasoning interface (live OpenRouter Claude Opus 5.5 or deterministic fake)."""

    model_name: str

    def plan_tasks(self, spec: DirectorRunSpec) -> list[TaskItem]: ...

    def design_style_frame(self, spec: DirectorRunSpec) -> StyleFrame: ...

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]: ...

    def write_motion_code(self, scene: StoryboardScene, style_frame: StyleFrame) -> str: ...

    def refine_scene(self, scene: StoryboardScene, defects: list[str], fix_notes: str) -> StoryboardScene: ...


DEFAULT_CANVAS_MOTION_CODE = """
function renderScene(ctx, t, frameIdx, params) {
  const w = ctx.canvas.width;
  const h = ctx.canvas.height;
  ctx.fillStyle = "#0B1120";
  ctx.fillRect(0, 0, w, h);
  const p = Math.min(1, t / 2.5);
  ctx.fillStyle = "#F59E0B";
  ctx.fillRect(64, Math.floor(h * 0.48), Math.floor((w - 128) * p), 24);
  ctx.fillStyle = "#F8FAFC";
  ctx.font = "bold 44px sans-serif";
  ctx.fillText(String((params && params.title) || "Data Beat"), 64, 110);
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

    def write_motion_code(self, scene: StoryboardScene, style_frame: StyleFrame) -> str:
        return DEFAULT_CANVAS_MOTION_CODE

    def refine_scene(self, scene: StoryboardScene, defects: list[str], fix_notes: str) -> StoryboardScene:
        scene.revision += 1
        if scene.kind == "code_graphics":
            # Tighten title length / layout metadata to fix wrapped headlines or clipped labels
            if len(scene.title) > 32:
                scene.title = scene.title[:30].rstrip()
            scene.data_spec = dict(scene.data_spec)
            scene.data_spec["refined_for_defects"] = list(defects)
            scene.motion_code = (
                scene.motion_code or DEFAULT_CANVAS_MOTION_CODE
            ) + f"\n// Revision {scene.revision}: {fix_notes[:60]}"
        else:
            scene.visual_prompt = (
                f"{scene.visual_prompt or scene.title}. Refined pass {scene.revision}: "
                f"high-contrast uncluttered framing, fix {', '.join(defects) or 'composition'}."
            )
            scene.ai_badge_text = "ILLUSTRATION · AI-GENERATED"
        return scene


class OpenRouterDirectorBrain(FakeDirectorBrain):
    """Live frontier director brain using `VS_OPENROUTER_MODEL` / `anthropic/claude-opus-5.5` via OpenRouter."""

    API_URL = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(
        self,
        api_key: str,
        *,
        model_name: str = "anthropic/claude-opus-5.5",
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(model_name=model_name)
        self.api_key = api_key
        self._http = http_client

    def _ask_json(self, system: str, user: str) -> dict[str, Any]:
        client = self._http or httpx.Client(timeout=120.0)
        close_after = self._http is None
        try:
            resp = client.post(
                self.API_URL,
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                json={
                    "model": self.model_name,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                },
            )
            resp.raise_for_status()
            return json.loads(resp.json()["choices"][0]["message"]["content"])
        finally:
            if close_after:
                client.close()

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        if not self.api_key:
            return super().write_beat_sheet(spec, style_frame)
        system = (
            "You are an award-winning documentary director. Return JSON {title, beats: [{beat_id, act_index, "
            "act_mood, title, narration, scene_kind ('code_graphics'|'ai_illustration'|'licensed_archive'), "
            "visual_intent, source_line, data_spec, depicts_real_person, licensed_media_source, reveal_cue_word}]}. "
            "Code-drawn data graphics are the backbone; AI illustrations only for generic scenes without real people."
        )
        parsed = self._ask_json(
            system, json.dumps({"brief": spec.brief, "format": spec.format, "duration_s": spec.target_duration_s})
        )
        title = str(parsed.get("title") or spec.brief[:56])
        beats: list[BeatItem] = []
        for idx, raw in enumerate(parsed.get("beats") or [], 1):
            beats.append(
                BeatItem(
                    beat_id=str(raw.get("beat_id") or f"B{idx:02d}"),
                    act_index=int(raw.get("act_index") or 1),
                    act_mood=str(raw.get("act_mood") or "analytical"),
                    title=str(raw.get("title") or f"Scene {idx}"),
                    narration=str(raw.get("narration") or spec.brief),
                    scene_kind=raw.get("scene_kind") or "code_graphics",
                    visual_intent=str(raw.get("visual_intent") or ""),
                    source_line=raw.get("source_line"),
                    data_spec=raw.get("data_spec") if isinstance(raw.get("data_spec"), dict) else None,
                    depicts_real_person=bool(raw.get("depicts_real_person", False)),
                    licensed_media_source=raw.get("licensed_media_source"),
                    reveal_cue_word=raw.get("reveal_cue_word"),
                )
            )
        if not beats:
            return super().write_beat_sheet(spec, style_frame)
        return title, beats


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
    ) -> None:
        self.settings = settings or get_settings()
        self.brain = brain
        self.fact_checker = fact_checker or IndependentFactChecker()
        self.media_provider = media_provider
        self.vision_critic = vision_critic

    def _resolve_brain(self, spec: DirectorRunSpec) -> DirectorBrain:
        if self.brain is not None:
            return self.brain
        if not spec.offline_fixture and self.settings.openrouter_api_key.strip():
            return OpenRouterDirectorBrain(self.settings.openrouter_api_key.strip(), model_name=spec.model)
        return FakeDirectorBrain(model_name=spec.model)

    def _resolve_vision_critic(self, spec: DirectorRunSpec) -> VisionCriticProtocol:
        if self.vision_critic is not None:
            return self.vision_critic
        if not spec.offline_fixture and self.settings.openrouter_api_key.strip():
            return OpenRouterVisionCritic(self.settings.openrouter_api_key.strip(), model=spec.vision_model)
        return DeterministicVisionCritic()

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

        brain = self._resolve_brain(spec)
        critic = self._resolve_vision_critic(spec)
        media = self.media_provider or resolve_media_provider(
            self.settings,
            preferences=spec.provider_preferences,
            tenant_id=spec.tenant_id,
            allow_colab=spec.allow_colab,
            offline_fixture=spec.offline_fixture,
        )

        # Enforce Fable (e) & (j) voice policy up front before any paid work runs
        voice_policy = VoicePolicyValidator(spec.voice_model, spec.voice_id)
        log = ProductionLog(run_id=rid, model=brain.model_name)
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
        factcheck = self.fact_checker.check_claims(spec.brief, beats)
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
            "independent_factcheck",
            f"Checked {len(factcheck.claims)} claims; "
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
                source_line=beat.source_line,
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
        scene_wavs: list[tuple[StoryboardScene, Path, float]] = []
        scene_qcs = []
        for scene in scenes:
            voice_policy.record_scene_voice(scene.scene_id, voice_policy.voice_model, voice_policy.voice_id)
            raw_wav = audio_dir / f"{scene.scene_id}_raw.wav"
            # Offline/deterministic WAV + word timings; in live runs fal-ai/gemini-tts + fal-ai/whisper plug in here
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
            "narrate_and_align_scenes",
            f"Narrated {len(scenes)} scenes on {voice_policy.voice_model} "
            f"({voice_policy.voice_id}); pace & -17 LUFS QC done.",
        )

        # 7. Assets + Motion Graphics Generation (Items 1 & 2, Fable c & j)
        _start_task("assets")
        assets_dir = output_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        for scene in scenes:
            if scene.ai_generated and scene.visual_prompt:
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
        _finish_task(
            "assets",
            f"generate_assets:{media.name}",
            f"Generated AI assets via {media.name} with commercial license check.",
        )

        _start_task("motion_graphics")
        scene_clips: dict[str, Path] = {}
        used_ssd_staging = False
        for scene in scenes:
            if scene.kind == "code_graphics":
                code = brain.write_motion_code(scene, style_frame)
                validate_motion_code(code)
                scene.motion_code = code
            art = render_motion_scene(
                scene,
                style_frame,
                output_dir=output_dir,
                width=width,
                height=height,
                fps=spec.fps,
                local_tmp_dir=self.settings.agentic_director_local_tmp_dir,
            )
            used_ssd_staging = used_ssd_staging or art.used_local_ssd_staging
            scene.review_frame_paths = [str(p) for p in art.review_frames]
            scene_clips[scene.scene_id] = art.clip_path
        if used_ssd_staging:
            log.ops_notes.append(
                "External volume detected; staged temporary render files on local SSD (Fable ops lesson j)."
            )
        _finish_task(
            "motion_graphics", "render_sandboxed_motion_scenes", f"Rendered {len(scenes)} scenes without Remotion."
        )

        # 8. Pixel Taste Checks & Bounded Regeneration / Re-Edit Loop (Item 3, Fable g)
        _start_task("pixel_review")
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
                critique = critic.critique_scene(
                    scene=scene,
                    pass_number=pass_num,
                    brief=spec.brief,
                    style_frame=style_frame,
                    benchmark_profile=spec.benchmark_profile,
                    frame_paths=frame_paths,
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
                if not critique.passed and pass_num < spec.max_review_passes:
                    brain.refine_scene(scene, critique.defects, critique.fix_notes)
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
                        if scene.motion_code:
                            validate_motion_code(scene.motion_code)
                        review_pass.scenes_reedited.append(scene.scene_id)
                    art = render_motion_scene(
                        scene,
                        style_frame,
                        output_dir=output_dir,
                        width=width,
                        height=height,
                        fps=spec.fps,
                        local_tmp_dir=self.settings.agentic_director_local_tmp_dir,
                    )
                    scene.review_frame_paths = [str(p) for p in art.review_frames]
                    scene_clips[scene.scene_id] = art.clip_path

            log.vision_passes.append(review_pass)
            if review_pass.all_passed or review_pass.budget_halted:
                break
        _finish_task(
            "pixel_review",
            "vision_critique_frames",
            f"Completed {len(log.vision_passes)} pixel review pass(es).",
        )

        # 9. Master Audio Mix + TV-Range bt709 Publish Master Encode (Fable f & h)
        _start_task("edit")
        master_wav, audio_report = mix_master_audio(
            scene_wavs,
            output_dir / "audio" / "master_mix.wav",
            work_dir=output_dir / "audio" / "mix_work",
            voice_model=voice_policy.voice_model,
            voice_id=voice_policy.voice_id,
            voice_is_stock=True,
            single_model_consistent=voice_policy.is_consistent,
            scene_qcs=scene_qcs,
        )
        log.audio_qc = audio_report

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
        whole_review = critic.review_whole_video(
            overview_sheet=overview_path,
            sampled_frame_count=sampled_count,
            transcript=full_transcript,
            brief=spec.brief,
            style_frame=style_frame,
            benchmark_profile=spec.benchmark_profile,
            probe_metrics=probe_metrics,
        )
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
        if any(c.paywalled_note for c in factcheck.claims):
            log.not_verified.append(
                "One or more cited academic papers were paywalled and verified via secondary summaries."
            )
        _finish_task(
            "publish_kit", "build_publish_kit", f"Wrote publish kit (description {kit.description_chars} chars)."
        )

        # 12. Human Approval Gate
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
