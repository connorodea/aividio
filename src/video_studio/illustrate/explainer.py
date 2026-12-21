"""Illustrated-explainer 16:9 template, beat planner, plan checks, and character consistency (VS-15-002).

Core capabilities built on the existing ``illustrate``, ``intel.profile``, ``align``, and ``timeline``
modules (no new renderer):

- **Reference-profile beat planner** (``plan_beats``): converts a chaptered script outline into beats
  whose shot counts and lengths follow a measured VS-15-001 ``ReferenceProfile`` distribution
  (median, p10, p90, wpm, cuts/min) rather than hardcoded pace constants.
- **Long-form shot vocabulary**: ``wide``, ``closeup``, ``walk``, ``skyline``, ``crowd``, ``table``,
  ``map``, ``chart``, ``counter``, ``icon_grid``, ``numbered_list``, ``versus``, ``title_card``,
  ``polaroid``, plus optional ``year_stamp`` and ``lower_third`` overlays.
- **Cue words**: mid-shot events anchored to a spoken word (``at``) in that shot's narration and
  resolved against measured word timestamps (``resolve_cues``).
- **Pre-render plan check** (``validate_plan``): verifies every script sentence is covered exactly once,
  every cue word is found in its shot's sentences (and in measured word times when provided), no shot
  is shorter than 6 frames, and shots outside the profile's min/max bounds are flagged for merge/split.
- **Character lock & vision consistency**: binds one episode ``CharacterSheet`` (from ``anim cast``)
  into every beat prompt and verifies cross-beat visual consistency against a threshold calibrated on
  reference frames (``calibrate_character_threshold``, ``verify_character_consistency``).
- **Non-destructive audio chapter cards**: chapter cards either overlay the opening picture window
  (matching narration length within 150 ms) or shift picture/audio offsets without editing the voice.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, get_args

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from video_studio.align import Word
from video_studio.illustrate.character import CharacterSheet, SameCharacterScorer, default_sheet
from video_studio.illustrate.style_profile import (
    LANDSCAPE_CANVAS,
    StyleProfile,
    default_style_profile,
)
from video_studio.intel.profile import ReferenceProfile
from video_studio.timeline import Motion

TEMPLATE_ID = "illustrated-explainer"
MIN_SHOT_FRAMES = 6
DEFAULT_FPS = 24
DEFAULT_FALLBACK_WPM = 150.0
REHOOK_MIN_S = 60.0
REHOOK_MAX_S = 90.0
DEFAULT_SPLIT_THRESHOLD_S = 10.0
DEFAULT_MERGE_THRESHOLD_S = 1.5

ShotKind = Literal[
    "wide",
    "closeup",
    "walk",
    "skyline",
    "crowd",
    "table",
    "map",
    "chart",
    "counter",
    "icon_grid",
    "numbered_list",
    "versus",
    "title_card",
    "polaroid",
]
SHOT_KINDS: tuple[str, ...] = get_args(ShotKind)

CueKind = Literal[
    "year_stamp",
    "icon_pop",
    "counter_tick",
    "highlight",
    "lower_third",
    "badge",
]
CUE_KINDS: tuple[str, ...] = get_args(CueKind)

ChapterCardMode = Literal["overlay", "shift"]

_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?")
_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")
_NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?(?:\s*%|\s*(?:million|billion|thousand|percent|x|times))?\b", re.IGNORECASE)
_VERSUS_RE = re.compile(r"\b(?:versus|vs\.?|compared to|instead of|rather than|on the other hand)\b", re.IGNORECASE)
_MAP_RE = re.compile(
    r"\b(?:map|route|journey|across|coast|ocean|border|travel|city|country|miles|kilometers|km)\b", re.IGNORECASE
)
_CHART_RE = re.compile(
    r"\b(?:chart|graph|growth|surge|drop|decline|increase|doubled|tripled|curve|trend|rate)\b", re.IGNORECASE
)
_TABLE_RE = re.compile(
    r"\b(?:study|paper|report|document|contract|ledger|file|record|memo|researchers)\b", re.IGNORECASE
)
_LIST_RE = re.compile(r"\b(?:first|second|third|three|four|steps|reasons|rules|pillars|stages)\b", re.IGNORECASE)
_SKYLINE_RE = re.compile(r"\b(?:city|cities|skyline|empire|horizon|world|nation|industry|market)\b", re.IGNORECASE)
_CROWD_RE = re.compile(r"\b(?:crowd|millions|everyone|people|society|audience|public|voters|workers)\b", re.IGNORECASE)
_WALK_RE = re.compile(r"\b(?:walk|step|path|move forward|journey|along the way|progress)\b", re.IGNORECASE)
_BIG_CLAIM_RE = re.compile(
    r"(?:!|\?|\b(?:never|always|every|changed everything|breakthrough|"
    r"secret|surprising|most people|truth|impossible)\b)",
    re.IGNORECASE,
)

BeatId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
ChapterId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]


def normalize_word(word: str) -> str:
    """Normalize a spoken word token for deterministic cue matching."""
    tokens = _WORD_RE.findall(word.lower())
    return tokens[0] if tokens else re.sub(r"[^a-z0-9]", "", word.lower())


def tokenize_words(text: str) -> list[str]:
    """Return normalized word tokens from ``text`` in spoken order."""
    return [tok.lower() for tok in _WORD_RE.findall(text)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ChapterInput(_StrictModel):
    """One chapter of a script outline supplied to the beat planner."""

    chapter_id: ChapterId
    title: str = Field(min_length=1, max_length=120)
    sentences: tuple[str, ...] = Field(min_length=1)
    year_stamp: str | None = Field(default=None, max_length=24)
    lower_third: str | None = Field(default=None, max_length=80)

    @field_validator("sentences")
    @classmethod
    def _non_empty_sentences(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(" ".join(s.split()) for s in values)
        if any(not s for s in cleaned):
            raise ValueError("chapter sentences must be non-empty")
        return cleaned


class CueEvent(_StrictModel):
    """A mid-shot visual event triggered when a specific word in the shot's narration is spoken."""

    at: str = Field(min_length=1, max_length=64, description="Spoken word in this shot's sentences")
    occurrence: int = Field(default=1, ge=1, le=50)
    kind: CueKind = "icon_pop"
    label: str = Field(default="", max_length=80)
    value: str | None = Field(default=None, max_length=40)
    icon: str | None = Field(default=None, max_length=40)
    at_ms: int | None = Field(default=None, ge=0)
    at_frame: int | None = Field(default=None, ge=0)


