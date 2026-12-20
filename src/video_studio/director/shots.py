"""Shot list stage: per script line, shots with a visual intent, source, query/prompt, camera move and on-screen
text, all under one style bible. Estimated shot lengths keep the picture changing every 1.2-5 s."""

import re

from video_studio.director import generated_images, prompts
from video_studio.director.context import Ctx, checked, judged, revision
from video_studio.director.duration import DEFAULT_MAX_S
from video_studio.director.models import Brief, Critique, DirectorScript, GateResult, Shot, ShotList, Verification
from video_studio.director.pacing import (
    MAX_SHOT_S,
    MIN_SHOT_S,
    SPOKEN_WPS,
    extended_shots_prompt,
    shot_budget_problems,
    shot_budget_text,
)
from video_studio.providers.base import ProviderError
from video_studio.style_bible import director_prompt_block, parse_style_bible

MEDICAL_FORBIDDEN = re.compile(r"\b(needles?|syringes?|inject\w*|pills?|capsules?|vials?|tablets?)\b", re.I)
# "no needles, not pill-shaped" asks for their absence: negated phrases are dropped before the check.
NEGATED = re.compile(r"\b(?:no|not|without|avoid|never|nothing like)\b[^,.;|]*", re.I)


def shows_medical_items(text: str) -> bool:
    return bool(MEDICAL_FORBIDDEN.search(NEGATED.sub(" ", text)))


def final_script(ctx: Ctx) -> DirectorScript:
    v: Verification = ctx.artifacts["verify"]  # type: ignore[assignment]
    return v.script


def line_seconds(text: str) -> float:
    return max(len(text.split()) / SPOKEN_WPS, 1.0)


def run_shots(ctx: Ctx, feedback: str) -> ShotList:
    script = final_script(ctx)
    brief: Brief = ctx.artifacts["brief"]  # type: ignore[assignment]
    extended = brief.length_s > DEFAULT_MAX_S
    counts = [len(line.spoken.split()) for line in script.lines] if extended else []
    if extended and (problems := shot_budget_problems(counts)):
        raise ProviderError("; ".join(problems), retryable=False)
    spoken_time = extended or generated_images.required(ctx)
    lines = "\n".join(
        f"{i}. [{line.beat}] ({line_seconds(line.spoken if spoken_time else line.text):.1f}s) "
        f"{line.spoken if generated_images.required(ctx) else line.text}"
        for i, line in enumerate(script.lines)
    )
    from video_studio.director.media import ai_available

    limit = ctx.settings.director_max_ai_shots
    ai = (
        f"available, at most {limit} ai_image shots"
        if ai_available(ctx) and limit
        else "NOT available: use stock_video or stock_photo only"
    )
    if generated_images.required(ctx):
        ai = f"required for every shot. Give each ai_image a scene-specific prompt. At most {limit} shots."
    user = (
        f"Topic: {ctx.topic}\nTone: {brief.tone}\nTemplate look: {ctx.template.name} - {ctx.template.description}\n"
        f"AI images: {ai}\n"
        + ("Health topic: no needles, syringes, injections, pills, vials or dosing imagery.\n" if ctx.sheet else "")
        + (f"{bible_block}\n" if (bible_block := director_prompt_block(getattr(ctx, "style_bible", None))) else "")
        + f"Script lines (index, beat, estimated seconds, text):\n{lines}"
    )
    system = prompts.SHOTS
    if extended:
        system = extended_shots_prompt(system)
        user += "\n" + shot_budget_text(counts)
    if feedback:
        user += revision(ctx, "shots", feedback, "shot list")
    shots = ctx.director.ask("shots", "writer", system, user, ShotList, temperature=0.5)
    # Beat ids follow the line a shot illustrates; ids are renumbered so they are unique and in order.
    fixed = []
    for i, s in enumerate(shots.shots):
        line = min(max(s.line, 0), len(script.lines) - 1)
        # Stock search wants a few words; a long query is trimmed rather than sent back for a rewrite.
        query = " ".join((s.query.strip() or s.intent).split()[:5])
        subject = s.subject.strip() or " ".join(query.split()[:1])
        fixed.append(
            s.model_copy(
                update={
                    "id": f"s{i + 1}",
                    "line": line,
                    "beat": script.lines[line].beat,
                    "query": query,
                    "subject": subject,
                    **(
                        {"source": "ai_image", "prompt": s.prompt or s.intent} if generated_images.required(ctx) else {}
                    ),
                }
            )
        )
    from video_studio.director.script import unresearched_backstop

    # Queries and prompts become pictures and overlays become on-screen text: they are checked like the script.
    unresearched_backstop(ctx, [t for s in fixed for t in (s.query, s.prompt, s.on_screen)])
    resolved_style = shots.style
    active_bible = getattr(ctx, "style_bible", None)
    if active_bible:
        cfg = parse_style_bible(active_bible)
        resolved_style = shots.style.model_copy(
            update={
                "look": cfg.look,
                "palette": cfg.palette,
                "lighting": cfg.lighting,
                "lens": cfg.lens,
                "avoid": list(dict.fromkeys([*cfg.avoid, *shots.style.avoid]))[:30],
            }
        )
    return ShotList(style=resolved_style, shots=fixed)


