"""The plan stages of the character explainer pipeline: brief, research, cast, script, shotplan (VS-14-004).

One function per stage. Each takes typed inputs and an LLM callable, and returns the typed output of
``video_studio.anim.contracts``. The LLM callable is ``Director.ask`` (``video_studio.director.llm``), so model
routing, the per-job cost cap and usage records are the director's; this module has no LLM client of its own.

Rules every stage follows:

- The model writes a small plan. Code writes every value a model must not own: ``topic``, ``show_id``, ``is_new``,
  ``checked``, ``word_count``, and every frame number, asset and id of the draft episode.
- A reply is checked in code. When it fails, the next attempt gets the previous reply and the full list of
  problems. A stage makes 1 + ``retries`` attempts (``retries.max`` in the pipeline JSON), then raises ``PlanError``
  with the problems in plain language.
- A reply that is not valid JSON for its shape, and a transient provider failure, each use one attempt. A reached
  cost cap and any other final provider error are raised at once.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from typing import Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio.anim.contracts import (
    ACTION_PRIMITIVES,
    DEFAULT_AUDIENCE,
    DEFAULT_LANGUAGE,
    DEFAULT_SHOW_ID,
    EMOTIONS,
    FORMAT,
    RETRIES,
    SHOT_TYPES,
    Brief,
    Canvas,
    Cast,
    Claims,
    DialogueScript,
    Episode,
    Format,
    count_words,
    episode_problems,
    problems_of,
)
from video_studio.director.context import judged
from video_studio.director.llm import CapReached
from video_studio.director.models import Critique
from video_studio.director.prompts import TARGET_WPM, TERSE
from video_studio.illustrate.character import default_sheet
from video_studio.providers.base import ProviderError
from video_studio.research import unresearched_medical

log = logging.getLogger(__name__)
M = TypeVar("M", bound=BaseModel)

PROMPT_VERSION = "anim-plan-1"
STAGES = {
    "brief": "Brief",
    "research": "Fact sheet",
    "cast": "Cast and locations",
    "script": "Dialogue script",
    "shotplan": "Shot plan",
}
LINE_GAP_S = 0.25  # estimated silence after each spoken line
MIN_LINE_S = 0.5
SILENT_SHOT_S = (0.5, 2.0)  # shortest allowed, and the length used when the model gives none
CRITIC_THRESHOLD = 7.5  # the director's script critic threshold
MAX_ID_CHARS = 48  # an asset id is the character or location id plus a suffix; both must fit in 64 characters
LONG_FORMAT_OVER_S = 60
EPISODE_FPS = (24, 25, 30, 60)
_ID = re.compile(r"[a-z][a-z0-9_-]{1,63}")
_LANGUAGE = re.compile(r"[a-z]{2}(-[A-Z]{2})?")


class Ask(Protocol):
    """The shape of ``Director.ask``: one JSON call for a role, validated against ``schema``."""

    def __call__(
        self, step: str, role: str, system: str, user: str, schema: type[M], temperature: float = 0.3
    ) -> M: ...


class PlanError(ProviderError):
    """A plan stage did not produce a valid output. The message is plain language and safe to show."""

    def __init__(self, stage: str, problems: list[str], message: str | None = None, attempts: int = 0) -> None:
        self.stage, self.problems, self.attempts = stage, list(problems), attempts
        if message is None:
            shown = "; ".join(problems[:6]) or "no reason given"
            more = f" (and {len(problems) - 6} more)" if len(problems) > 6 else ""
            message = (
                f"The {STAGES[stage].lower()} stage did not give a valid result after {attempts} attempt(s). "
                f"Problems in the last reply: {shown}{more}"
            )
        super().__init__(message, retryable=False)


# --- what the model returns (loose: code builds the strict contract from it) ---------------------------------------


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore")


class BriefReply(_Reply):
    goal: str
    tone: str
    length_s: int
    key_message: str
    process_steps: list[str]


class ClaimDraft(_Reply):
    id: str
    text: str
    source_url: str


class ResearchReply(_Reply):
    claims: list[ClaimDraft]


class ClaimVerdict(_Reply):
    id: str
    supported: bool
    reason: str = ""


class ClaimVerdicts(_Reply):
    verdicts: list[ClaimVerdict]


class CharacterDraft(_Reply):
    id: str
    name: str
    stands_for: str
    personality: str
    design: str


class LocationDraft(_Reply):
    id: str
    description: str


class CastReply(_Reply):
    characters: list[CharacterDraft]
    locations: list[LocationDraft]


class LineDraft(_Reply):
    line_id: str
    speaker_id: str
    text: str
    emotion: str = "neutral"
    claims: list[str] = Field(default_factory=list)
    stage_direction: str = ""


class SceneDraft(_Reply):
    id: str
    location_id: str
    purpose: str
    lines: list[LineDraft] = Field(default_factory=list)


class ScriptReply(_Reply):
    title: str
    scenes: list[SceneDraft]


class ActionDraft(_Reply):
    actor_id: str
    primitive: str
    line_id: str = ""  # the action lasts as long as this line; empty: as long as the shot
    params: dict[str, bool | int | float | str] = Field(default_factory=dict)


class ShotDraft(_Reply):
    scene_id: str
    line_ids: list[str] = Field(default_factory=list)
    shot_type: str = "medium"
    zoom_start: float = 1.0
    zoom_end: float = 1.0
    characters_present: list[str]
    actions: list[ActionDraft] = Field(default_factory=list)
    story_purpose: str
    hold_s: float = SILENT_SHOT_S[1]  # length of a shot with no line


class ShotPlanReply(_Reply):
    logline: str = ""
    shots: list[ShotDraft]


# --- the attempt loop ---------------------------------------------------------------------------------------------


def _revision(previous: str, problems: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in problems)
    if not previous:
        return f"\n\nYour previous reply was rejected. Reply again and fix every problem:\n{listed}"
    return (
        "\n\nYour previous reply was rejected. Revise it: keep what works and change only what the problems below "
        f"require.\nPrevious reply:\n{previous}\nProblems:\n{listed}"
    )


def _attempt_loop[R: BaseModel, T](
    stage: str,
    llm: Ask,
    role: str,
    system: str,
    user: str,
    reply_model: type[R],
    build: Callable[[R], tuple[T | None, list[str]]],
    retries: int,
    temperature: float,
) -> T:
    """Ask, check, and ask again with the problems, up to 1 + `retries` times. `build` turns a reply into the
    stage output and the list of problems; an empty list means the output is good."""
    attempts = max(0, retries) + 1
    problems: list[str] = []
    previous = ""
    for attempt in range(attempts):
        step = f"anim:{stage}" if attempt == 0 else f"anim:{stage}:retry"
        prompt = user + (_revision(previous, problems) if problems else "")
        try:
            previous = ""  # a call that fails leaves no reply to revise
            reply = llm(step, role, system, prompt, reply_model, temperature=temperature)
            previous = reply.model_dump_json()
            output, problems = build(reply)
        except ValidationError as exc:
            problems = problems_of(exc)
        except ProviderError as exc:
            if not exc.retryable:
                raise
            problems = [str(exc)]
        else:
            if not problems and output is not None:
                return output
        log.info("anim %s attempt %d of %d failed: %s", stage, attempt + 1, attempts, "; ".join(problems)[:600])
    raise PlanError(stage, problems, attempts=attempts)


def _twice(values: list[str]) -> list[str]:
    return sorted({v for v in values if values.count(v) > 1})


def _id_problems(kind: str, ids: list[str]) -> list[str]:
    out = [f"{kind} id {i} is used twice" for i in _twice(ids)]
    out += [f"{kind} id {i} is longer than {MAX_ID_CHARS} characters" for i in ids if len(i) > MAX_ID_CHARS]
    return out


def _range_text(r) -> str:
    return f"between {r.min} and {r.max}"


# --- brief --------------------------------------------------------------------------------------------------------

BRIEF_SYSTEM = (
    "You plan a 2D cartoon in which original characters act out how something works. Read the topic and write the "
    "brief: 'goal' (what the viewer can explain afterwards), 'tone', 'length_s' (whole seconds), 'key_message' (the "
    "one sentence to remember) and 'process_steps': the real-world process in order, 3 to 12 short steps, each one "
    "thing that really happens. No characters and no jokes yet. "
    'Return strict JSON: {"goal": str, "tone": str, "length_s": int, "key_message": str, "process_steps": [str]}. '
    "JSON only."
)


def brief(
    topic: str,
    llm: Ask,
    *,
    audience: str = DEFAULT_AUDIENCE,
    target_duration_s: int = FORMAT.duration_s.target,
    language: str = DEFAULT_LANGUAGE,
    fmt: Format = FORMAT,
    retries: int = RETRIES["brief"],
) -> Brief:
    """Topic -> audience, goal, tone, length and the ordered real-world steps the cartoon acts out.
    Code check: the brief is valid and `length_s` is inside `fmt.duration_s`."""
    topic = topic.strip()
    if len(topic) < 3:
        raise PlanError("brief", [], "The topic must have at least 3 characters.")
    if not fmt.duration_s.holds(target_duration_s):
        raise PlanError(
            "brief",
            [],
            f"The target length must be {_range_text(fmt.duration_s)} seconds for this format; "
            f"{target_duration_s} was given.",
        )
    user = (
        f"Topic: {topic}\nAudience: {audience}\nSpoken language: {language}\n"
        f"Target length: {target_duration_s} seconds (allowed: {_range_text(fmt.duration_s)})."
    )

    def build(reply: BriefReply) -> tuple[Brief | None, list[str]]:
        out = Brief.model_validate({"topic": topic, "audience": audience, **reply.model_dump()})
        if not fmt.duration_s.holds(out.length_s):
            return None, [f"length_s is {out.length_s}; it must be {_range_text(fmt.duration_s)} seconds"]
        return out, []

    return _attempt_loop("brief", llm, "orchestrator", BRIEF_SYSTEM, user, BriefReply, build, retries, 0.3)


# --- research -----------------------------------------------------------------------------------------------------

RESEARCH_SYSTEM = (
    "You collect the facts a short educational cartoon may state. For the brief below, list the facts the script "
    "needs: one checkable statement each, in plain words, with the https URL of a reliable public source that "
    "states it (an encyclopedia, a university, a government or standards body, a textbook publisher). Only facts "
    "you are sure of. No popular myths, no medical advice, no doses. Give each an id: c1, c2, ... Cover every "
    'process step. Return strict JSON: {"claims": [{"id": str, "text": str, "source_url": str}]}. JSON only.'
)
FACT_CHECK_SYSTEM = (
    "You are a strict fact-checker for an educational cartoon. For each numbered claim decide whether it is "
    "accurate as stated. 'supported' is true only when the claim is correct and not overstated; a popular myth, a "
    "half-truth or a claim you cannot confirm is false. Give a short reason for every false one. "
    'Return strict JSON: {"verdicts": [{"id": str, "supported": bool, "reason": str}]} with one entry per claim. '
    "JSON only."
)
MEDICAL_REFUSAL = (
    "This topic is medical ({why}). The cartoon fact sheet cannot check medical claims yet, so nothing was written. "
    "Choose a topic that gives no medical advice."
)


def _brief_block(b: Brief) -> str:
    steps = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(b.process_steps))
    return (
        f"Topic: {b.topic}\nAudience: {b.audience}\nGoal: {b.goal}\nTone: {b.tone}\nLength: {b.length_s} seconds\n"
        f"Key message: {b.key_message}\nProcess steps:\n{steps}"
    )


def research(brief: Brief, llm: Ask, *, retries: int = RETRIES["research"]) -> Claims:
    """Brief -> the fact sheet. Later stages may only state facts from it.

    `checked` is never taken from the writer. After the code checks pass, a second call (the `verify` role) judges
    every claim; a claim is checked only when that call says it is supported. A claim that is not supported fails
    the attempt, so the writer must correct it or remove it. No URL is fetched: `checked` means "a second model
    judged the claim accurate", not "the page was read". A medical topic is refused and not retried."""

    def build(reply: ResearchReply) -> tuple[Claims | None, list[str]]:
        sheet = Claims.model_validate({"claims": [{**c.model_dump(), "checked": False} for c in reply.claims]})
        why = unresearched_medical([brief.topic, brief.key_message, *(c.text for c in sheet.claims)])
        if why:
            raise PlanError("research", [why], MEDICAL_REFUSAL.format(why=why))
        problems = _id_problems("claim", [c.id for c in sheet.claims])
        if problems:
            return None, problems
        listed = "\n".join(f"{c.id}. {c.text} (source: {c.source_url})" for c in sheet.claims)
        verdicts = llm(
            "anim:research:check",
            "verify",
            FACT_CHECK_SYSTEM,
            f"Topic: {brief.topic}\n\n{listed}",
            ClaimVerdicts,
            temperature=0.0,
        )
        by_id = {v.id: v for v in verdicts.verdicts}
        for claim in sheet.claims:
            verdict = by_id.get(claim.id)
            if verdict is None:
                problems.append(f"claim {claim.id} got no verdict from the fact check; state it more plainly")
            elif not verdict.supported:
                reason = verdict.reason.strip() or "no reason given"
                problems.append(
                    f"claim {claim.id} was not confirmed by the fact check ({reason}); correct it or remove it"
                )
        if problems:
            return None, problems
        return Claims(claims=[c.model_copy(update={"checked": True}) for c in sheet.claims]), []

    return _attempt_loop(
        "research", llm, "writer", RESEARCH_SYSTEM, _brief_block(brief), ResearchReply, build, retries, 0.2
    )


