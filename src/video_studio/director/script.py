"""Writing stages: script (from the outline and fact sheet) -> script critic -> verifier.

The three run as one retry group: a failed critic or verifier sends its feedback back to the script writer.
"""

import json
import re
from difflib import SequenceMatcher

from video_studio.director import prompts
from video_studio.director.context import Ctx, checked, judged, revision
from video_studio.director.duration import DEFAULT_MAX_S
from video_studio.director.llm import CapReached
from video_studio.director.models import (
    AnglePlan,
    Brief,
    Critique,
    DirectorScript,
    FactCheck,
    GateResult,
    Line,
    Outline,
    Verification,
)
from video_studio.director.pacing import extended_script_prompt, shot_budget_problems
from video_studio.director.plan import fact_block
from video_studio.director.speech import pronounce
from video_studio.providers.base import ProviderError

MAX_LINE_WORDS = 22
WORD_TOLERANCE = 0.15
CODE = re.compile(r"\b[A-Z]{2,}[-‑][A-Za-z0-9]+\b")
# What a TTS voice reads wrong: slashes, letter-number codes (BPC-157, GHK-Cu), unit abbreviations after numbers.
UNSPEAKABLE = re.compile(
    r"/|\b[A-Z]{2,}[-‑][A-Za-z0-9]+\b|\b\d+(?:\.\d+)?\s?(?:ng|mg|mcg|µg|ml|mL|kg|mm|cm|nm|IU)\b|[&@#]"
)


def target_words(seconds: float) -> int:
    return round(seconds * prompts.TARGET_WPM / 60)


def outline_block(outline: Outline) -> str:
    return "\n".join(
        f"{b.id} [{b.role}] {b.duration_s}s, about {target_words(b.duration_s)} words: {b.purpose}"
        for b in outline.beats
    )


def script_block(script: DirectorScript) -> str:
    rows = []
    for i, line in enumerate(script.lines):
        say = f" | say: {line.say}" if line.say.strip() else ""
        claims = f" | claims: {','.join(line.claims)}" if line.claims else ""
        rows.append(f"{i}. [{line.beat}] {line.text}{say}{claims}")
    return "\n".join(rows)


def unresearched_backstop(ctx: Ctx, texts: list[str]) -> None:
    """Research ran and judged the topic non-medical, so nothing was fact-checked: a medical script (or shot text)
    must not ship. Same check and message as the one-shot pipeline; with research off there is nothing to back up."""
    if ctx.sheet is not None or ctx.deps.researcher is None:
        return
    from video_studio.research import unresearched_medical

    why = unresearched_medical([t for t in texts if t])
    if why:
        raise ProviderError(
            f"This video turned out to be about a medical subject ({why}), but its topic did not look "
            "medical, so it was not fact-checked. Name the substance or condition in the topic.",
            retryable=False,
        )


def script_texts(ctx: Ctx, script: DirectorScript) -> list[str]:
    """Everything of a script that is spoken, shown or published: title, hook overlay, each line and its `say`."""
    plan = ctx.artifacts.get("angle")
    hook = [plan.hook.text, plan.hook.on_screen] if isinstance(plan, AnglePlan) else []
    return [script.title, *hook, *(t for line in script.lines for t in (line.text, line.say))]


def cited_numbers(ctx: Ctx, claims: list[str]) -> set[str]:
    """Numbers the given claims allow on screen (see research.rules.claim_numbers)."""
    from video_studio.research.rules import claim_numbers

    claim_map = ctx.sheet.claim_map() if ctx.sheet is not None else {}
    return set().union(set(), *(claim_numbers(claim_map[c][0]) for c in claims if c in claim_map))


def shown_text_problems(ctx: Ctx, where: str, text: str, claims: list[str]) -> list[str]:
    """Fact-check rules for text a researched video shows or publishes without speaking it (title, overlays): the
    content rules, and no number that is not in the claims the text stands for. Empty when not researched."""
    if ctx.sheet is None or not text.strip():
        return []
    from video_studio.research.rules import text_violations

    return [v.describe() for v in text_violations(where, text, cited_numbers(ctx, claims))]