class ChapterMarker(_StrictModel):
    """A chapter boundary recorded in both the plan and output ``metadata.json``."""

    chapter_id: ChapterId
    title: str = Field(min_length=1, max_length=120)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    beat_ids: tuple[BeatId, ...] = Field(min_length=1)


class ExplainerBeat(_StrictModel):
    """One planned illustration beat in a 16:9 illustrated-explainer episode."""

    beat_id: BeatId
    chapter_id: ChapterId
    chapter_title: str = Field(min_length=1, max_length=120)
    index: int = Field(ge=0)
    sentence_indices: tuple[int, ...] = Field(
        default=(),
        description="Global 0-based sentence indices covered by this beat (empty only for silent shift chapter cards)",
    )
    sentences: tuple[str, ...] = Field(default=())
    shot_kind: ShotKind
    motion: Motion
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    frames: int = Field(ge=1)
    silent_card: bool = False
    rehook: bool = False
    background_color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    accent_color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    character_head: str = Field(default="head-neutral", min_length=1)
    character_body: str = Field(default="body-stand", min_length=1)
    character_shirt_fill: str = Field(default="#e0857a", pattern=r"^#[0-9a-fA-F]{6}$")
    year_stamp: str | None = Field(default=None, max_length=24)
    lower_third: str | None = Field(default=None, max_length=80)
    icon_grid: tuple[str, ...] = Field(default=(), max_length=9)
    list_items: tuple[str, ...] = Field(default=(), max_length=6)
    counter_value: str | None = Field(default=None, max_length=40)
    counter_label: str | None = Field(default=None, max_length=60)
    versus_left: str | None = Field(default=None, max_length=48)
    versus_right: str | None = Field(default=None, max_length=48)
    cues: tuple[CueEvent, ...] = Field(default=())
    image_prompt: str = Field(min_length=1, max_length=2000)
    character_reference_id: str = Field(min_length=1, max_length=120)


class PaceTargets(_StrictModel):
    """Pace and shot-length targets derived from a measured ``ReferenceProfile`` (VS-15-001)."""

    source: Literal["reference_profile", "reference_profile_no_captions"]
    target_wpm: float = Field(gt=0)
    median_shot_s: float = Field(gt=0)
    min_shot_s: float = Field(gt=0)
    max_shot_s: float = Field(gt=0)
    cuts_per_min: float = Field(ge=0)
    rehook_interval_s: float = Field(ge=REHOOK_MIN_S, le=REHOOK_MAX_S)


class ExplainerPlan(_StrictModel):
    """Complete pre-render beat plan for one 16:9 illustrated-explainer episode."""

    schema_version: Literal["illustrated-explainer/1"] = "illustrated-explainer/1"
    template_id: Literal["illustrated-explainer"] = TEMPLATE_ID
    title: str = Field(min_length=1, max_length=160)
    canvas: tuple[int, int] = LANDSCAPE_CANVAS
    fps: int = Field(default=DEFAULT_FPS, ge=1, le=60)
    chapter_card_mode: ChapterCardMode = "overlay"
    chapter_card_ms: int = Field(default=1500, ge=0, le=6000)
    style_profile: StyleProfile
    character_sheet: CharacterSheet
    pace: PaceTargets
    script_sentences: tuple[str, ...] = Field(min_length=1)
    chapters: tuple[ChapterMarker, ...] = Field(min_length=1)
    beats: tuple[ExplainerBeat, ...] = Field(min_length=1)
    narration_duration_ms: int = Field(gt=0)
    total_duration_ms: int = Field(gt=0)


class PlanCheckIssue(_StrictModel):
    severity: Literal["error", "warning"]
    code: str = Field(min_length=1, max_length=64)
    beat_id: str | None = None
    message: str = Field(min_length=1, max_length=400)


class PlanCheckReport(_StrictModel):
    passed: bool
    errors: tuple[PlanCheckIssue, ...] = ()
    warnings: tuple[PlanCheckIssue, ...] = ()
    beat_count: int = Field(ge=0)
    sentence_count: int = Field(ge=0)
    covered_sentence_count: int = Field(ge=0)
    cue_count: int = Field(ge=0)
    resolved_cue_count: int = Field(ge=0)
    min_beat_ms: int = Field(ge=0)
    max_beat_ms: int = Field(ge=0)
    median_beat_ms: int = Field(ge=0)


class CharacterConsistencyResult(_StrictModel):
    passed: bool
    skipped: bool = False
    threshold: float = Field(ge=0.0, le=1.0)
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    scores: dict[str, float] = Field(default_factory=dict)
    failed_beats: tuple[str, ...] = ()
    reference_frame: str = ""


class CharacterConsistencyError(ValueError):
    """Raised when rendered beat frames fail the calibrated same-character consistency check."""

    def __init__(self, result: CharacterConsistencyResult) -> None:
        self.result = result
        failed = ", ".join(result.failed_beats) or "unknown"
        super().__init__(
            f"character consistency check failed: beats [{failed}] scored below calibrated threshold "
            f"{result.threshold:.3f} (min={result.min_score})"
        )