# --- cast ---------------------------------------------------------------------------------------------------------

CAST_SYSTEM = (
    "You create the cast of a 2D cartoon that explains a real process. Each character stands for one real thing in "
    "the process (an organ, a part, a molecule, a machine) and has a clear comic personality. Every character and "
    "design must be ORIGINAL: never name or imitate an existing character, show, brand, artist or real person. "
    "'design' is a plain description of a simple flat 2D figure: body shape, colours, face, one or two features. "
    "Also list the few places the story visits. Ids are lowercase words joined by '_' (flapper, tank_top). "
    "Every character speaks, so keep the cast inside the stated size. "
    'Return strict JSON: {"characters": [{"id": str, "name": str, "stands_for": str, "personality": str, '
    '"design": str}], "locations": [{"id": str, "description": str}]}. JSON only.'
)


def _claims_block(claims: Claims) -> str:
    return "\n".join(f"{c.id}: {c.text}" for c in claims.claims)


def cast(
    brief: Brief,
    claims: Claims,
    llm: Ask,
    *,
    show_id: str = DEFAULT_SHOW_ID,
    fmt: Format = FORMAT,
    retries: int = RETRIES["cast"],
    template: str | None = None,
) -> Cast:
    """Brief and fact sheet -> original characters and the places the story visits.

    Code checks: the cast is valid, ids are unique, and the number of characters (all speak) is inside
    `fmt.speaking_roles`. Every character and location is written as `is_new`: the lookup of a show's approved
    cast in the tenant's asset library is not built here (VS-14-007), so nothing is reused. The voice profile id
    is a placeholder (`<id>_voice_tbd`); the voice stage chooses the real profile. The doodle template
    also gets one episode-wide character sheet."""
    if not _ID.fullmatch(show_id):
        raise PlanError(
            "cast",
            [],
            f"The show id {show_id!r} must be lowercase letters, digits, '_' or '-', and start with a letter.",
        )
    roles = fmt.speaking_roles
    user = (
        f"{_brief_block(brief)}\n\nFacts the script may state:\n{_claims_block(claims)}\n\n"
        f"Cast size: {_range_text(roles)} characters; about {roles.target} suits this format."
    )

    def build(reply: CastReply) -> tuple[Cast | None, list[str]]:
        out = Cast.model_validate(
            {
                "show_id": show_id,
                "characters": [
                    {**c.model_dump(), "voice_profile_id": f"{c.id}_voice_tbd", "is_new": True}
                    for c in reply.characters
                ],
                "locations": [{**loc.model_dump(), "is_new": True} for loc in reply.locations],
                **({"doodle_sheet": default_sheet()} if template == "doodle" else {}),
            }
        )
        problems = _id_problems("character", [c.id for c in out.characters])
        problems += _id_problems("location", [loc.id for loc in out.locations])
        if not roles.holds(len(out.characters)):
            problems.append(
                f"the cast has {len(out.characters)} characters; this format needs {_range_text(roles)} speaking roles"
            )
        return (out, []) if not problems else (None, problems)

    return _attempt_loop("cast", llm, "writer", CAST_SYSTEM, user, CastReply, build, retries, 0.7)


