"""Reference-style chapter outline and structure rubric for researched scripts (VS-15-004).

Evaluates whether a researched script follows the reference outline's chapter structure and places a
named psychological/scientific effect or study in every chapter where the reference uses one —
checked by a structured rubric (deterministic attribution/placement checks + temperature-0 rubric
judge), never by counting words.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from video_studio.intel.format_profile import FormatProfile
from video_studio.research.factsheet import FactSheet
from video_studio.research.llm import Budget, OpenRouterChat

if TYPE_CHECKING:
    from video_studio.research.script import GroundedScript

ChapterRole = Literal[
    "hook",
    "setup",
    "mechanism",
    "evidence",
    "study",
    "contrast",
    "application",
    "payoff",
    "close",
]

_STUDY_BEAT_HINT = re.compile(
    r"\b(stud(?:y|ies)|experiment|effect|bias|phenomenon|theory|research|finding|evidence|trial|paper|classic|"
    r"psycholog\w*|scientist|researcher|named)\b",
    re.I,
)
_GENERIC_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "about",
        "study",
        "studies",
        "effect",
        "effects",
        "theory",
        "analysis",
        "review",
        "research",
        "experiment",
        "experiments",
        "journal",
        "psychology",
        "science",
    }
)


class OutlineChapter(BaseModel):
    """One chapter in a reference-style video outline."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    title: str = Field(min_length=1, max_length=160)
    role: ChapterRole = "evidence"
    purpose: str = Field(min_length=3, max_length=400)
    expects_named_effect_or_study: bool = False
    reference_notes: str = Field(default="", max_length=400)