def derive_pace_targets(profile: ReferenceProfile, *, fallback_wpm: float = DEFAULT_FALLBACK_WPM) -> PaceTargets:
    """Derive beat-planner pace targets strictly from a VS-15-001 ``ReferenceProfile``."""
    if profile.duration_s <= 0:
        raise ValueError("reference profile duration_s must be positive")
    dist = profile.shot_lengths
    median_s = max(0.5, float(dist.median))
    # Bounds follow the measured p10/p90 distribution; guard against degenerate 1-shot references.
    p10_s = float(dist.p10) if dist.p10 > 0 else median_s * 0.5
    p90_s = float(dist.p90) if dist.p90 >= median_s else median_s * 2.0
    min_shot_s = max(0.5, min(p10_s, median_s))
    max_shot_s = max(median_s, p90_s)
    if profile.wpm is not None and profile.wpm > 0:
        target_wpm = float(profile.wpm)
        source: Literal["reference_profile", "reference_profile_no_captions"] = "reference_profile"
    else:
        target_wpm = float(fallback_wpm)
        source = "reference_profile_no_captions"
    # Re-hook cadence stays within the editorial 60-90 s band, modulated by reference pace.
    cuts_pm = max(0.0, float(profile.cuts_per_min))
    rehook_s = REHOOK_MIN_S if cuts_pm >= 14.0 else (REHOOK_MAX_S if cuts_pm <= 6.0 else 75.0)
    return PaceTargets(
        source=source,
        target_wpm=round(target_wpm, 3),
        median_shot_s=round(median_s, 3),
        min_shot_s=round(min_shot_s, 3),
        max_shot_s=round(max_shot_s, 3),
        cuts_per_min=round(cuts_pm, 3),
        rehook_interval_s=rehook_s,
    )


def _estimate_sentence_ms(sentence: str, wpm: float) -> int:
    words = max(1, len(tokenize_words(sentence)))
    return max(600, round((words / max(60.0, wpm)) * 60_000))


def _first_content_word(sentence: str) -> str:
    tokens = tokenize_words(sentence)
    stop = {"the", "a", "an", "and", "or", "but", "in", "on", "of", "to", "is", "it", "this", "that", "for", "with"}
    for tok in tokens:
        if len(tok) >= 4 and tok not in stop:
            return tok
    return tokens[0] if tokens else "beat"


def _extract_year(text: str) -> str | None:
    match = _YEAR_RE.search(text)
    return match.group(1) if match else None


def _extract_number(text: str) -> str | None:
    match = _NUMBER_RE.search(text)
    return match.group(0).strip() if match else None


def _pick_shot_kind(
    sentence: str,
    *,
    is_chapter_start: bool,
    is_last_beat: bool,
    previous_big_claim: bool,
    beat_index: int,
    has_year: bool,
    has_number: bool,
) -> ShotKind:
    if is_chapter_start:
        return "title_card"
    if is_last_beat:
        return "polaroid"
    if _CHART_RE.search(sentence) and (has_number or has_year):
        return "chart"
    if has_number and not has_year:
        return "counter"
    if previous_big_claim:
        return "closeup"
    if _VERSUS_RE.search(sentence):
        return "versus"
    if _MAP_RE.search(sentence):
        return "map"
    if _TABLE_RE.search(sentence):
        return "table"
    if _LIST_RE.search(sentence):
        return "numbered_list"
    if _SKYLINE_RE.search(sentence):
        return "skyline"
    if _CROWD_RE.search(sentence):
        return "crowd"
    if _WALK_RE.search(sentence):
        return "walk"
    if "?" in sentence:
        return "closeup"
    cycle: tuple[ShotKind, ...] = ("wide", "icon_grid", "closeup", "table", "walk", "skyline")
    return cycle[beat_index % len(cycle)]


def _pick_head_body(shot_kind: ShotKind, sentence: str, sheet: CharacterSheet, index: int) -> tuple[str, str]:
    preferred_heads = {
        "closeup": "head-curious" if "?" in sentence else "head-thinking",
        "title_card": "head-happy",
        "polaroid": "head-happy",
        "versus": "head-curious",
        "counter": "head-surprised",
        "chart": "head-thinking",
        "table": "head-thinking",
    }
    preferred_bodies = {
        "walk": "body-walk",
        "title_card": "body-present",
        "chart": "body-point",
        "counter": "body-point",
        "numbered_list": "body-present",
        "icon_grid": "body-present",
        "versus": "body-shrug",
        "table": "body-think",
        "polaroid": "body-wave",
    }
    head = preferred_heads.get(shot_kind, sheet.heads[index % len(sheet.heads)])
    if head not in sheet.heads:
        head = sheet.heads[index % len(sheet.heads)]
    body = preferred_bodies.get(shot_kind, sheet.bodies[index % len(sheet.bodies)]) if sheet.bodies else "body-stand"
    if sheet.bodies and body not in sheet.bodies:
        body = sheet.bodies[index % len(sheet.bodies)]
    return head, body


def _pick_icons(sentence: str, sheet: CharacterSheet, shot_kind: ShotKind) -> tuple[str, ...]:
    all_props = (
        sheet.props
        if sheet.props is not None
        else (
            "prop-bulb",
            "prop-brain",
            "prop-clock",
            "prop-magnifier",
            "prop-paper",
            "prop-gear",
            "prop-check",
            "prop-arrow",
            "prop-question",
        )
    )
    if not all_props:
        return ()
    if shot_kind == "icon_grid":
        return tuple(all_props[: min(4, len(all_props))])
    lower = sentence.lower()
    picked: list[str] = []
    mapping = (
        ("time", "prop-clock"),
        ("year", "prop-clock"),
        ("idea", "prop-bulb"),
        ("brain", "prop-brain"),
        ("mind", "prop-brain"),
        ("think", "prop-brain"),
        ("study", "prop-paper"),
        ("paper", "prop-paper"),
        ("look", "prop-magnifier"),
        ("check", "prop-check"),
        ("question", "prop-question"),
        ("?", "prop-question"),
        ("system", "prop-gear"),
        ("change", "prop-arrow"),
    )
    for needle, prop_id in mapping:
        if needle in lower and prop_id in all_props and prop_id not in picked:
            picked.append(prop_id)
    if not picked and shot_kind in {"wide", "table", "numbered_list"}:
        picked.append(all_props[0])
    return tuple(picked[:4])