# --- script -------------------------------------------------------------------------------------------------------

SCRIPT_RUBRIC = {
    "funny": "the lines are funny in character; the humour comes from who the characters are",
    "clarity": "a curious non-expert follows the real process from the dialogue alone",
    "accurate": "every fact stated matches the fact sheet; nothing is overstated for a joke",
    "voices": "each character sounds different and stays in character",
    "spoken": "short lines a voice actor can say; plain words; no narration read aloud",
    "ending": "the last scene lands the key message",
}
SCRIPT_SYSTEM = (
    "You write the dialogue script of a 2D cartoon in which the characters ARE the parts of a real process and act "
    "it out. Short spoken lines, comic timing, each character in their own voice. The scenes follow the process "
    "steps in order. Rules: only cast members speak (use their ids); every scene happens at one of the listed "
    "locations (use its id); a line that states a fact lists the ids of the claims it rests on in 'claims', and "
    "states nothing the fact sheet does not say; no line is longer than {max_line_words} words; the whole script "
    "has between {min_words} and {max_words} spoken words (aim for {target_words}). 'emotion' is one of: "
    "{emotions}. 'stage_direction' is optional and is never spoken. Ids are lowercase: scenes sc1, sc2, ...; "
    "lines l1, l2, ... numbered through the whole script. "
    'Return strict JSON: {{"title": str, "scenes": [{{"id": str, "location_id": str, "purpose": str, "lines": '
    '[{{"line_id": str, "speaker_id": str, "text": str, "emotion": str, "claims": [str], "stage_direction": str}}]'
    "}}]}}. JSON only."
)
SCRIPT_CRITIC_SYSTEM = (
    "You are a demanding script editor for character-driven educational cartoons. Score the script 0-10 on each "
    "rubric dimension, give a total (0-10, overall judgement), list concrete problems (quote the line id), and "
    "write feedback the writer can act on line by line. Do not ask for facts the fact sheet does not hold. "
    f"{CRITIC_THRESHOLD} = publishable. Rubric: "
    + "; ".join(f"{k}: {v}" for k, v in SCRIPT_RUBRIC.items())
    + '. Return strict JSON: {"scores": {dimension: number}, "total": number, "problems": [str], "feedback": str}. '
    "JSON only." + TERSE
)