class ReferenceOutline(BaseModel):
    """Reference-style chapter structure derived from a reference video or FormatProfile."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=200)
    hook_pattern: str = Field(default="", max_length=240)
    tone_voice_notes: str = Field(default="", max_length=240)
    chapters: list[OutlineChapter] = Field(min_length=1, max_length=24)

    @classmethod
    def from_format_profile(
        cls,
        profile: FormatProfile,
        *,
        title: str = "",
        study_chapters: Sequence[int] | None = None,
    ) -> ReferenceOutline:
        """Convert a PR #335 `FormatProfile` into a `ReferenceOutline`.

        Chapters where the reference beat invokes a study, experiment, named effect, or empirical
        evidence (or indices listed in `study_chapters`) are marked `expects_named_effect_or_study=True`.
        """
        explicit = set(study_chapters) if study_chapters is not None else None
        total = len(profile.section_beats)
        chapters: list[OutlineChapter] = []
        for idx, beat in enumerate(profile.section_beats):
            if idx == 0:
                role: ChapterRole = "hook"
            elif idx == total - 1:
                role = "close"
            elif _STUDY_BEAT_HINT.search(beat.beat):
                role = "study"
            else:
                role = "mechanism"
            expects = (idx in explicit) if explicit is not None else bool(_STUDY_BEAT_HINT.search(beat.beat))
            chapters.append(
                OutlineChapter(
                    id=f"ch{idx + 1}",
                    title=beat.beat[:120],
                    role=role,
                    purpose=beat.beat,
                    expects_named_effect_or_study=expects,
                    reference_notes=f"Reference runtime share: {beat.runtime_pct:.0f}%.",
                )
            )
        return cls(
            title=title,
            hook_pattern=profile.hook_pattern,
            tone_voice_notes=profile.tone_voice_notes,
            chapters=chapters,
        )

    def prompt_block(self) -> str:
        """Render the outline for the script writer and rubric judge."""
        lines: list[str] = []
        if self.hook_pattern:
            lines.append(f"Reference hook pattern: {self.hook_pattern}")
        if self.tone_voice_notes:
            lines.append(f"Reference tone/voice: {self.tone_voice_notes}")
        for ch in self.chapters:
            req = " [REQUIRES named effect or study from fact sheet]" if ch.expects_named_effect_or_study else ""
            note = f" (note: {ch.reference_notes})" if ch.reference_notes else ""
            lines.append(f"- {ch.id} [{ch.role}] {ch.title}: {ch.purpose}{req}{note}")
        return "\n".join(lines)


class RubricChapterAssessment(BaseModel):
    chapter_id: str
    present: bool
    follows_outline_purpose: bool
    expects_named_effect_or_study: bool = False
    has_named_effect_or_study: bool
    named_effects_or_studies: list[str] = Field(default_factory=list)
    attribution_complete: bool = True
    score: float = Field(ge=0, le=10)
    note: str = ""


class _JudgeOutput(BaseModel):
    dimensions: dict[str, float]
    overall_score: float = Field(ge=0, le=10)
    chapters: list[RubricChapterAssessment]
    problems: list[str] = Field(default_factory=list, max_length=30)
    feedback: str = ""


class StructureRubricResult(BaseModel):
    passed: bool
    overall_score: float = Field(ge=0, le=10)
    threshold: float = Field(ge=0, le=10)
    dimensions: dict[str, float] = Field(default_factory=dict)
    chapters: list[RubricChapterAssessment] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    feedback: str = ""
    judge_used: bool = False


RUBRIC_DIMENSIONS: dict[str, str] = {
    "chapter_progression": "script follows the reference outline chapters in order and fulfills each chapter's purpose",
    "named_study_placement": (
        "every chapter where the reference uses a named effect or study actually grounds that chapter in a named "
        "effect or study from the fact sheet"
    ),
    "attribution_fidelity": (
        "study name, author surname(s), and year appear accurately whenever the cited source gives them"
    ),
    "reference_style_alignment": (
        "hook pattern, explanatory cadence, and structural turns match the reference outline without word counts"
    ),
}

STRUCTURE_RUBRIC_PROMPT = (
    "You are a structure rubric evaluator for researched educational scripts. Judge ONLY by structural and "
    "substantive rubric criteria — NEVER by counting words. You receive a reference chapter outline (noting "
    "which chapters require a named effect or study), the fact sheet (with study, author, year, and named effect "
    "metadata), and the candidate chaptered script. Score each dimension 0-10: "
    + "; ".join(f"{k}: {v}" for k, v in RUBRIC_DIMENSIONS.items())
    + ". For EVERY chapter in the outline, report whether it is present, whether it fulfills its outline purpose, "
    "whether it includes a named effect or study from the fact sheet (`has_named_effect_or_study` and "
    "`named_effects_or_studies`), whether source author/year attribution is complete, a 0-10 score, and a terse "
    'note. Return strict JSON: {"dimensions": {"chapter_progression": number, "named_study_placement": number, '
    '"attribution_fidelity": number, "reference_style_alignment": number}, "overall_score": number, '
    '"chapters": [{"chapter_id": str, "present": bool, "follows_outline_purpose": bool, '
    '"expects_named_effect_or_study": bool, "has_named_effect_or_study": bool, '
    '"named_effects_or_studies": [str], "attribution_complete": bool, "score": number, "note": str}], '
    '"problems": [str], "feedback": str}. JSON only.'
)


def _significant_tokens(label: str) -> list[str]:
    """Extract distinguishing content words from a study or effect label."""
    tokens = re.findall(r"[A-Za-z][A-Za-z'-]{2,}", label.lower())
    return [t for t in tokens if t not in _GENERIC_STOPWORDS]


def _mentions_label(text: str, label: str) -> bool:
    """True if `text` names `label` directly or matches its distinctive content tokens."""
    low = text.lower()
    cleaned = " ".join(label.lower().split())
    if cleaned and cleaned in low:
        return True
    sig = _significant_tokens(label)
    if not sig:
        return False
    hits = sum(1 for tok in sig if re.search(rf"\b{re.escape(tok)}\b", low))
    needed = 1 if len(sig) <= 2 else max(2, (len(sig) + 1) // 2)
    return hits >= needed


def _mentions_author(text: str, author: str | None, surnames: Sequence[str]) -> bool:
    low = text.lower()
    candidates = [s.lower() for s in surnames if len(s) >= 2]
    if author:
        for tok in re.findall(r"[A-Za-z][A-Za-z'-]{1,}", author):
            t = tok.lower()
            if t not in {"et", "al", "and"} and t not in candidates:
                candidates.append(t)
    if not candidates:
        return True
    return any(re.search(rf"\b{re.escape(cand)}\b", low) for cand in candidates)


def _group_sentences_by_chapter(script: GroundedScript) -> dict[str, list[tuple[str, list[str]]]]:
    grouped: dict[str, list[tuple[str, list[str]]]] = {}
    for s in script.sentences:
        key = (s.chapter or "").strip()
        grouped.setdefault(key, []).append((s.text, list(s.claims)))
    return grouped


def check_outline_rubric_deterministic(
    script: GroundedScript,
    outline: ReferenceOutline,
    sheet: FactSheet,
) -> tuple[list[str], dict[str, RubricChapterAssessment]]:
    """Deterministic structural rubric checks over chapter order, named study/effect placement, and attribution.

    Never checks word counts.
    """
    problems: list[str] = []
    chapter_order = [ch.id for ch in outline.chapters]
    seen_order: list[str] = []
    for s in script.sentences:
        cid = (s.chapter or "").strip()
        if not cid:
            problems.append(f"sentence {s.text!r} is missing a chapter id from the reference outline")
            continue
        if cid not in chapter_order:
            problems.append(f"sentence references unknown chapter {cid!r} not in outline ({', '.join(chapter_order)})")
            continue
        if not seen_order or seen_order[-1] != cid:
            seen_order.append(cid)

    # Verify chapters follow the outline order (non-decreasing outline index).
    indices = [chapter_order.index(cid) for cid in seen_order if cid in chapter_order]
    if indices != sorted(indices):
        problems.append("script chapters do not follow the reference outline order")

    grouped = _group_sentences_by_chapter(script)
    assessments: dict[str, RubricChapterAssessment] = {}
    for ch in outline.chapters:
        rows = grouped.get(ch.id, [])
        present = bool(rows)
        chapter_text = " ".join(text for text, _ in rows)
        chapter_claims = list(dict.fromkeys(cid for _, cids in rows for cid in cids))
        named_found: list[str] = []
        attribution_ok = True
        ch_notes: list[str] = []

        if not present:
            problems.append(f"chapter {ch.id} ({ch.title}) is missing from the script")
            assessments[ch.id] = RubricChapterAssessment(
                chapter_id=ch.id,
                present=False,
                follows_outline_purpose=False,
                expects_named_effect_or_study=ch.expects_named_effect_or_study,
                has_named_effect_or_study=False,
                named_effects_or_studies=[],
                attribution_complete=False,
                score=0.0,
                note="chapter missing",
            )
            continue

        for cid in chapter_claims:
            attr = sheet.claim_attribution(cid)
            effect = attr["effect"]
            study = attr["study"]
            author = attr["author"]
            year = attr["year"]
            surnames = attr["authors"]
            if isinstance(effect, str) and effect and _mentions_label(chapter_text, effect):
                if effect not in named_found:
                    named_found.append(effect)
            if isinstance(study, str) and study and _mentions_label(chapter_text, study):
                if study not in named_found:
                    named_found.append(study)
            if isinstance(author, str) and author and _mentions_author(chapter_text, author, surnames):  # type: ignore[arg-type]
                if not named_found:
                    label = f"{author} ({year})" if year else author
                    if label not in named_found:
                        named_found.append(label)
            if sheet.domain == "general":
                if author and not _mentions_author(chapter_text, str(author), surnames):  # type: ignore[arg-type]
                    attribution_ok = False
                    problems.append(
                        f"chapter {ch.id}: claim {cid} cites author {author!r} from the source, "
                        "but the chapter does not name the author"
                    )
                    ch_notes.append(f"missing author {author}")
                if year is not None and str(year) not in chapter_text:
                    attribution_ok = False
                    problems.append(
                        f"chapter {ch.id}: claim {cid} is from {year} in the source, "
                        "but the chapter does not state the year"
                    )
                    ch_notes.append(f"missing year {year}")

        has_named = bool(named_found)
        if ch.expects_named_effect_or_study and not has_named:
            problems.append(
                f"chapter {ch.id} ({ch.title}) must include a named effect or study from the fact sheet "
                "to match the reference outline"
            )
            ch_notes.append("missing required named effect or study")

        ch_score = 10.0
        if ch.expects_named_effect_or_study and not has_named:
            ch_score = min(ch_score, 3.0)
        if not attribution_ok:
            ch_score = min(ch_score, 5.0)

        assessments[ch.id] = RubricChapterAssessment(
            chapter_id=ch.id,
            present=True,
            follows_outline_purpose=True,
            expects_named_effect_or_study=ch.expects_named_effect_or_study,
            has_named_effect_or_study=has_named,
            named_effects_or_studies=named_found,
            attribution_complete=attribution_ok,
            score=ch_score,
            note="; ".join(ch_notes) if ch_notes else "ok",
        )
    return problems, assessments


def _rubric_user_prompt(topic: str, script: GroundedScript, outline: ReferenceOutline, sheet: FactSheet) -> str:
    grouped = _group_sentences_by_chapter(script)
    script_lines: list[str] = [f"Title: {script.title}"]
    for ch in outline.chapters:
        rows = grouped.get(ch.id, [])
        script_lines.append(f"\nChapter {ch.id} ({ch.title}):")
        if not rows:
            script_lines.append("  (missing)")
        else:
            for text, cids in rows:
                c_label = f" [claims: {', '.join(cids)}]" if cids else " [framing]"
                script_lines.append(f"  - {text}{c_label}")
    extra_ch = [k for k in grouped if k and k not in {ch.id for ch in outline.chapters}]
    for k in extra_ch:
        script_lines.append(f"\nUnexpected chapter {k}:")
        for text, cids in grouped[k]:
            script_lines.append(f"  - {text} [claims: {', '.join(cids)}]")
    return (
        f"Topic: {topic}\n\n"
        f"Reference Outline:\n{outline.prompt_block()}\n\n"
        f"Fact Sheet:\n{sheet.formatted_claims_block()}\n\n"
        f"Candidate Script:\n" + "\n".join(script_lines)
    )


def evaluate_structure_rubric(
    topic: str,
    script: GroundedScript,
    outline: ReferenceOutline,
    sheet: FactSheet,
    chat: OpenRouterChat | None = None,
    model: str | None = None,
    budget: Budget | None = None,
    *,
    threshold: float = 7.0,
) -> StructureRubricResult:
    """Evaluate a researched script against a reference outline using deterministic + judge rubric checks.

    Never counts words. When `chat`, `model`, and `budget` are supplied, invokes the temperature-0
    rubric judge and merges its chapter/dimension assessments with deterministic attribution and
    named-study placement checks.
    """
    det_problems, det_assessments = check_outline_rubric_deterministic(script, outline, sheet)
    if chat is None or not model or budget is None:
        chapters = [det_assessments[ch.id] for ch in outline.chapters]
        avg = round(sum(c.score for c in chapters) / len(chapters), 2) if chapters else 0.0
        dims = {
            "chapter_progression": 10.0 if all(c.present for c in chapters) else 4.0,
            "named_study_placement": (
                10.0 if all(c.has_named_effect_or_study for c in chapters if c.expects_named_effect_or_study) else 3.0
            ),
            "attribution_fidelity": 10.0 if all(c.attribution_complete for c in chapters) else 4.0,
            "reference_style_alignment": avg,
        }
        return StructureRubricResult(
            passed=not det_problems and avg >= threshold,
            overall_score=avg,
            threshold=threshold,
            dimensions=dims,
            chapters=chapters,
            problems=det_problems,
            feedback="; ".join(det_problems) if det_problems else "",
            judge_used=False,
        )

    out = chat.structured(
        "rubric",
        model,
        STRUCTURE_RUBRIC_PROMPT,
        _rubric_user_prompt(topic, script, outline, sheet),
        _JudgeOutput,
        budget,
        temperature=0.0,
    )
    by_id = {c.chapter_id: c for c in out.chapters}
    merged_chapters: list[RubricChapterAssessment] = []
    problems = list(det_problems)
    for ch in outline.chapters:
        det = det_assessments[ch.id]
        judged = by_id.get(ch.id)
        if judged is None:
            problems.append(f"rubric judge omitted assessment for chapter {ch.id}")
            merged_chapters.append(det)
            continue
        has_named = det.has_named_effect_or_study and judged.has_named_effect_or_study
        attr_ok = det.attribution_complete and judged.attribution_complete
        if ch.expects_named_effect_or_study and not judged.has_named_effect_or_study:
            msg = f"rubric: chapter {ch.id} ({ch.title}) lacks a named effect or study ({judged.note or 'missing'})"
            if msg not in problems:
                problems.append(msg)
        if not judged.follows_outline_purpose:
            problems.append(
                f"rubric: chapter {ch.id} ({ch.title}) does not fulfill its outline purpose ({judged.note})"
            )
        if not judged.attribution_complete:
            problems.append(f"rubric: chapter {ch.id} ({ch.title}) has incomplete study/author/year attribution")
        names = list(dict.fromkeys([*judged.named_effects_or_studies, *det.named_effects_or_studies]))
        merged_chapters.append(
            RubricChapterAssessment(
                chapter_id=ch.id,
                present=det.present and judged.present,
                follows_outline_purpose=det.present and judged.follows_outline_purpose,
                expects_named_effect_or_study=ch.expects_named_effect_or_study,
                has_named_effect_or_study=has_named,
                named_effects_or_studies=names,
                attribution_complete=attr_ok,
                score=min(det.score, judged.score),
                note=judged.note or det.note,
            )
        )
    for prob in out.problems:
        if prob and prob not in problems:
            problems.append(prob)
    if out.overall_score < threshold:
        problems.append(f"structure rubric score {out.overall_score:.1f} is below threshold {threshold:.1f}")
    passed = not problems and out.overall_score >= threshold
    return StructureRubricResult(
        passed=passed,
        overall_score=round(out.overall_score, 2),
        threshold=threshold,
        dimensions={k: round(float(v), 2) for k, v in out.dimensions.items()},
        chapters=merged_chapters,
        problems=problems,
        feedback=out.feedback or ("; ".join(problems) if problems else ""),
        judge_used=True,
    )