def title_problems(ctx: Ctx, script: DirectorScript) -> list[str]:
    return shown_text_problems(ctx, "title", script.title, [c for line in script.lines for c in line.claims])


# --- script ----------------------------------------------------------------------------------------------------


def run_script(ctx: Ctx, feedback: str) -> DirectorScript:
    brief: Brief = ctx.artifacts["brief"]  # type: ignore[assignment]
    plan: AnglePlan = ctx.artifacts["angle"]  # type: ignore[assignment]
    outline: Outline = ctx.artifacts["outline"]  # type: ignore[assignment]
    system = prompts.SCRIPT
    if brief.length_s > DEFAULT_MAX_S:
        system = extended_script_prompt(system)
    system += prompts.SCRIPT_RESEARCH_RULES if ctx.sheet is not None else ""
    user = (
        f"Topic: {ctx.topic}\nAudience: {brief.audience}\nTone: {brief.tone}\nKey message: {brief.key_message}\n"
        f"Angle: {plan.angle.angle}\nChosen hook: {plan.hook.text}\n"
        f"Total budget: about {target_words(outline.total_s)} spoken words.\nOutline:\n{outline_block(outline)}"
        f"{fact_block(ctx)}"
    )
    if feedback:
        user += revision(ctx, "script", feedback, "script")
    step = "script" if not feedback else "script:rewrite"
    draft = ctx.director.ask(step, "writer", system, user, DirectorScript, temperature=0.6)
    unresearched_backstop(ctx, script_texts(ctx, draft))
    return DirectorScript(title=draft.title, lines=[part for line in draft.lines for part in split_line(line)])


# Where a long line can be cut, best first: a clause break ("two, yet it"), then any punctuation, then a conjunction.
_BREAKS = (
    re.compile(r"(?<=[,;:—])\s+(?=(?:yet|but|so|and|because|while|which|although)\s)", re.I),
    re.compile(r"(?<=[;:—.])\s+|(?<=,)\s+"),
    re.compile(r"\s+(?=(?:and|but|so|yet|because|while|which)\s)", re.I),
)


def split_line(line: Line) -> list[Line]:
    """A line over MAX_LINE_WORDS becomes two at the break (punctuation or conjunction) nearest its middle; both
    halves keep the beat and the claims. Writers kept over-long lines through revisions; this is mechanical."""
    words = line.text.split()
    if len(words) <= MAX_LINE_WORDS or line.say.strip():
        return [line]
    middle = len(line.text) // 2
    # A cut must leave at least a third of the line on each side, or it does not help.
    usable = [
        [m.start() for m in pattern.finditer(line.text) if len(line.text) / 3 <= m.start() <= 2 * len(line.text) / 3]
        for pattern in _BREAKS
    ]
    cuts = next((c for c in usable if c), [])
    if not cuts:
        return [line]
    cut = min(cuts, key=lambda c: abs(c - middle))
    head, tail = line.text[:cut].strip(), line.text[cut:].strip()
    if not head or not tail:
        return [line]
    tail = tail[0].upper() + tail[1:]
    return [line.model_copy(update={"text": head}), line.model_copy(update={"text": tail})]


def spoken_problems(script: DirectorScript) -> list[str]:
    return [
        f"line {i} would be mispronounced ({m.group(0)!r}); put a spelled-out version in 'say'"
        for i, line in enumerate(script.lines)
        if (m := UNSPEAKABLE.search(line.spoken))
    ]


def extended_pacing_problems(ctx: Ctx, script: DirectorScript) -> list[str]:
    brief = ctx.artifacts.get("brief")
    if isinstance(brief, Brief) and brief.length_s > DEFAULT_MAX_S:
        return shot_budget_problems([len(line.spoken.split()) for line in script.lines])
    return []