def build_beat_prompt(
    *,
    chapter_title: str,
    sentences: Sequence[str],
    shot_kind: ShotKind,
    style_profile: StyleProfile,
    character_sheet: CharacterSheet,
    head: str,
    body: str,
    shirt_fill: str,
    year_stamp: str | None = None,
    character_reference_id: str | None = None,
) -> str:
    """Build a reusable illustration prompt locked to one episode character sheet and style profile."""
    ref_id = character_reference_id or f"cast:{character_sheet.character_id}:sheet"
    narration = " ".join(sentences).strip() or chapter_title
    stamp_part = f" Year stamp: {year_stamp}." if year_stamp else ""
    glasses_part = " wearing glasses" if character_sheet.glasses else ""
    return (
        f"[{style_profile.id}] 16:9 {style_profile.canvas[0]}x{style_profile.canvas[1]} hand-drawn editorial "
        f"illustration ({shot_kind} shot) for chapter '{chapter_title}'. "
        f"Character reference [{ref_id}]: {character_sheet.display_name} "
        f"({character_sheet.character_id}{glasses_part}), "
        f"expression {head}, pose {body}, shirt {shirt_fill}, ink {character_sheet.stroke} "
        f"({character_sheet.stroke_width.min:g}-{character_sheet.stroke_width.max:g}px), "
        f"accent {character_sheet.accent}. "
        f"Narration beat: {narration}.{stamp_part} "
        f"Flat matte palette, clean negative space, zero gradients or photos."
    )


def _group_sentences_to_profile(
    sentences: Sequence[tuple[int, str]],
    pace: PaceTargets,
    *,
    chapter_card_s: float = 0.0,
) -> list[list[tuple[int, str]]]:
    """Group chapter sentences into beats whose lengths track ``pace.median_shot_s`` within ``[min, max]``."""
    if not sentences:
        return []
    target_ms = round(pace.median_shot_s * 1000)
    min_ms = round(pace.min_shot_s * 1000)
    max_ms = round(max(pace.max_shot_s, pace.median_shot_s * 1.4) * 1000)
    groups: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    current_ms = 0
    for idx, (global_idx, text) in enumerate(sentences):
        est_ms = _estimate_sentence_ms(text, pace.target_wpm)
        # Keep the opening sentence of a chapter distinct when an overlay title card is active.
        if idx == 0 and chapter_card_s > 0:
            groups.append([(global_idx, text)])
            continue
        if not current:
            current = [(global_idx, text)]
            current_ms = est_ms
            continue
        # Merge short sentences up toward the profile median; split before exceeding max_ms.
        would_exceed = current_ms + est_ms > max_ms
        already_near_target = current_ms >= target_ms or (
            current_ms >= min_ms and abs(current_ms - target_ms) <= abs(current_ms + est_ms - target_ms)
        )
        if would_exceed or already_near_target:
            groups.append(current)
            current = [(global_idx, text)]
            current_ms = est_ms
        else:
            current.append((global_idx, text))
            current_ms += est_ms
    if current:
        # Avoid leaving a tiny trailing beat below min_ms if merging stays within max_ms.
        if groups and current_ms < min_ms and len(groups) > (1 if chapter_card_s > 0 else 0):
            prev_ms = sum(_estimate_sentence_ms(t, pace.target_wpm) for _, t in groups[-1])
            if prev_ms + current_ms <= max_ms:
                groups[-1].extend(current)
                return groups
        groups.append(current)
    return groups


def _make_cues_for_beat(
    sentences: Sequence[str],
    shot_kind: ShotKind,
    year_stamp: str | None,
    number_str: str | None,
    icons: Sequence[str],
    lower_third: str | None,
) -> tuple[CueEvent, ...]:
    joined = " ".join(sentences)
    if not joined.strip():
        return ()
    cues: list[CueEvent] = []
    tokens = tokenize_words(joined)
    if not tokens:
        return ()
    if year_stamp and normalize_word(year_stamp) in tokens:
        cues.append(CueEvent(at=year_stamp, occurrence=1, kind="year_stamp", label=year_stamp, value=year_stamp))
    elif number_str:
        num_tok = normalize_word(number_str)
        if num_tok and num_tok in tokens:
            cues.append(
                CueEvent(
                    at=num_tok,
                    occurrence=1,
                    kind="counter_tick" if shot_kind in {"counter", "chart"} else "badge",
                    label=number_str,
                    value=number_str,
                )
            )
    if not cues:
        anchor = _first_content_word(joined)
        if lower_third:
            cues.append(CueEvent(at=anchor, occurrence=1, kind="lower_third", label=lower_third))
        elif icons:
            cues.append(CueEvent(at=anchor, occurrence=1, kind="icon_pop", label=icons[0], icon=icons[0]))
        else:
            cues.append(CueEvent(at=anchor, occurrence=1, kind="highlight", label=anchor))
    return tuple(cues)