def max_line_words(fmt: Format = FORMAT) -> int:
    """The longest line that still fits one shot at the estimated speaking pace."""
    return int((fmt.shots.max_duration_s - LINE_GAP_S) * TARGET_WPM / 60)


def _cast_block(cast: Cast) -> str:
    people = "\n".join(f"{c.id} ({c.name}): stands for {c.stands_for}; {c.personality}" for c in cast.characters)
    places = "\n".join(f"{loc.id}: {loc.description}" for loc in cast.locations)
    return f"Cast:\n{people}\nLocations:\n{places}"


def _script_block(script: DialogueScript) -> str:
    rows = []
    for scene in script.scenes:
        rows.append(f"[{scene.id} at {scene.location_id}] {scene.purpose}")
        for line in scene.lines:
            cites = f" | claims: {','.join(line.claims)}" if line.claims else ""
            rows.append(f"  {line.line_id} {line.speaker_id} ({line.emotion}): {line.text}{cites}")
    return "\n".join(rows)


def script_problems(script: DialogueScript, claims: Claims, cast: Cast, fmt: Format = FORMAT) -> list[str]:
    """Every code check of the script stage, as plain sentences. An empty list means the script may go to the
    critic and then to its gate."""
    problems: list[str] = []
    lines = script.lines()
    words = sum(count_words(line.text) for _, line in lines)
    if script.word_count != words:
        problems.append(f"word_count says {script.word_count}, but the lines have {words} words")
    if not fmt.words.holds(words):
        problems.append(f"the script has {words} spoken words; it must have {_range_text(fmt.words)}")
    if len(script.title) < 3:
        problems.append("the title must have at least 3 characters")
    problems += _id_problems("scene", [scene.id for scene in script.scenes])
    problems += _id_problems("line", [line.line_id for _, line in lines])
    members = {c.id for c in cast.characters}
    places = {loc.id for loc in cast.locations}
    sheet = claims.by_id()
    limit = max_line_words(fmt)
    for scene in script.scenes:
        if scene.location_id not in places:
            problems.append(f"scene {scene.id} is at {scene.location_id}, which is not a location of the cast")
    for _, line in lines:
        if line.speaker_id not in members:
            problems.append(f"line {line.line_id} is spoken by {line.speaker_id}, who is not in the cast")
        for cid in line.claims:
            if cid not in sheet:
                problems.append(f"line {line.line_id} cites claim {cid}, which is not on the fact sheet")
            elif not sheet[cid].checked:
                problems.append(f"line {line.line_id} cites claim {cid}, which was not checked")
        n = count_words(line.text)
        if n > limit:
            problems.append(
                f"line {line.line_id} has {n} words; a line must fit one shot of {fmt.shots.max_duration_s} "
                f"seconds (at most {limit} words)"
            )
    speakers = {line.speaker_id for _, line in lines}
    if not fmt.speaking_roles.holds(len(speakers)):
        problems.append(
            f"{len(speakers)} characters speak; this format needs {_range_text(fmt.speaking_roles)} speaking roles"
        )
    return problems