def script_problems(ctx: Ctx, script: DirectorScript) -> list[str]:
    outline: Outline = ctx.artifacts["outline"]  # type: ignore[assignment]
    order = [b.id for b in outline.beats]
    problems = []
    seen = [line.beat for line in script.lines]
    unknown = sorted({b for b in seen if b not in order})
    if unknown:
        problems.append(f"lines refer to beats that are not in the outline: {unknown}")
    missing = [b for b in order if b not in seen]
    if missing:
        problems.append(f"beats without a line: {missing}")
    idx = [order.index(b) for b in seen if b in order]
    if idx != sorted(idx):
        problems.append("lines must follow the outline's beat order")
    target = target_words(outline.total_s)
    if abs(script.words - target) > WORD_TOLERANCE * target:
        codes = sorted({m.group(0) for line in script.lines for m in CODE.finditer(line.text)})
        hint = (
            f" (codes are counted as spoken: {', '.join(f'{c} = {len(pronounce(c).split())} words' for c in codes)})"
            if codes
            else ""
        )
        problems.append(f"script has {script.words} spoken words; the budget is {target} ±{WORD_TOLERANCE:.0%}{hint}")
    for i, line in enumerate(script.lines):
        n = len(line.text.split())
        if n > MAX_LINE_WORDS:
            problems.append(f"line {i} has {n} words; at most {MAX_LINE_WORDS}")
        low = line.spoken.lower()
        problems += [f"line {i} uses filler {f!r}" for f in prompts.FILLER if f in low]
    problems += spoken_problems(script)
    problems += extended_pacing_problems(ctx, script)
    if ctx.sheet is not None:
        from video_studio.research.rules import SENTENCE_RULES, check_script

        attributions = {c.id: ctx.sheet.claim_attribution(c.id) for c in ctx.sheet.claims}
        violations = check_script(
            [(line.text, line.claims) for line in script.lines],
            ctx.sheet.claim_map(),
            ctx.sheet.required_claims(),
            domain=ctx.sheet.domain,
            claim_attributions=attributions,
        )
        problems += [v.describe() for v in violations]
        problems += title_problems(ctx, script)
        if ctx.sheet.domain == "medical":
            for i, line in enumerate(script.lines):
                if line.say.strip():
                    problems += [
                        f"line {i} 'say' breaks {name}" for name, p in SENTENCE_RULES.items() if p.search(line.say)
                    ]
    return problems


def gate_script(ctx: Ctx, script: DirectorScript) -> GateResult:
    return checked(script_problems(ctx, script))


# --- critic ----------------------------------------------------------------------------------------------------


def run_critic(ctx: Ctx, feedback: str, script: DirectorScript | None = None, step: str = "critic") -> Critique | None:
    if ctx.director.degraded:
        return None
    script = script or ctx.artifacts["script"]  # type: ignore[assignment]
    plan: AnglePlan = ctx.artifacts["angle"]  # type: ignore[assignment]
    outline: Outline = ctx.artifacts["outline"]  # type: ignore[assignment]
    user = (
        f"Topic: {ctx.topic}\nChosen hook: {plan.hook.text}\nOutline:\n{outline_block(outline)}\n\n"
        f"Script (title: {script.title}):\n{script_block(script)}"
    )
    system = prompts.CRITIC + (prompts.CRITIC_HEALTH if ctx.sheet is not None else "")
    return ctx.director.ask(step, "judge", system, user, Critique, temperature=0.0)


def gate_critic(ctx: Ctx, critique: Critique | None) -> GateResult:
    threshold = ctx.director.config.threshold("critic", 7.5)
    if critique is None:
        return judged(None, threshold, [])
    return judged(critique.total, threshold, critique.problems, critique.feedback)


# --- verifier (PR #70 for health topics; a knowledge fact-check otherwise) --------------------------------------


_WORD = re.compile(r"[A-Za-z0-9][\w'‑-]*")
_NEGATION = {"no", "not", "never", "none", "without", "nothing", "cannot", "can't", "don't", "doesn't", "isn't"}
SAY_WORDS_PER_NAME = 6  # "BPC-157" -> "B P C one fifty-seven"


def _is_name(word: str) -> bool:
    """A code, acronym or substance name a voice may need spelled out: BPC-157, GHK-Cu, mRNA, FDA, Ozempic."""
    from video_studio.research.factsheet import SUBSTANCE

    letters = re.search(r"[A-Za-z]", word)
    return bool(letters and (re.search(r"\d", word) or re.search(r"[A-Z]", word[1:]) or SUBSTANCE.fullmatch(word)))