def plan_beats(
    chapters: Sequence[ChapterInput],
    profile: ReferenceProfile,
    *,
    title: str = "Illustrated Explainer",
    style_profile: StyleProfile | None = None,
    character_sheet: CharacterSheet | None = None,
    fps: int | None = None,
    chapter_card_mode: ChapterCardMode = "overlay",
    chapter_card_s: float = 1.5,
    total_narration_ms: int | None = None,
) -> ExplainerPlan:
    """Plan chapters into 16:9 illustrated beats following the measured ``ReferenceProfile`` distribution."""
    if not chapters:
        raise ValueError("at least one chapter is required")
    seen_chapters: set[str] = set()
    for ch in chapters:
        if ch.chapter_id in seen_chapters:
            raise ValueError(f"duplicate chapter_id {ch.chapter_id!r}")
        seen_chapters.add(ch.chapter_id)

    style = style_profile or default_style_profile()
    sheet = character_sheet or default_sheet()
    pace = derive_pace_targets(profile)
    target_fps = fps if fps is not None else max(1, min(60, round(profile.fps) if profile.fps > 0 else DEFAULT_FPS))
    card_ms = max(0, round(chapter_card_s * 1000))
    ref_id = f"cast:{sheet.character_id}:sheet"

    all_sentences: list[str] = []
    chapter_sentence_pairs: list[tuple[ChapterInput, list[tuple[int, str]]]] = []
    for ch in chapters:
        pairs: list[tuple[int, str]] = []
        for s in ch.sentences:
            pairs.append((len(all_sentences), s))
            all_sentences.append(s)
        chapter_sentence_pairs.append((ch, pairs))

    # Build raw beat groups per chapter following the reference profile distribution.
    raw_beats: list[dict] = []
    for ch_idx, (ch, pairs) in enumerate(chapter_sentence_pairs):
        if chapter_card_mode == "shift" and card_ms > 0:
            raw_beats.append(
                {
                    "chapter": ch,
                    "chapter_index": ch_idx,
                    "sentence_pairs": [],
                    "silent_card": True,
                    "est_ms": card_ms,
                    "is_chapter_start": True,
                }
            )
        groups = _group_sentences_to_profile(
            pairs,
            pace,
            chapter_card_s=chapter_card_s if chapter_card_mode == "overlay" else 0.0,
        )
        for g_idx, group in enumerate(groups):
            est_ms = sum(_estimate_sentence_ms(text, pace.target_wpm) for _, text in group)
            raw_beats.append(
                {
                    "chapter": ch,
                    "chapter_index": ch_idx,
                    "sentence_pairs": group,
                    "silent_card": False,
                    "est_ms": est_ms,
                    "is_chapter_start": (g_idx == 0 and chapter_card_mode == "overlay"),
                }
            )

    # Scale spoken beat durations proportionally if an exact narration duration is known.
    spoken_est_total = sum(b["est_ms"] for b in raw_beats if not b["silent_card"])
    narration_ms = total_narration_ms if total_narration_ms is not None else max(1000, spoken_est_total)
    min_frame_ms = math.ceil((MIN_SHOT_FRAMES / target_fps) * 1000)
    spoken_indices = [i for i, b in enumerate(raw_beats) if not b["silent_card"]]
    if spoken_indices:
        allocated = 0
        for pos, idx in enumerate(spoken_indices):
            if pos == len(spoken_indices) - 1:
                dur = max(min_frame_ms, narration_ms - allocated)
            else:
                share = raw_beats[idx]["est_ms"] / max(1, spoken_est_total)
                dur = max(min_frame_ms, round(narration_ms * share))
                # Leave room for remaining spoken beats.
                remaining = len(spoken_indices) - pos - 1
                max_here = max(min_frame_ms, narration_ms - allocated - remaining * min_frame_ms)
                dur = min(dur, max_here)
            raw_beats[idx]["duration_ms"] = dur
            allocated += dur
        # Reconcile exact sum to narration_ms on the longest spoken beat if rounding drifted.
        drift = narration_ms - sum(raw_beats[i]["duration_ms"] for i in spoken_indices)
        if drift != 0:
            longest = max(spoken_indices, key=lambda i: raw_beats[i]["duration_ms"])
            if raw_beats[longest]["duration_ms"] + drift >= min_frame_ms:
                raw_beats[longest]["duration_ms"] += drift
    for b in raw_beats:
        if b["silent_card"]:
            b["duration_ms"] = max(min_frame_ms, b["est_ms"])

    beats: list[ExplainerBeat] = []
    chapter_beats: dict[str, list[ExplainerBeat]] = {ch.chapter_id: [] for ch in chapters}
    cursor_ms = 0
    next_rehook_ms = round(pace.rehook_interval_s * 1000)
    prev_big_claim = False
    total_raw = len(raw_beats)

    for beat_idx, raw in enumerate(raw_beats):
        ch: ChapterInput = raw["chapter"]
        pairs: list[tuple[int, str]] = raw["sentence_pairs"]
        sent_indices = tuple(i for i, _ in pairs)
        sent_texts = tuple(t for _, t in pairs)
        joined = " ".join(sent_texts)
        duration_ms = int(raw["duration_ms"])
        frames = max(MIN_SHOT_FRAMES, round(duration_ms * target_fps / 1000))
        year_stamp = _extract_year(joined) or (ch.year_stamp if raw["is_chapter_start"] else None)
        number_str = _extract_number(joined)

        is_last = beat_idx == total_raw - 1 and not raw["silent_card"]
        shot_kind = (
            "title_card"
            if raw["silent_card"]
            else _pick_shot_kind(
                joined,
                is_chapter_start=raw["is_chapter_start"],
                is_last_beat=is_last,
                previous_big_claim=prev_big_claim,
                beat_index=beat_idx,
                has_year=year_stamp is not None,
                has_number=number_str is not None,
            )
        )
        head, body = _pick_head_body(shot_kind, joined, sheet, beat_idx)
        shirt_fill = sheet.shirt_fills[beat_idx % len(sheet.shirt_fills)]
        bg_color = style.card_background if shot_kind == "title_card" else style.background_for(beat_idx)
        accent_color = style.card_accent if shot_kind == "title_card" else style.accent_for(beat_idx)
        motion = style.motion_for(beat_idx)
        icons = _pick_icons(joined, sheet, shot_kind)

        lower_third = ch.lower_third if raw["is_chapter_start"] else None
        cues = (
            ()
            if raw["silent_card"]
            else _make_cues_for_beat(sent_texts, shot_kind, year_stamp, number_str, icons, lower_third)
        )

        list_items: tuple[str, ...] = ()
        if shot_kind == "numbered_list":
            chunks = [c.strip() for c in re.split(r"[,;:]", joined) if c.strip()]
            list_items = tuple((chunks if len(chunks) >= 2 else [ch.title, joined])[:4])
            list_items = tuple(item[:48] for item in list_items)

        versus_left = versus_right = None
        if shot_kind == "versus":
            parts = _VERSUS_RE.split(joined, maxsplit=1)
            versus_left = (parts[0].strip() or "Option A")[-44:]
            versus_right = (parts[1].strip() if len(parts) > 1 and parts[1].strip() else "Option B")[:44]

        counter_value = (
            number_str if (shot_kind in {"counter", "chart"} or (number_str and number_str != year_stamp)) else None
        )
        counter_label = ch.title[:48] if counter_value else None

        rehook = False
        if not raw["silent_card"] and cursor_ms >= next_rehook_ms:
            rehook = True
            next_rehook_ms = cursor_ms + round(pace.rehook_interval_s * 1000)

        prompt = build_beat_prompt(
            chapter_title=ch.title,
            sentences=sent_texts,
            shot_kind=shot_kind,
            style_profile=style,
            character_sheet=sheet,
            head=head,
            body=body,
            shirt_fill=shirt_fill,
            year_stamp=year_stamp,
            character_reference_id=ref_id,
        )

        beat = ExplainerBeat(
            beat_id=f"b{beat_idx + 1:03d}",
            chapter_id=ch.chapter_id,
            chapter_title=ch.title,
            index=beat_idx,
            sentence_indices=sent_indices,
            sentences=sent_texts,
            shot_kind=shot_kind,
            motion=motion,
            start_ms=cursor_ms,
            duration_ms=duration_ms,
            frames=frames,
            silent_card=bool(raw["silent_card"]),
            rehook=rehook,
            background_color=bg_color,
            accent_color=accent_color,
            character_head=head,
            character_body=body,
            character_shirt_fill=shirt_fill,
            year_stamp=year_stamp,
            lower_third=lower_third,
            icon_grid=icons,
            list_items=list_items,
            counter_value=counter_value,
            counter_label=counter_label,
            versus_left=versus_left,
            versus_right=versus_right,
            cues=cues,
            image_prompt=prompt,
            character_reference_id=ref_id,
        )
        beats.append(beat)
        chapter_beats[ch.chapter_id].append(beat)
        cursor_ms += duration_ms
        prev_big_claim = bool(not raw["silent_card"] and _BIG_CLAIM_RE.search(joined))

    chapter_markers = tuple(
        ChapterMarker(
            chapter_id=ch.chapter_id,
            title=ch.title,
            start_ms=chapter_beats[ch.chapter_id][0].start_ms,
            end_ms=chapter_beats[ch.chapter_id][-1].start_ms + chapter_beats[ch.chapter_id][-1].duration_ms,
            beat_ids=tuple(b.beat_id for b in chapter_beats[ch.chapter_id]),
        )
        for ch in chapters
    )

    return ExplainerPlan(
        title=title,
        canvas=style.canvas,
        fps=target_fps,
        chapter_card_mode=chapter_card_mode,
        chapter_card_ms=card_ms,
        style_profile=style,
        character_sheet=sheet,
        pace=pace,
        script_sentences=tuple(all_sentences),
        chapters=chapter_markers,
        beats=tuple(beats),
        narration_duration_ms=narration_ms,
        total_duration_ms=cursor_ms,
    )