def _critique(llm: Ask, brief: Brief, claims: Claims, cast: Cast, script: DialogueScript, threshold: float) -> list:
    """The director's critic pattern: a judge scores the script, and a total under the threshold sends its
    problems and feedback back to the writer. A judge that cannot be asked (cost cap) or cannot be read lets the
    script pass on the code checks alone; the script gate after this stage is a person."""
    user = (
        f"{_brief_block(brief)}\n\nFact sheet:\n{_claims_block(claims)}\n\n{_cast_block(cast)}\n\n"
        f"Script (title: {script.title}):\n{_script_block(script)}"
    )
    try:
        critique = llm("anim:script:critic", "judge", SCRIPT_CRITIC_SYSTEM, user, Critique, temperature=0.0)
    except CapReached:
        log.warning("anim script: the cost cap was reached before the critic; code checks only")
        return []
    except (ValidationError, ProviderError) as exc:
        if isinstance(exc, ProviderError) and not exc.retryable:
            raise
        log.warning("anim script: the critic gave no usable reply (%s); code checks only", str(exc)[:200])
        return []
    gate = judged(critique.total, threshold, critique.problems, critique.feedback)
    if gate.passed:
        return []
    return [*gate.problems, *([critique.feedback] if critique.feedback.strip() else [])]