def pronunciation_only(text: str, say: str) -> bool:
    """True when `say` differs from `text` only in how names are spelled ("GHK-Cu" -> "G H K copper"): every
    other word is the same, in order, and no number or negation is added. The fact-checker only reads `text`."""
    a, b = _WORD.findall(text), _WORD.findall(say)
    ops = SequenceMatcher(a=[w.lower() for w in a], b=[w.lower() for w in b], autojunk=False).get_opcodes()
    for op, i1, i2, j1, j2 in ops:
        if op == "equal":
            continue
        said = b[j1:j2]
        if op != "replace" or not all(_is_name(w) for w in a[i1:i2]):
            return False
        if any(re.search(r"\d", w) or w.lower() in _NEGATION for w in said):
            return False
        if len(said) > SAY_WORDS_PER_NAME * (i2 - i1):
            return False
    return True


def _verify_research(ctx: Ctx, script: DirectorScript) -> Verification:
    from video_studio.research.script import GroundedScript, GroundedSentence, apply_verdicts, verify

    sheet = ctx.sheet
    assert sheet is not None
    if not ctx.director.can_afford("verify"):
        raise CapReached("the per-job cost cap was reached before the medical fact-check; nothing ships unchecked")
    grounded = GroundedScript(
        title=script.title, sentences=[GroundedSentence(text=line.text, claims=line.claims) for line in script.lines]
    )
    verdicts = verify(grounded, sheet, ctx.director.chat, ctx.director.config.models["verify"], ctx.director.budget)
    _, rows = apply_verdicts(grounded, verdicts)
    lines = []
    for line, row in zip(script.lines, rows, strict=True):
        if row["action"] == "kept":
            # The verifier checked `text`; a `say` that says something else would be narrated unchecked.
            if line.say.strip() and not pronunciation_only(line.text, line.say):
                row["say_dropped"] = line.say
                line = line.model_copy(update={"say": ""})
            lines.append(line)
        elif row["action"] == "rewritten":
            text = _relabel(row["final_text"], line.claims, sheet)
            lines.append(Line(beat=line.beat, text=text, claims=line.claims))
    coverage = round(len(lines) / len(script.lines), 3)
    final = DirectorScript(title=script.title, lines=lines or script.lines[:1])
    return Verification(method="research", rows=rows, coverage=coverage, script=final)


def _relabel(text: str, claims: list[str], sheet) -> str:
    """A fact-checker rewrite can drop "in animals"; restore it the way PR #70 labels its claims."""
    from video_studio.research.factsheet import _label_preclinical
    from video_studio.research.sources import PRECLINICAL

    levels = [sheet.claim_map()[c][1] for c in claims if c in sheet.claim_map()]
    if not levels or not all(level in PRECLINICAL for level in levels):
        return text
    return _label_preclinical(text, "animal" if "animal" in levels else "in_vitro")


def _verify_general(ctx: Ctx, script: DirectorScript) -> Verification:
    if ctx.director.degraded:
        return Verification(method="skipped", script=script)
    numbered = "\n".join(f"{i}. {line.text}" for i, line in enumerate(script.lines))
    out = ctx.director.ask(
        "verify:facts", "judge", prompts.FACTCHECK, f"Topic: {ctx.topic}\n\n{numbered}", FactCheck, temperature=0.0
    )
    by_index = {v.index: v for v in out.lines}
    rows, lines = [], []
    for i, line in enumerate(script.lines):
        v = by_index.get(i)
        verdict = v.verdict if v else "ok"
        action, final = "kept", line.text
        if verdict == "imprecise" and v and v.rewrite and v.rewrite.strip():
            action, final = "rewritten", v.rewrite.strip()
        elif verdict != "ok":
            action, final = "flagged", line.text
        rows.append(
            {
                "text": line.text,
                "verdict": verdict,
                "reason": v.reason if v else "",
                "action": action,
                "final_text": final,
            }
        )
        lines.append(line if action != "rewritten" else Line(beat=line.beat, text=final, claims=line.claims))
    return Verification(method="factcheck", rows=rows, script=DirectorScript(title=script.title, lines=lines))