def resolve_cues(plan: ExplainerPlan, measured_words: Sequence[Word]) -> ExplainerPlan:
    """Resolve every beat's cue ``at`` word to exact ``at_ms`` and ``at_frame`` from measured word times.

    Raises ``ValueError`` if any cue word cannot be found inside its beat's spoken span.
    """
    normalized_stream = [(normalize_word(w.text), w) for w in measured_words]
    # Walk spoken words in beat order so repeated words across beats bind to the owning beat.
    word_cursor = 0
    updated_beats: list[ExplainerBeat] = []

    for beat in plan.beats:
        if beat.silent_card or not beat.sentences:
            updated_beats.append(beat)
            continue
        beat_tokens = tokenize_words(" ".join(beat.sentences))
        beat_word_slice: list[tuple[str, Word]] = []
        # Match tokens greedily from the measured stream; fall back to beat time window.
        scan = word_cursor
        for tok in beat_tokens:
            found_idx = None
            for k in range(scan, min(len(normalized_stream), scan + 8)):
                if normalized_stream[k][0] == tok:
                    found_idx = k
                    break
            if found_idx is not None:
                beat_word_slice.append(normalized_stream[found_idx])
                scan = found_idx + 1
        word_cursor = scan
        if not beat_word_slice:
            beat_end_ms = beat.start_ms + beat.duration_ms
            beat_word_slice = [(norm, w) for norm, w in normalized_stream if beat.start_ms <= w.start_ms < beat_end_ms]

        resolved_cues: list[CueEvent] = []
        for cue in beat.cues:
            target = normalize_word(cue.at)
            matches = [w for norm, w in beat_word_slice if norm == target]
            if len(matches) < cue.occurrence:
                raise ValueError(
                    f"beat {beat.beat_id}: cue word {cue.at!r} (occurrence {cue.occurrence}) "
                    "was not found in measured word timings"
                )
            matched = matches[cue.occurrence - 1]
            # Preserve non-destructive picture shift when silent chapter cards precede this beat.
            offset_ms = beat.start_ms - beat_word_slice[0][1].start_ms if plan.chapter_card_mode == "shift" else 0
            resolved_ms = max(beat.start_ms, min(beat.start_ms + beat.duration_ms - 1, matched.start_ms + offset_ms))
            resolved_frame = max(0, round(resolved_ms * plan.fps / 1000))
            resolved_cues.append(cue.model_copy(update={"at_ms": resolved_ms, "at_frame": resolved_frame}))

        updated_beats.append(beat.model_copy(update={"cues": tuple(resolved_cues)}))

    return plan.model_copy(update={"beats": tuple(updated_beats)})