def shot_seconds(shots: list[Shot], script: DirectorScript, *, use_spoken: bool = False) -> dict[str, float]:
    out = {}
    for i, line in enumerate(script.lines):
        mine = [s for s in shots if s.line == i]
        total_w = sum(s.weight for s in mine) or 1.0
        for s in mine:
            out[s.id] = round(line_seconds(line.spoken if use_spoken else line.text) * s.weight / total_w, 2)
    return out


def shot_problems(ctx: Ctx, shots: ShotList) -> list[str]:
    script = final_script(ctx)
    problems = []
    covered = {s.line for s in shots.shots}
    missing = [i for i in range(len(script.lines)) if i not in covered]
    if missing:
        problems.append(f"lines without a shot: {missing}")
    lines = [s.line for s in shots.shots]
    if lines != sorted(lines):
        problems.append("shots must follow the script order")
    brief = ctx.artifacts.get("brief")
    extended = isinstance(brief, Brief) and brief.length_s > DEFAULT_MAX_S
    secs = shot_seconds(shots.shots, script, use_spoken=extended)
    for s in shots.shots:
        d = secs.get(s.id, 0)
        if d > MAX_SHOT_S:
            problems.append(f"{s.id} would last {d:.1f}s; split line {s.line} into more shots (max {MAX_SHOT_S}s)")
        elif d < MIN_SHOT_S:
            problems.append(f"{s.id} would last {d:.1f}s; merge it (min {MIN_SHOT_S}s)")
        n = len(s.query.split())
        if not 1 <= n <= 6:
            problems.append(f"{s.id} query {s.query!r} must be 1-6 words")
        if s.source == "ai_image" and len(s.prompt.split()) < 5:
            problems.append(f"{s.id} is an AI image without a real prompt")
        if len(s.on_screen.split()) > 4:
            problems.append(f"{s.id} on-screen text {s.on_screen!r} is longer than 4 words")
        if ctx.sheet is not None:
            from video_studio.director.script import shown_text_problems

            problems += shown_text_problems(ctx, f"{s.id} on-screen text", s.on_screen, script.lines[s.line].claims)
        if ctx.sheet is not None and (shows_medical_items(s.query) or shows_medical_items(s.prompt)):
            problems.append(f"{s.id} shows needles, injections or pills, which health videos must not")
    n_ai = sum(s.source == "ai_image" for s in shots.shots)
    if n_ai > ctx.settings.director_max_ai_shots:
        problems.append(f"{n_ai} ai_image shots; at most {ctx.settings.director_max_ai_shots}")
    for a, b in zip(shots.shots, shots.shots[1:], strict=False):
        if a.query.strip().lower() == b.query.strip().lower():
            problems.append(f"{a.id} and {b.id} use the same query; adjacent shots must differ")
    return problems


def gate_shots(ctx: Ctx, shots: ShotList) -> GateResult:
    deterministic = shot_problems(ctx, shots)
    threshold = ctx.director.config.threshold("shots", 7.0)
    if deterministic:
        return checked(deterministic)
    if ctx.director.degraded:
        return judged(None, threshold, [])
    script = final_script(ctx)
    listing = "\n".join(
        f"{s.id} (line {s.line}: {script.lines[s.line].text!r}) [{s.source}] intent: {s.intent} | query: {s.query}"
        + (f" | prompt: {s.prompt}" if s.prompt else "")
        + (f" | overlay: {s.on_screen}" if s.on_screen else "")
        for s in shots.shots
    )
    review = ctx.director.ask(
        "shots:judge",
        "judge",
        prompts.SHOTS_JUDGE,
        f"Topic: {ctx.topic}\nStyle bible: {shots.style.model_dump_json()}\nShots:\n{listing}",
        Critique,
        temperature=0.0,
    )
    return judged(review.total, threshold, review.problems, review.feedback)