def run_verify(ctx: Ctx, feedback: str) -> Verification:
    script: DirectorScript = ctx.artifacts["script"]  # type: ignore[assignment]
    if ctx.sheet is not None:
        return _verify_research(ctx, script)
    v = _verify_general(ctx, script)
    unresearched_backstop(ctx, script_texts(ctx, v.script))  # a fact-check rewrite is new text too
    return v


def gate_verify(ctx: Ctx, v: Verification) -> GateResult:
    problems, removed, rule_problems = [], [], []
    if v.method == "research":
        from video_studio.research.rules import check_script

        min_cov = ctx.settings.research_min_coverage
        if v.coverage < min_cov:
            problems.append(f"only {v.coverage:.0%} of lines were supported by the fact sheet; need {min_cov:.0%}")
        removed = [
            f"removed by fact-checker: {r['text']!r} ({r['reason']})" for r in v.rows if r["action"] == "removed"
        ]
        attributions = {c.id: ctx.sheet.claim_attribution(c.id) for c in ctx.sheet.claims}
        violations = check_script(
            [(line.text, line.claims) for line in v.script.lines],
            ctx.sheet.claim_map(),
            ctx.sheet.required_claims(),
            domain=ctx.sheet.domain,
            claim_attributions=attributions,
        )
        problems += [x.describe() for x in violations]
        problems += title_problems(ctx, v.script)
        rule_problems = list(problems)
    elif v.method == "factcheck":
        problems += [f"false statement: {r['text']!r} ({r['reason']})" for r in v.rows if r["action"] == "flagged"]
    outline: Outline = ctx.artifacts["outline"]  # type: ignore[assignment]
    kept_beats = {line.beat for line in v.script.lines}
    for b in (outline.beats[0], outline.beats[-1]):
        if b.id not in kept_beats:
            problems.append(f"the {b.role} beat {b.id} lost all its lines in fact-checking")
    problems += spoken_problems(v.script)  # a fact-checker rewrite may reintroduce an unspeakable code
    problems += extended_pacing_problems(ctx, v.script)
    changed = [r for r in v.rows if r["action"] in ("rewritten", "removed")]
    if not problems and changed and ctx.director.can_afford("judge"):
        # The critic approved the script before the corrections; a corrected number can break the hook's promise
        # ("$100 a month" -> "$200"). It judges the script as it ships, and the writer gets the corrections.
        review = run_critic(ctx, "", v.script, step="critic:after-verify")
        threshold = ctx.director.config.threshold("critic", 7.5)
        if review is not None and review.total < threshold:
            fixes = [
                f"fact-checker {r['action']}: {r['text']!r} -> {r['final_text']!r} ({r['reason']})" for r in changed
            ]
            problems += [f"after the fact-check corrections the script scores {review.total:.1f} (< {threshold})"]
            problems += review.problems[:4] + fixes + ([review.feedback] if review.feedback else [])
    # Removed lines alone do not fail the gate (coverage does); when it fails, the writer learns why each went.
    gate = checked(problems + removed if problems else [])
    gate.degraded = v.method == "skipped"
    if v.method == "research":
        write_verification(ctx, v, rule_problems, gate.passed)
    return gate


def write_verification(ctx: Ctx, v: Verification, violations: list[str], passed: bool) -> None:
    """<job>/verification.json in the one-shot pipeline's shape (research.script.guarded_script plus usage), so a
    researched video has the same audit trail whichever pipeline made it. Each verify attempt is appended."""
    path = ctx.job_dir / "verification.json"
    prior = json.loads(path.read_text()).get("attempts", []) if path.exists() else []
    attempt = {
        "attempt": len(prior) + 1,
        "title": v.script.title,
        "sentences": v.rows,
        "coverage": v.coverage,
        "violations": violations,
    }
    final = {
        "title": v.script.title,
        "sentences": [{"text": line.text, "claims": line.claims} for line in v.script.lines],
        "search_terms": [],
    }
    data = {
        "passed": passed,
        "min_coverage": ctx.settings.research_min_coverage,
        "attempts": [*prior, attempt],
        "final": final if passed else None,
        "usage": ctx.director.budget.report(),
        "pipeline": "director",
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)