def script(
    brief: Brief,
    claims: Claims,
    cast: Cast,
    llm: Ask,
    *,
    fmt: Format = FORMAT,
    retries: int = RETRIES["script"],
    critic_threshold: float | None = CRITIC_THRESHOLD,
) -> DialogueScript:
    """Brief, fact sheet and cast -> scenes of short spoken lines, one emotion per line.

    Code checks (`script_problems`): word count inside `fmt.words`, every speaker in the cast, speaking roles
    inside `fmt.speaking_roles`, every cited claim on the fact sheet and checked, every scene at a cast location,
    unique ids, and no line too long for one shot. `word_count` is counted by code. A script that passes goes to
    the critic (`critic_threshold=None` turns the critic off). A script that turns medical is refused."""
    system = SCRIPT_SYSTEM.format(
        max_line_words=max_line_words(fmt),
        min_words=fmt.words.min,
        max_words=fmt.words.max,
        target_words=fmt.words.target,
        emotions=", ".join(EMOTIONS),
    )
    user = f"{_brief_block(brief)}\n\nFact sheet:\n{_claims_block(claims)}\n\n{_cast_block(cast)}"

    def build(reply: ScriptReply) -> tuple[DialogueScript | None, list[str]]:
        scenes = []
        for scene in reply.scenes:
            lines = []
            for line in scene.lines:
                row = line.model_dump(exclude={"stage_direction"})
                if line.stage_direction.strip():
                    row["stage_direction"] = line.stage_direction.strip()
                lines.append(row)
            scenes.append({**scene.model_dump(exclude={"lines"}), "lines": lines})
        words = sum(count_words(line.text) for scene in reply.scenes for line in scene.lines)
        out = DialogueScript.model_validate({"title": reply.title.strip(), "word_count": words, "scenes": scenes})
        why = unresearched_medical([out.title, *(line.text for _, line in out.lines())])
        if why:
            raise PlanError("script", [why], MEDICAL_REFUSAL.format(why=why))
        problems = script_problems(out, claims, cast, fmt)
        if not problems and critic_threshold is not None:
            problems = _critique(llm, brief, claims, cast, out, critic_threshold)
        return (out, []) if not problems else (None, problems)

    return _attempt_loop("script", llm, "writer", system, user, ScriptReply, build, retries, 0.7)


# --- shotplan -----------------------------------------------------------------------------------------------------

SHOTPLAN_SYSTEM = (
    "You are the storyboard artist of a 2D cartoon. Break the script into shots. Rules: every script line is in "
    "exactly one shot, in script order ('line_ids'); a shot holds lines of one scene only ('scene_id'); a shot "
    "with no line is a short silent beat ('hold_s' seconds); every speaker of a shot's lines is in "
    "'characters_present' (cast ids); the plan has between {min_shots} and {max_shots} shots (aim for "
    "{target_shots}), so most shots hold one or two lines; no shot is longer than {max_s} seconds. 'shot_type' is "
    "one of: {shot_types}. 'actions' are what characters do, and 'primitive' MUST be one of: {primitives}; nothing "
    "else can be drawn. An action lasts for the line named in its 'line_id', or for the whole shot when 'line_id' "
    "is empty. Do not list 'talk' for a speaker: it is added for every line. Write no frame numbers. "
    'Return strict JSON: {{"logline": str, "shots": [{{"scene_id": str, "line_ids": [str], "shot_type": str, '
    '"zoom_start": number, "zoom_end": number, "characters_present": [str], "actions": [{{"actor_id": str, '
    '"primitive": str, "line_id": str}}], "story_purpose": str, "hold_s": number}}]}}. JSON only.'
)
DRAFT_RIGHTS = {"basis": "original", "record_id": "draft_not_recorded", "human_checked": False}


def line_frames(text: str, fps: int) -> int:
    """Estimated frames a voice needs for `text`. The timing stage replaces every estimate with a measurement."""
    seconds = max(MIN_LINE_S, count_words(text) * 60 / TARGET_WPM)
    return math.ceil(seconds * fps)


