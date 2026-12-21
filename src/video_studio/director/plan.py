"""Planning stages: brief -> research -> angle + 3 hooks -> outline."""

import json
import re

from video_studio.director import prompts
from video_studio.director.context import Ctx, checked, judged, revision
from video_studio.director.duration import DEFAULT_MAX_S, extended_outline_prompt, narration_limits
from video_studio.director.duration import SOURCES_RESERVE_MS as SOURCES_RESERVE_MS
from video_studio.director.models import (
    Angle,
    AngleDecision,
    AnglePlan,
    Brief,
    Critique,
    GateResult,
    Outline,
    ResearchArtifact,
)
from video_studio.providers.base import ProviderError
from video_studio.style_bible import director_prompt_block

HOOK_MAX_WORDS = 14
ON_SCREEN_MAX_WORDS = 6
CLICKBAIT = re.compile(r"you won'?t believe|blow your mind|doctors hate|this one trick|shocking|insane", re.I)


def words(text: str) -> int:
    return len(text.split())


def length_limits(ctx: Ctx) -> tuple[int, int]:
    return narration_limits(ctx.max_duration_ms, ctx.template.tail_ms, ctx.template.director_max_narration_s)


def fact_block(ctx: Ctx) -> str:
    if ctx.sheet is None:
        return ""
    rows = "\n".join(f"{cid} [{level}] {text}" for cid, (text, level) in ctx.sheet.claim_map().items())
    return f"\n\nFact sheet (the only facts you may use):\n{rows}"


# --- brief ------------------------------------------------------------------------------------------------------


def run_brief(ctx: Ctx, feedback: str) -> Brief:
    lo, hi = length_limits(ctx)
    if lo > hi:
        raise ProviderError("Plan duration cannot fit the minimum narration, tail and sources reserve", retryable=False)
    user = (
        f"Topic: {ctx.topic}\nTemplate: {ctx.template.name} - {ctx.template.description}\n"
        f"Length limits: {lo}-{hi} seconds of narration."
    )
    if bible_block := director_prompt_block(getattr(ctx, "style_bible", None)):
        user += f"\n\n{bible_block}\nObey the active style bible's rules."
    if feedback:
        user += f"\n\nYour previous brief was rejected:\n{feedback}"
    # The brief is the producer's plan for the whole video, so it is the director's one coordinator call.
    system = prompts.BRIEF
    if hi > DEFAULT_MAX_S:
        system = system.replace("vertical (9:16) short-form explainer video", "educational explainer video")
    return ctx.director.ask("brief", "orchestrator", system, user, Brief, temperature=0.3)


def gate_brief(ctx: Ctx, brief: Brief) -> GateResult:
    lo, hi = length_limits(ctx)
    problems = []
    if not lo <= brief.length_s <= hi:
        problems.append(f"length_s {brief.length_s} is outside {lo}-{hi} s")
    return checked(problems)


# --- research (PR #70) ------------------------------------------------------------------------------------------


def run_research(ctx: Ctx, feedback: str) -> ResearchArtifact:
    from video_studio.research import FactSheet

    path = ctx.job_dir / "research.json"
    if path.exists():  # resume: the fact sheet is reused, never rebuilt
        ctx.sheet = FactSheet.model_validate_json(path.read_text())
        return ResearchArtifact(
            active=True, reason="resumed", claims=len(ctx.sheet.claims), sources=len(ctx.sheet.sources)
        )
    researcher = ctx.deps.researcher
    if researcher is None:
        return ResearchArtifact(active=False, reason="research is off for this configuration")
    budget = researcher.budget()
    # Research has its own cap (VS_RESEARCH_MAX_USD_PER_JOB) and also counts against the job's cap.
    budget.max_usd = min(budget.max_usd, max(ctx.director.config.max_usd - ctx.director.spent, 0.0))
    try:
        ctx.note("research", 0.2, "identifying subject")
        decision = researcher.decide(ctx.topic, budget)
        if not decision.active:
            return ResearchArtifact(active=False, reason=decision.reason)
        ctx.note("research", 0.5, "fetching evidence")
        sheet = researcher.fact_sheet(ctx.topic, decision.entities, budget)
    finally:
        ctx.director.budget.usage.extend(budget.usage)
    path.write_text(json.dumps(sheet.model_dump(mode="json"), indent=2, sort_keys=True))
    ctx.sheet = sheet
    return ResearchArtifact(active=True, reason=decision.reason, claims=len(sheet.claims), sources=len(sheet.sources))


def gate_research(ctx: Ctx, art: ResearchArtifact) -> GateResult:
    # Researcher.fact_sheet already fails the job on too little evidence (MIN_CLAIMS); nothing subjective to judge.
    return checked([])


# --- angle + hooks ---------------------------------------------------------------------------------------------


def run_angle(ctx: Ctx, feedback: str) -> AnglePlan:
    brief: Brief = ctx.artifacts["brief"]  # type: ignore[assignment]
    user = f"Topic: {ctx.topic}\nBrief: {brief.model_dump_json()}{fact_block(ctx)}"
    if feedback:
        user += revision(ctx, "angle", feedback, "angle and hooks")
    angle = ctx.director.ask("angle", "writer", prompts.ANGLE, user, Angle, temperature=0.8)
    decision = None
    if not ctx.director.degraded:
        listing = "\n".join(f"{i}. {h.text} | on screen: {h.on_screen} | {h.device}" for i, h in enumerate(angle.hooks))
        decision = ctx.director.ask(
            "angle:judge",
            "judge",
            prompts.ANGLE_JUDGE,
            f"Topic: {ctx.topic}\nAudience: {brief.audience}\nAngle: {angle.angle}\nHooks:\n{listing}{fact_block(ctx)}",
            AngleDecision,
            temperature=0.0,
        )
    return AnglePlan(angle=angle, decision=decision)