def validate_plan(
    plan: ExplainerPlan,
    *,
    profile: ReferenceProfile | None = None,
    measured_words: Sequence[Word] | None = None,
    max_shot_s: float | None = None,
    min_shot_s: float | None = None,
) -> PlanCheckReport:
    """Run pre-render plan checks: exact sentence coverage, cue word lookup, and shot length bounds."""
    errors: list[PlanCheckIssue] = []
    warnings: list[PlanCheckIssue] = []

    if plan.canvas != LANDSCAPE_CANVAS:
        errors.append(
            PlanCheckIssue(
                severity="error",
                code="invalid_canvas",
                message=f"illustrated-explainer requires 1920x1080 canvas, got {plan.canvas}",
            )
        )

    # 1. Exact sentence coverage: every script sentence covered exactly once.
    sentence_counts: Counter[int] = Counter()
    total_sentences = len(plan.script_sentences)
    for beat in plan.beats:
        if beat.silent_card:
            if beat.sentence_indices or beat.sentences:
                errors.append(
                    PlanCheckIssue(
                        severity="error",
                        code="silent_card_has_sentences",
                        beat_id=beat.beat_id,
                        message="silent chapter card must not own spoken sentences",
                    )
                )
            continue
        if not beat.sentence_indices:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="empty_beat_sentences",
                    beat_id=beat.beat_id,
                    message="spoken beat must cover at least one script sentence",
                )
            )
        for idx in beat.sentence_indices:
            if not 0 <= idx < total_sentences:
                errors.append(
                    PlanCheckIssue(
                        severity="error",
                        code="sentence_index_out_of_range",
                        beat_id=beat.beat_id,
                        message=f"sentence index {idx} is outside 0..{total_sentences - 1}",
                    )
                )
            else:
                sentence_counts[idx] += 1

    missing = [i for i in range(total_sentences) if sentence_counts[i] == 0]
    duplicates = [i for i, count in sentence_counts.items() if count > 1]
    if missing:
        errors.append(
            PlanCheckIssue(
                severity="error",
                code="missing_sentences",
                message=f"sentences not covered by any beat: {missing}",
            )
        )
    if duplicates:
        errors.append(
            PlanCheckIssue(
                severity="error",
                code="duplicate_sentences",
                message=f"sentences covered more than once: {sorted(duplicates)}",
            )
        )

    # 2. Cue words found in beat sentences (and measured word timings if provided).
    cue_count = 0
    resolved_cue_count = 0
    for beat in plan.beats:
        tokens = tokenize_words(" ".join(beat.sentences))
        token_counts = Counter(tokens)
        for cue in beat.cues:
            cue_count += 1
            norm = normalize_word(cue.at)
            if not norm or token_counts[norm] < cue.occurrence:
                errors.append(
                    PlanCheckIssue(
                        severity="error",
                        code="cue_word_not_found",
                        beat_id=beat.beat_id,
                        message=(f"cue word {cue.at!r} (occurrence {cue.occurrence}) not found in beat sentences"),
                    )
                )
            elif cue.at_ms is not None:
                if not beat.start_ms <= cue.at_ms < beat.start_ms + beat.duration_ms:
                    errors.append(
                        PlanCheckIssue(
                            severity="error",
                            code="cue_time_outside_beat",
                            beat_id=beat.beat_id,
                            message=(
                                f"cue word {cue.at!r} resolved to {cue.at_ms}ms outside beat "
                                f"[{beat.start_ms}, {beat.start_ms + beat.duration_ms})"
                            ),
                        )
                    )
                else:
                    resolved_cue_count += 1

    if measured_words is not None and not any(e.code == "cue_word_not_found" for e in errors):
        try:
            resolved_plan = resolve_cues(plan, measured_words)
            resolved_cue_count = sum(1 for b in resolved_plan.beats for c in b.cues if c.at_ms is not None)
        except ValueError as exc:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="cue_not_in_measured_words",
                    message=str(exc),
                )
            )

    # 3. Shot length bounds: hard error < 6 frames; split > max_shot_s; merge < min_shot_s.
    pace = derive_pace_targets(profile) if profile is not None else plan.pace
    upper_s = max_shot_s if max_shot_s is not None else max(DEFAULT_SPLIT_THRESHOLD_S, pace.max_shot_s * 1.25)
    lower_s = min_shot_s if min_shot_s is not None else min(DEFAULT_MERGE_THRESHOLD_S, pace.min_shot_s)

    durations_ms: list[int] = []
    expected_start = 0
    for beat in plan.beats:
        durations_ms.append(beat.duration_ms)
        if beat.start_ms != expected_start:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="non_contiguous_timeline",
                    beat_id=beat.beat_id,
                    message=f"beat starts at {beat.start_ms}ms but previous beat ended at {expected_start}ms",
                )
            )
        expected_start = beat.start_ms + beat.duration_ms

        actual_frames = round(beat.duration_ms * plan.fps / 1000)
        if beat.frames < MIN_SHOT_FRAMES or actual_frames < MIN_SHOT_FRAMES:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="shot_below_min_frames",
                    beat_id=beat.beat_id,
                    message=f"shot has {min(beat.frames, actual_frames)} frames; minimum is {MIN_SHOT_FRAMES} frames",
                )
            )
        dur_s = beat.duration_ms / 1000.0
        if not beat.silent_card and dur_s > upper_s:
            warnings.append(
                PlanCheckIssue(
                    severity="warning",
                    code="shot_too_long_split",
                    beat_id=beat.beat_id,
                    message=f"shot is {dur_s:.2f}s (> {upper_s:.2f}s); consider splitting",
                )
            )
        if not beat.silent_card and dur_s < lower_s:
            warnings.append(
                PlanCheckIssue(
                    severity="warning",
                    code="shot_too_short_merge",
                    beat_id=beat.beat_id,
                    message=f"shot is {dur_s:.2f}s (< {lower_s:.2f}s); consider merging",
                )
            )

        # 4. Character lock check on every beat.
        if beat.character_head not in plan.character_sheet.heads:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="character_head_unlocked",
                    beat_id=beat.beat_id,
                    message=f"head {beat.character_head!r} is not allowed by episode character sheet",
                )
            )
        if plan.character_sheet.bodies and beat.character_body not in plan.character_sheet.bodies:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="character_body_unlocked",
                    beat_id=beat.beat_id,
                    message=f"body {beat.character_body!r} is not allowed by episode character sheet",
                )
            )
        if beat.character_shirt_fill.lower() not in {c.lower() for c in plan.character_sheet.shirt_fills}:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="character_shirt_unlocked",
                    beat_id=beat.beat_id,
                    message=f"shirt fill {beat.character_shirt_fill!r} is not allowed by episode character sheet",
                )
            )
        if plan.character_sheet.character_id not in beat.character_reference_id:
            errors.append(
                PlanCheckIssue(
                    severity="error",
                    code="character_reference_mismatch",
                    beat_id=beat.beat_id,
                    message="beat character_reference_id does not bind the episode character sheet",
                )
            )

    sorted_durs = sorted(durations_ms)
    median_ms = sorted_durs[len(sorted_durs) // 2] if sorted_durs else 0
    return PlanCheckReport(
        passed=not errors,
        errors=tuple(errors),
        warnings=tuple(warnings),
        beat_count=len(plan.beats),
        sentence_count=total_sentences,
        covered_sentence_count=sum(1 for i in range(total_sentences) if sentence_counts[i] == 1),
        cue_count=cue_count,
        resolved_cue_count=resolved_cue_count,
        min_beat_ms=min(durations_ms) if durations_ms else 0,
        max_beat_ms=max(durations_ms) if durations_ms else 0,
        median_beat_ms=median_ms,
    )


def _image_signature(path: Path) -> tuple[float, float, float, float, float]:
    """Compute a background-invariant foreground drawing signature for one rendered frame.

    Measures five character/style invariants independent of the varied scene backdrop colour:
    - dark ink outline presence (``ink_score``)
    - bright white character head/card presence (``white_score``)
    - flat-colour matte ratio vs noisy/dark imagery (``flat_score``)
    - hand-drawn marker edge density (``edge_score``)
    - foreground luminance balance excluding the dominant background colour (``fg_luma``)
    """
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        crop = rgb.crop((int(w * 0.08), int(h * 0.08), int(w * 0.92), int(h * 0.92))).resize((96, 54))
        raw = crop.tobytes()
        cw, ch = crop.size

    pixels = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]
    total = max(1, len(pixels))
    # Identify and exclude the dominant background colour bucket (quantized to 16-level bins).
    bg_counts = Counter((r // 16, g // 16, b // 16) for r, g, b in pixels)
    dominant_bg = bg_counts.most_common(1)[0][0]

    ink_count = 0
    white_count = 0
    fg_luma_sum = 0.0
    fg_count = 0
    for r, g, b in pixels:
        if r < 70 and g < 70 and b < 70:
            ink_count += 1
        if r > 230 and g > 230 and b > 230:
            white_count += 1
        if (r // 16, g // 16, b // 16) != dominant_bg:
            fg_luma_sum += (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
            fg_count += 1

    edges = 0
    for y in range(ch):
        row_off = y * cw
        for x in range(cw - 1):
            r0, g0, b0 = pixels[row_off + x]
            r1, g1, b1 = pixels[row_off + x + 1]
            if abs(r0 - r1) + abs(g0 - g1) + abs(b0 - b1) > 90:
                edges += 1

    ink_ratio = min(1.0, (ink_count / total) * 8.0)
    white_ratio = min(1.0, (white_count / total) * 6.0)
    # Matte illustrations concentrate >65% of pixels in <= 6 quantized palette buckets.
    top6_share = sum(c for _, c in bg_counts.most_common(6)) / total
    edge_ratio = min(1.0, (edges / total) * 10.0)
    fg_luma = (fg_luma_sum / fg_count) if fg_count > 0 else 0.0
    return (ink_ratio, white_ratio, top6_share, edge_ratio, fg_luma)


@dataclass(frozen=True)
class HistogramCharacterScorer:
    """Deterministic offline same-character vision scorer invariant to per-scene pastel backdrops."""

    def score(self, reference_frame: Path, scene_frames: Mapping[str, Path]) -> dict[str, float]:
        ref_sig = _image_signature(reference_frame)
        weights = (0.25, 0.25, 0.20, 0.15, 0.15)
        scores: dict[str, float] = {}
        for beat_id, frame_path in scene_frames.items():
            sig = _image_signature(frame_path)
            # Zero ink + zero foreground edges means a blank or off-style frame.
            if sig[0] < 0.02 and sig[3] < 0.02:
                scores[beat_id] = 0.0
                continue
            diff = sum(w * abs(a - b) for w, a, b in zip(weights, ref_sig, sig, strict=True))
            scores[beat_id] = round(max(0.0, min(1.0, 1.0 - diff)), 4)
        return scores


def calibrate_character_threshold(
    reference_frames: Sequence[Path],
    scorer: SameCharacterScorer,
    *,
    margin: float = 0.08,
    floor: float = 0.35,
) -> float:
    """Calibrate the same-character threshold from reference frames.

    Scores each reference frame against the anchor reference frame and returns
    ``min(scores) - margin`` clamped to ``[floor, 0.99]``.
    """
    if not reference_frames:
        raise ValueError("at least one reference frame is required to calibrate threshold")
    anchor = reference_frames[0]
    if len(reference_frames) == 1:
        self_scores = scorer.score(anchor, {"anchor": anchor})
        if self_scores is None:
            return floor
        return round(max(floor, min(0.99, self_scores["anchor"] - margin)), 4)
    others = {f"ref_{i}": p for i, p in enumerate(reference_frames[1:], start=1)}
    measured = scorer.score(anchor, others)
    if not measured:
        return floor
    return round(max(floor, min(0.99, min(measured.values()) - margin)), 4)


def verify_character_consistency(
    reference_frame: Path,
    beat_frames: Mapping[str, Path],
    scorer: SameCharacterScorer,
    *,
    threshold: float,
) -> CharacterConsistencyResult:
    """Score every beat frame against ``reference_frame`` and fail any beat below ``threshold``."""
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("threshold must be between 0.0 and 1.0")
    raw = scorer.score(reference_frame, beat_frames)
    if raw is None:
        return CharacterConsistencyResult(
            passed=True,
            skipped=True,
            threshold=threshold,
            min_score=None,
            scores={},
            failed_beats=(),
            reference_frame=str(reference_frame),
        )
    scores = {k: round(float(v), 4) for k, v in raw.items()}
    missing = [bid for bid in beat_frames if bid not in scores]
    failed = tuple(sorted([*missing, *(bid for bid, val in scores.items() if val < threshold)]))
    min_score = min(scores.values()) if scores else None
    return CharacterConsistencyResult(
        passed=not failed,
        skipped=False,
        threshold=round(threshold, 4),
        min_score=min_score,
        scores=scores,
        failed_beats=failed,
        reference_frame=str(reference_frame),
    )