def episode_id_for(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    return f"ep_{slug or 'untitled'}"[:64].rstrip("_")


def build_episode(
    reply: ShotPlanReply,
    script: DialogueScript,
    cast: Cast,
    canvas: Canvas,
    fps: int,
    *,
    language: str = DEFAULT_LANGUAGE,
    episode_id: str | None = None,
    show_bible_version: str = "unversioned",
    fmt: Format = FORMAT,
) -> tuple[Episode | None, list[str]]:
    """The draft episode for a shot plan, and every problem of the plan. Code writes all ids, assets and frames:
    a line lasts its estimated speaking time plus a short gap, a shot lasts as long as its lines, and shots follow
    each other with no gap. Raises ValidationError when the result is not a valid episode."""
    problems: list[str] = []
    scenes = {scene.id: scene for scene in script.scenes}
    line_of = {line.line_id: (scene, line) for scene, line in script.lines()}
    members = {c.id for c in cast.characters}
    order = [line.line_id for _, line in script.lines()]
    planned = [lid for shot in reply.shots for lid in shot.line_ids]
    problems += [f"line {lid} is not in the script" for lid in sorted(set(planned) - set(order))]
    problems += [f"line {lid} is in more than one shot" for lid in _twice(planned)]
    problems += [f"line {lid} of the script is in no shot" for lid in order if lid not in planned]
    if not problems and planned != order:
        problems.append("the shots must use the script lines in script order")
    count = fmt.shots.count
    if not count.holds(len(reply.shots)):
        problems.append(f"the plan has {len(reply.shots)} shots; it must have {_range_text(count)}")
    gap = round(LINE_GAP_S * fps)
    max_frames = fmt.shots.max_duration_s * fps
    shots, cursor = [], 0
    for index, draft in enumerate(reply.shots, start=1):
        sid = f"shot_{index:02d}"
        scene = scenes.get(draft.scene_id)
        if scene is None:
            problems.append(f"{sid}: scene {draft.scene_id} is not in the script")
            continue
        present = list(dict.fromkeys(draft.characters_present))
        problems += [f"{sid}: {c} is not in the cast" for c in present if c not in members]
        if draft.shot_type not in SHOT_TYPES:
            problems.append(f"{sid}: shot_type {draft.shot_type!r} is not one of {', '.join(SHOT_TYPES)}")
        dialogue, spans, at = [], {}, cursor
        for lid in draft.line_ids:
            if lid not in line_of:
                continue  # reported above
            owner, line = line_of[lid]
            if owner.id != draft.scene_id:
                problems.append(f"{sid}: line {lid} belongs to scene {owner.id}, not {draft.scene_id}")
            if line.speaker_id not in present:
                problems.append(f"{sid}: {line.speaker_id} speaks line {lid} but is not in characters_present")
            frames = line_frames(line.text, fps)
            spans[lid] = (at, frames)
            dialogue.append(
                {
                    "line_id": lid,
                    "speaker_id": line.speaker_id,
                    "text": line.text,
                    "start_frame": at,
                    "duration_frames": frames,
                    "emotion": line.emotion,
                    "audio_ref": None,
                }
            )
            at += frames + gap
        if dialogue:
            duration = at - cursor
        else:
            if not SILENT_SHOT_S[0] <= draft.hold_s <= fmt.shots.max_duration_s:
                problems.append(
                    f"{sid}: hold_s is {draft.hold_s:g}; a shot with no line lasts between {SILENT_SHOT_S[0]:g} and "
                    f"{fmt.shots.max_duration_s} seconds"
                )
            duration = max(1, round(draft.hold_s * fps))
        if duration > max_frames:
            problems.append(
                f"{sid} lasts {duration / fps:.1f} seconds; no shot may be longer than "
                f"{fmt.shots.max_duration_s} seconds, so split it"
            )
        actions = []
        for action in draft.actions:
            if action.primitive not in ACTION_PRIMITIVES:
                problems.append(
                    f"{sid}: action {action.primitive!r} of {action.actor_id} is not on the action list "
                    f"({', '.join(ACTION_PRIMITIVES)})"
                )
                continue
            if action.actor_id not in present:
                problems.append(f"{sid}: {action.actor_id} acts ({action.primitive}) but is not in characters_present")
            if action.line_id and action.line_id not in spans:
                problems.append(f"{sid}: action {action.primitive} names line {action.line_id}, which is not in it")
                continue
            start, frames = spans[action.line_id] if action.line_id else (cursor, duration)
            row = {
                "actor_id": action.actor_id,
                "primitive": action.primitive,
                "start_frame": start,
                "duration_frames": frames,
            }
            if action.params:
                row["params"] = dict(action.params)
            actions.append(row)
        for row in dialogue:
            start, frames = spans[row["line_id"]]
            talking = any(
                a["primitive"] == "talk"
                and a["actor_id"] == row["speaker_id"]
                and a["start_frame"] <= start
                and start + frames <= a["start_frame"] + a["duration_frames"]
                for a in actions
            )
            if not talking:
                actions.append(
                    {
                        "actor_id": row["speaker_id"],
                        "primitive": "talk",
                        "start_frame": start,
                        "duration_frames": frames,
                    }
                )
        shots.append(
            {
                "shot_id": sid,
                "start_frame": cursor,
                "duration_frames": duration,
                "background_asset_id": f"{scene.location_id}_bg",
                "camera": {
                    "shot_type": draft.shot_type,
                    "zoom_start": float(draft.zoom_start),
                    "zoom_end": float(draft.zoom_end),
                },
                "characters_present": present,
                "actions": actions,
                "dialogue": dialogue,
                "sounds": [],
                "story_purpose": draft.story_purpose,
            }
        )
        cursor += duration
    if problems:
        return None, problems
    show = cast.show_id
    assets = [
        {
            "id": f"{c.id}_rig",
            "kind": "rig",
            "storage_ref": f"asset://{show}/{c.id}_rig/draft",
            "content_hash_sha256": None,
            "rights": DRAFT_RIGHTS,
        }
        for c in cast.characters
    ] + [
        {
            "id": f"{loc.id}_bg",
            "kind": "background",
            "storage_ref": f"asset://{show}/{loc.id}_bg/draft",
            "content_hash_sha256": None,
            "rights": DRAFT_RIGHTS,
        }
        for loc in cast.locations
    ]
    doc = {
        "schema_version": "1.0.0",
        "show_id": show,
        "episode_id": episode_id or episode_id_for(script.title),
        "version": 1,
        "status": "draft",
        "format": "long" if cursor / fps > LONG_FORMAT_OVER_S else "short",
        "title": script.title,
        "language": language,
        "fps": fps,
        "canvas": canvas.model_dump(),
        "duration_frames": cursor,
        "show_bible_version": show_bible_version,
        "assets": assets,
        "characters": [
            {
                "id": c.id,
                "name": c.name,
                "rig_asset_id": f"{c.id}_rig",
                "voice_profile_id": c.voice_profile_id,
                "description": c.design,
            }
            for c in cast.characters
        ],
        "shots": shots,
        "publication": {
            "description": "",
            "audience": "review_required",
            "disclosure_review": "pending",
            "human_release_approved": False,
        },
    }
    if len(reply.logline.strip()) >= 10:
        doc["logline"] = reply.logline.strip()[:1000]
    episode = Episode.model_validate(doc)
    problems = episode_problems(episode)
    return (episode, []) if not problems else (None, problems)


def shotplan_input_problems(script: DialogueScript, cast: Cast) -> list[str]:
    """What is wrong with the script for this cast that no shot plan can repair: the model plans shots, it does not
    rewrite the script. Found before any call, so no attempt is spent on it."""
    members = {c.id for c in cast.characters}
    places = {loc.id for loc in cast.locations}
    lines = script.lines()
    out = [
        f"line {line.line_id} is spoken by {line.speaker_id}, who is not in the cast"
        for _, line in lines
        if line.speaker_id not in members
    ]
    out += [
        f"scene {scene.id} is at {scene.location_id}, which is not a location of the cast"
        for scene in script.scenes
        if scene.location_id not in places
    ]
    out += _id_problems("line", [line.line_id for _, line in lines])
    out += _id_problems("scene", [scene.id for scene in script.scenes])
    if len(script.title) < 3:
        out.append("the title must have at least 3 characters")
    if not lines:
        out.append("the script has no lines")
    return out


def shotplan(
    script: DialogueScript,
    cast: Cast,
    llm: Ask,
    *,
    canvas: Canvas = FORMAT.canvas,
    fps: int = FORMAT.fps,
    language: str = DEFAULT_LANGUAGE,
    episode_id: str | None = None,
    fmt: Format = FORMAT,
    retries: int = RETRIES["shotplan"],
) -> Episode:
    """Script and cast -> a draft episode: background, characters present, camera and actions per shot, with
    estimated frames.

    Code checks: every script line in exactly one shot and in order, shot count inside `fmt.shots.count`, no shot
    longer than `fmt.shots.max_duration_s`, only action primitives of the episode schema (an unknown one fails the
    attempt; it is never dropped), every actor and speaker present in the shot, and the episode's own reference
    and timeline rules (`episode_problems`). The result is a valid draft `Episode`."""
    if not _LANGUAGE.fullmatch(language):
        raise PlanError("shotplan", [], f"The language {language!r} must look like 'en' or 'en-US'.")
    if fps not in EPISODE_FPS:
        raise PlanError("shotplan", [], f"The frame rate must be one of {', '.join(map(str, EPISODE_FPS))}.")
    mismatch = shotplan_input_problems(script, cast)
    if mismatch:
        raise PlanError(
            "shotplan",
            mismatch,
            "The script and the cast do not fit together, so no shot plan was made: "
            + "; ".join(mismatch[:6])
            + ". Run the script stage again for this cast.",
        )
    system = SHOTPLAN_SYSTEM.format(
        min_shots=fmt.shots.count.min,
        max_shots=fmt.shots.count.max,
        target_shots=fmt.shots.count.target,
        max_s=fmt.shots.max_duration_s,
        shot_types=", ".join(SHOT_TYPES),
        primitives=", ".join(ACTION_PRIMITIVES),
    )
    seconds = "\n".join(
        f"{line.line_id}: about {line_frames(line.text, fps) / fps + LINE_GAP_S:.1f} s" for _, line in script.lines()
    )
    user = (
        f"{_cast_block(cast)}\n\nScript (title: {script.title}):\n{_script_block(script)}\n\n"
        f"Estimated length of each line:\n{seconds}"
    )

    def build(reply: ShotPlanReply) -> tuple[Episode | None, list[str]]:
        return build_episode(reply, script, cast, canvas, fps, language=language, episode_id=episode_id, fmt=fmt)

    return _attempt_loop("shotplan", llm, "writer", system, user, ShotPlanReply, build, retries, 0.3)