def hook_problems(ctx: Ctx, plan: AnglePlan) -> list[str]:
    problems = []
    texts = [h.text.strip().lower() for h in plan.angle.hooks]
    if len(set(texts)) < len(texts):
        problems.append("the three hooks must be different")
    hook = plan.hook
    if words(hook.text) > HOOK_MAX_WORDS:
        problems.append(f"chosen hook has {words(hook.text)} words; at most {HOOK_MAX_WORDS}")
    if words(hook.on_screen) > ON_SCREEN_MAX_WORDS:
        problems.append(f"on-screen hook text has {words(hook.on_screen)} words; at most {ON_SCREEN_MAX_WORDS}")
    for h in plan.angle.hooks:
        if CLICKBAIT.search(h.text) or CLICKBAIT.search(h.on_screen):
            problems.append(f"clickbait phrasing in hook {h.text!r}")
    if ctx.sheet is not None:
        from video_studio.director.script import shown_text_problems
        from video_studio.research.rules import SENTENCE_RULES

        for name, pattern in SENTENCE_RULES.items():
            if pattern.search(hook.text):
                problems.append(f"hook breaks the medical rule {name}: {hook.text!r}")
        # The overlay is checked again against the hook lines' own claims at assembly; here any fact-sheet number
        # may still be cited by those lines.
        problems += shown_text_problems(ctx, "on-screen hook", hook.on_screen, list(ctx.sheet.claim_map()))
    return problems


def gate_angle(ctx: Ctx, plan: AnglePlan) -> GateResult:
    deterministic = hook_problems(ctx, plan)
    if plan.decision is None:
        return judged(None, ctx.director.config.threshold("angle", 7.0), [], deterministic=deterministic)
    chosen = next((h for h in plan.decision.hooks if h.index == plan.decision.chosen), None)
    total = chosen.total if chosen else 0.0
    notes = [f"hook {h.index}: {h.total:.1f} {h.note}".strip() for h in plan.decision.hooks]
    return judged(total, ctx.director.config.threshold("angle", 7.0), notes, plan.decision.feedback, deterministic)


# --- outline ---------------------------------------------------------------------------------------------------


def run_outline(ctx: Ctx, feedback: str) -> Outline:
    brief: Brief = ctx.artifacts["brief"]  # type: ignore[assignment]
    plan: AnglePlan = ctx.artifacts["angle"]  # type: ignore[assignment]
    user = (
        f"Topic: {ctx.topic}\nBrief: {brief.model_dump_json()}\nTarget length: {brief.length_s} s\n"
        f"Angle: {plan.angle.angle}\nChosen hook: {plan.hook.text} (on screen: {plan.hook.on_screen})"
        f"{fact_block(ctx)}"
    )
    if bible_block := director_prompt_block(getattr(ctx, "style_bible", None)):
        user += f"\n\n{bible_block}\nFollow the pacing and structure rules of the active style bible."
    if feedback:
        user += revision(ctx, "outline", feedback, "outline")
    system = extended_outline_prompt(prompts.OUTLINE, brief.length_s)
    outline = ctx.director.ask("outline", "writer", system, user, Outline, temperature=0.5)
    # start_s is recomputed from the durations: the model's arithmetic is not trusted.
    cursor = 0.0
    beats = []
    for b in outline.beats:
        beats.append(b.model_copy(update={"start_s": round(cursor, 2)}))
        cursor += b.duration_s
    return Outline(beats=beats)


def outline_problems(ctx: Ctx, outline: Outline) -> list[str]:
    brief: Brief = ctx.artifacts["brief"]  # type: ignore[assignment]
    problems = []
    ids = [b.id for b in outline.beats]
    if ids != [f"b{i}" for i in range(1, len(ids) + 1)]:
        problems.append(f"beat ids must be b1..b{len(ids)} in order, got {ids}")
    first, last = outline.beats[0], outline.beats[-1]
    if first.role != "hook" or first.duration_s > 3.5:
        problems.append(f"the first beat must be the hook and at most 3.5 s (got {first.role}, {first.duration_s} s)")
    if last.role != "close":
        problems.append(f"the last beat must be the close (got {last.role})")
    if abs(outline.total_s - brief.length_s) > 0.1 * brief.length_s:
        problems.append(f"beats sum to {outline.total_s} s; target is {brief.length_s} s ±10 %")
    problems += [
        f"beat {b.id} is {b.duration_s} s; keep beats 1.5-15 s" for b in outline.beats if not 1.5 <= b.duration_s <= 15
    ]
    return problems


def run_outline_judge(ctx: Ctx, outline: Outline) -> Critique | None:
    if ctx.director.degraded:
        return None
    plan: AnglePlan = ctx.artifacts["angle"]  # type: ignore[assignment]
    listing = "\n".join(f"{b.id} [{b.role}] {b.duration_s}s: {b.purpose}" for b in outline.beats)
    return ctx.director.ask(
        "outline:judge",
        "judge",
        prompts.OUTLINE_JUDGE,
        f"Topic: {ctx.topic}\nHook: {plan.hook.text}\nOutline:\n{listing}",
        Critique,
        temperature=0.0,
    )


def gate_outline(ctx: Ctx, outline: Outline) -> GateResult:
    deterministic = outline_problems(ctx, outline)
    threshold = ctx.director.config.threshold("outline", 7.0)
    if deterministic:  # do not pay a judge for an outline that already fails
        return checked(deterministic)
    review = run_outline_judge(ctx, outline)
    if review is None:
        return judged(None, threshold, [], deterministic=deterministic)
    return judged(review.total, threshold, review.problems, review.feedback, deterministic)
