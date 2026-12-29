from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

FormatKind = Literal["short", "longform"]
RetentionVerdict = Literal["PASS", "NEEDS_REWRITE"]
PrescriptionCategory = Literal["hook", "pacing", "readability", "loop_seam"]
VisualBeatKind = Literal["cut", "zoom", "broll", "graphic", "sfx", "caption_pop"]

_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9'%$]+")
_VOWEL_RUN_RE = re.compile(r"[aeiouy]+", re.IGNORECASE)
_NUMERIC_SIGNAL_RE = re.compile(
    r"(?:\b\d+(?:[.,]\d+)?(?:\s*(?:%|x|s|ms|sec|seconds|minutes|hours|days|k|m|b))?\b"
    r"|\b(?:zero|one|two|three|five|seven|ten|hundred|thousand|million|billion|double|triple|half)\b)",
    re.IGNORECASE,
)

_ANTI_INTRO_PHRASES: tuple[str, ...] = (
    "hey guys",
    "welcome back",
    "in today's video",
    "in todays video",
    "like and subscribe",
    "hit that subscribe",
    "smash that like",
    "my name is",
    "without further ado",
    "before we get started",
    "what is up guys",
    "hey everyone welcome",
)

_CURIOSITY_PARADOX_TERMS = frozenset(
    {
        "actually",
        "broken",
        "hidden",
        "how",
        "instead",
        "lie",
        "mistake",
        "myth",
        "never",
        "nobody",
        "paradox",
        "secret",
        "stop",
        "trap",
        "truth",
        "why",
        "wrong",
    }
)

_STAKES_URGENCY_TERMS = frozenset(
    {
        "avoid",
        "burn",
        "burning",
        "cost",
        "costs",
        "crash",
        "dead",
        "destroy",
        "double",
        "fast",
        "fix",
        "instant",
        "kill",
        "lose",
        "losing",
        "save",
        "waste",
        "wasting",
    }
)

_SECOND_PERSON_TERMS = frozenset({"you", "your", "yours", "you're", "youre", "yourself"})

_HARD_OUTRO_PHRASES: tuple[str, ...] = (
    "thanks for watching",
    "thank you for watching",
    "see you next time",
    "see you in the next",
    "don't forget to subscribe",
    "dont forget to subscribe",
    "bye",
    "peace out",
    "until next time",
)

_OPEN_LOOP_CONNECTORS: tuple[str, ...] = (
    "and that's why",
    "and thats why",
    "which means",
    "unless",
    "because",
    "but here's why",
    "but heres why",
    "so the real reason",
    "which is why",
    "until you realize",
    "right before",
)


class RetentionScorerValidationError(ValueError):
    """Raised when scene timing, parameters, path safety, or receipt HMAC checks fail."""

    status_code: int = 422

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class RetentionScoreNotFoundError(LookupError):
    """Raised when a retention receipt is missing or owned by another tenant."""

    status_code: int = 404

    def __init__(self, detail: str, *, status_code: int = 404) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class VisualBeatCue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp_s: float
    kind: VisualBeatKind = "cut"
    label: str = ""


class RetentionSceneInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_index: int
    start_s: float
    end_s: float
    narration_text: str
    visual_beats: list[VisualBeatCue] = Field(default_factory=list)


class RewritePrescription(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_index: int
    category: PrescriptionCategory
    severity: Literal["critical", "warning"]
    start_s: float
    end_s: float
    issue: str
    action: str


class OpeningHookScore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    score: float
    opening_window_s: float
    opening_words_per_sec: float
    optimal_pace: bool
    first_visual_beat_s: float | None = None
    has_early_visual_interrupt: bool
    has_second_person_hook: bool
    has_curiosity_or_paradox: bool
    has_stakes_or_urgency: bool
    has_numeric_specificity: bool
    matched_anti_intro_phrases: list[str] = Field(default_factory=list)
    prescriptions: list[RewritePrescription] = Field(default_factory=list)


class DeadAirFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_index: int
    start_s: float
    end_s: float
    gap_duration_s: float
    max_allowed_gap_s: float


class PacingCadenceAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pacing_score: float
    readability_score: float
    format_kind: FormatKind
    total_duration_s: float
    visual_beats_per_minute: float
    max_static_stretch_s: float
    max_allowed_static_gap_s: float
    flesch_kincaid_grade: float
    ngram_repetition_ratio: float
    dead_air_findings: list[DeadAirFinding] = Field(default_factory=list)
    prescriptions: list[RewritePrescription] = Field(default_factory=list)


class LoopSeamScore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applicable: bool
    score: float
    closing_excerpt: str
    opening_first_word: str
    has_open_connector: bool
    matched_hard_outros: list[str] = Field(default_factory=list)
    trailing_silence_s: float
    max_trailing_silence_s: float
    prescriptions: list[RewritePrescription] = Field(default_factory=list)


class RetentionReadinessReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format_kind: FormatKind
    overall_score: float
    min_overall_score: float
    verdict: RetentionVerdict
    hook_score: float
    pacing_score: float
    readability_score: float
    loop_seam_score: float
    hook: OpeningHookScore
    pacing: PacingCadenceAudit
    loop_seam: LoopSeamScore
    prescriptions: list[RewritePrescription] = Field(default_factory=list)


class RetentionScoreReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_id: str
    tenant_id: str
    project_id: str
    script_id: str
    format_kind: FormatKind
    overall_score: float
    min_overall_score: float
    verdict: RetentionVerdict
    report_sha256: str
    report: RetentionReadinessReport
    created_at: str
    signature_hex: str


def _ensure_finite_non_negative(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RetentionScorerValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval < 0.0:
        raise RetentionScorerValidationError(f"{name} must be >= 0.")
    return fval


def _ensure_finite_positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RetentionScorerValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval <= 0.0:
        raise RetentionScorerValidationError(f"{name} must be > 0.")
    return fval


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    if not candidate.is_symlink():
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path) -> None:
    if path.is_symlink():
        raise RetentionScorerValidationError(f"Symlink path rejected: {path}")
    for ancestor in path.parents:
        if _is_macos_private_root_symlink(ancestor):
            continue
        if ancestor.is_symlink():
            raise RetentionScorerValidationError(f"Symlink ancestor directory rejected: {ancestor}")


def _normalize_text_for_phrase_match(text: str) -> str:
    norm = text.lower().replace("\u2019", "'").replace("`", "'")
    norm = re.sub(r"[^a-z0-9'\s]+", " ", norm)
    return re.sub(r"\s+", " ", norm).strip()


def _extract_words(text: str) -> list[str]:
    return _WORD_TOKEN_RE.findall(text.replace("\u2019", "'"))


def count_english_syllables(word: str) -> int:
    """Deterministic syllable estimator for Flesch-Kincaid readability grading."""
    cleaned = re.sub(r"[^a-zA-Z]", "", word).lower()
    if not cleaned:
        # Numeric tokens like "80%" typically take ~2 spoken syllables ("eighty")
        digits = re.sub(r"\D", "", word)
        return 2 if digits else 1
    if len(cleaned) <= 3:
        return 1

    groups = _VOWEL_RUN_RE.findall(cleaned)
    count = len(groups)
    if cleaned.endswith("e") and not cleaned.endswith(("le", "ye")) and count > 1:
        count -= 1
    if cleaned.endswith(("es", "ed")) and not cleaned.endswith(("ted", "ded", "ses", "zes")) and count > 1:
        count -= 1
    return max(1, count)


def _validate_scenes(scenes: Sequence[RetentionSceneInput | Mapping[str, Any]]) -> list[RetentionSceneInput]:
    if not scenes:
        raise RetentionScorerValidationError("scenes must contain at least one scene.")

    parsed: list[RetentionSceneInput] = []
    prev_end = 0.0
    total_words = 0

    for idx, raw in enumerate(scenes):
        if isinstance(raw, RetentionSceneInput):
            sc = raw
        elif isinstance(raw, Mapping):
            try:
                sc = RetentionSceneInput.model_validate(dict(raw))
            except Exception as exc:
                raise RetentionScorerValidationError(f"Invalid scene payload at index {idx}: {exc}") from exc
        else:
            raise RetentionScorerValidationError(f"Unsupported scene type: {type(raw).__name__}")

        s_val = _ensure_finite_non_negative(sc.start_s, f"scene[{idx}].start_s")
        e_val = _ensure_finite_positive(sc.end_s, f"scene[{idx}].end_s")
        if e_val <= s_val:
            raise RetentionScorerValidationError(f"Scene {sc.scene_index} has end_s ({e_val}) <= start_s ({s_val}).")
        if idx > 0 and s_val < prev_end - 1e-9:
            raise RetentionScorerValidationError(
                f"Scene {sc.scene_index} start_s ({s_val}) overlaps previous scene end_s ({prev_end})."
            )
        prev_end = e_val

        validated_beats: list[VisualBeatCue] = []
        for b_idx, beat in enumerate(sc.visual_beats):
            ts = _ensure_finite_non_negative(beat.timestamp_s, f"scene[{idx}].visual_beats[{b_idx}].timestamp_s")
            if ts < s_val - 1e-6 or ts > e_val + 1e-6:
                raise RetentionScorerValidationError(
                    f"Visual beat timestamp ({ts}s) outside scene {sc.scene_index} [{s_val}s, {e_val}s]."
                )
            validated_beats.append(beat)

        total_words += len(_extract_words(sc.narration_text))
        parsed.append(
            RetentionSceneInput(
                scene_index=sc.scene_index,
                start_s=s_val,
                end_s=e_val,
                narration_text=sc.narration_text.strip(),
                visual_beats=sorted(validated_beats, key=lambda b: b.timestamp_s),
            )
        )

    if total_words == 0:
        raise RetentionScorerValidationError("Script contains zero spoken narration words across all scenes.")
    return parsed


def _slice_opening_words(scenes: Sequence[RetentionSceneInput], horizon_s: float) -> tuple[list[str], float]:
    """Extract spoken words estimated to fall within `[0.0s, horizon_s]`."""
    first_start = scenes[0].start_s
    last_end = scenes[-1].end_s
    effective_window = max(0.25, min(horizon_s, last_end) - min(first_start, horizon_s))
    collected: list[str] = []

    for sc in scenes:
        if sc.start_s >= horizon_s:
            break
        words = _extract_words(sc.narration_text)
        if not words:
            continue
        if sc.end_s <= horizon_s:
            collected.extend(words)
        else:
            frac = max(0.0, min(1.0, (horizon_s - sc.start_s) / (sc.end_s - sc.start_s)))
            take_n = max(1, round(len(words) * frac))
            collected.extend(words[:take_n])
    return collected, effective_window


def score_opening_hook(
    scenes: Sequence[RetentionSceneInput | Mapping[str, Any]],
    *,
    hook_window_s: float = 3.0,
    anti_intro_window_s: float = 5.0,
    max_first_beat_s: float = 1.8,
) -> OpeningHookScore:
    """Deterministically score the `[0..3s]` retention hook, pace, visual interrupt, and anti-intro clichés."""
    win_s = _ensure_finite_positive(hook_window_s, "hook_window_s")
    intro_win_s = _ensure_finite_positive(anti_intro_window_s, "anti_intro_window_s")
    beat_deadline_s = _ensure_finite_positive(max_first_beat_s, "max_first_beat_s")
    validated = _validate_scenes(scenes)

    hook_words, effective_dur_s = _slice_opening_words(validated, win_s)
    intro_words_5s, _ = _slice_opening_words(validated, intro_win_s)
    hook_text_raw = " ".join(hook_words)
    intro_norm_5s = _normalize_text_for_phrase_match(" ".join(intro_words_5s))

    matched_cliches: list[str] = []
    for phrase in _ANTI_INTRO_PHRASES:
        padded_haystack = f" {intro_norm_5s} "
        if f" {phrase} " in padded_haystack:
            matched_cliches.append(phrase)

    lower_tokens = {w.lower().strip("'%$") for w in hook_words}
    has_you = bool(lower_tokens & _SECOND_PERSON_TERMS)
    has_curiosity = bool(lower_tokens & _CURIOSITY_PARADOX_TERMS) or ("?" in validated[0].narration_text[:90])
    has_stakes = bool(lower_tokens & _STAKES_URGENCY_TERMS)
    has_numeric = bool(_NUMERIC_SIGNAL_RE.search(hook_text_raw))

    wps = len(hook_words) / effective_dur_s
    optimal_pace = 2.2 <= wps <= 3.8

    # Earliest visual interrupt > 0.05s (beat cue or early scene cut)
    interrupt_candidates: list[float] = []
    for sc in validated:
        if sc.start_s > 0.05:
            interrupt_candidates.append(sc.start_s)
        for beat in sc.visual_beats:
            if beat.timestamp_s > 0.05:
                interrupt_candidates.append(beat.timestamp_s)
    first_beat_s = min(interrupt_candidates) if interrupt_candidates else None
    has_early_interrupt = first_beat_s is not None and first_beat_s <= beat_deadline_s + 1e-9

    score = 38.0
    if has_you:
        score += 12.0
    if has_curiosity:
        score += 14.0
    if has_stakes:
        score += 10.0
    if has_numeric:
        score += 8.0

    if optimal_pace:
        score += 10.0
    elif 1.8 <= wps <= 4.3:
        score += 3.0
    else:
        score -= 10.0

    if has_early_interrupt:
        score += 12.0
    else:
        score -= 14.0

    if matched_cliches:
        score -= 28.0 + 12.0 * (len(matched_cliches) - 1)

    clamped_score = round(max(0.0, min(100.0, score)), 2)

    prescriptions: list[RewritePrescription] = []
    sc0 = validated[0]
    hook_end = min(sc0.end_s, win_s)

    if matched_cliches:
        joined_cliches = ", ".join(f"'{c}'" for c in matched_cliches)
        prescriptions.append(
            RewritePrescription(
                scene_index=sc0.scene_index,
                category="hook",
                severity="critical",
                start_s=0.0,
                end_s=round(min(sc0.end_s, intro_win_s), 3),
                issue=f"Swipe-inducing opening cliché(s) detected in first {intro_win_s:.1f}s: {joined_cliches}.",
                action="Delete channel greetings/CTAs and open directly on the core tension, paradox, or stake.",
            )
        )
    if not has_early_interrupt:
        prescriptions.append(
            RewritePrescription(
                scene_index=sc0.scene_index,
                category="hook",
                severity="critical" if clamped_score < 65.0 else "warning",
                start_s=0.0,
                end_s=round(min(sc0.end_s, beat_deadline_s), 3),
                issue=f"No visual motion/pattern-interrupt beat within first {beat_deadline_s:.1f}s.",
                action="Insert a punch-in zoom, B-roll cut, or on-screen metric graphic between 0.5s and 1.5s.",
            )
        )
    if not (has_curiosity or has_stakes or has_numeric):
        prescriptions.append(
            RewritePrescription(
                scene_index=sc0.scene_index,
                category="hook",
                severity="warning",
                start_s=0.0,
                end_s=round(hook_end, 3),
                issue="Opening 3 seconds lack a concrete curiosity gap, stake, or numeric contrast.",
                action="Anchor sentence 1 with 'you/your', a specific number, and what is at stake.",
            )
        )
    if not optimal_pace:
        prescriptions.append(
            RewritePrescription(
                scene_index=sc0.scene_index,
                category="hook",
                severity="warning",
                start_s=0.0,
                end_s=round(hook_end, 3),
                issue=f"Opening speaking pace ({wps:.2f} words/sec) outside 2.2..3.8 words/sec sweet spot.",
                action="Tighten or pad opening phrasing to 7..11 crisp words inside the first 3.0s.",
            )
        )

    return OpeningHookScore(
        score=clamped_score,
        opening_window_s=round(effective_dur_s, 4),
        opening_words_per_sec=round(wps, 3),
        optimal_pace=optimal_pace,
        first_visual_beat_s=round(first_beat_s, 4) if first_beat_s is not None else None,
        has_early_visual_interrupt=has_early_interrupt,
        has_second_person_hook=has_you,
        has_curiosity_or_paradox=has_curiosity,
        has_stakes_or_urgency=has_stakes,
        has_numeric_specificity=has_numeric,
        matched_anti_intro_phrases=matched_cliches,
        prescriptions=prescriptions,
    )


def _compute_ngram_repetition_ratio(words: Sequence[str], *, window_size: int = 28) -> float:
    lowered = [w.lower().strip("'") for w in words if w.strip("'")]
    if len(lowered) < 4:
        return 0.0
    bigrams = [(lowered[i], lowered[i + 1]) for i in range(len(lowered) - 1)]
    repeated = 0
    for idx, bg in enumerate(bigrams):
        lookback_start = max(0, idx - window_size)
        if bg in bigrams[lookback_start:idx]:
            repeated += 1
    return repeated / float(len(bigrams))


def audit_pacing_cadence(
    scenes: Sequence[RetentionSceneInput | Mapping[str, Any]],
    *,
    format_kind: FormatKind = "short",
    target_grade_level: float = 8.0,
) -> PacingCadenceAudit:
    """Audit visual pattern-interrupt cadence, static dead-air stretches, Flesch-Kincaid grade, and repetition."""
    if format_kind not in ("short", "longform"):
        raise RetentionScorerValidationError(f"Unsupported format_kind '{format_kind}'.")
    target_fk = _ensure_finite_positive(target_grade_level, "target_grade_level")
    validated = _validate_scenes(scenes)

    max_allowed_gap = 4.5 if format_kind == "short" else 12.0
    clip_start = validated[0].start_s
    clip_end = validated[-1].end_s
    total_dur = max(0.1, clip_end - clip_start)

    dead_air_findings: list[DeadAirFinding] = []
    prescriptions: list[RewritePrescription] = []
    max_stretch = 0.0
    visual_event_count = 0

    for idx, sc in enumerate(validated):
        if idx > 0:
            visual_event_count += 1
        visual_event_count += len(sc.visual_beats)

        anchors = sorted({sc.start_s, *[b.timestamp_s for b in sc.visual_beats], sc.end_s})
        for a_idx in range(len(anchors) - 1):
            seg_start = anchors[a_idx]
            seg_end = anchors[a_idx + 1]
            gap = seg_end - seg_start
            max_stretch = max(max_stretch, gap)
            if gap > max_allowed_gap + 1e-6:
                dead_air_findings.append(
                    DeadAirFinding(
                        scene_index=sc.scene_index,
                        start_s=round(seg_start, 4),
                        end_s=round(seg_end, 4),
                        gap_duration_s=round(gap, 4),
                        max_allowed_gap_s=max_allowed_gap,
                    )
                )
                prescriptions.append(
                    RewritePrescription(
                        scene_index=sc.scene_index,
                        category="pacing",
                        severity="critical" if gap > max_allowed_gap * 1.4 else "warning",
                        start_s=round(seg_start, 3),
                        end_s=round(seg_end, 3),
                        issue=(
                            f"Static visual stretch of {gap:.2f}s exceeds {max_allowed_gap:.1f}s "
                            f"{format_kind} pattern-interrupt ceiling."
                        ),
                        action=(
                            "Split scene or insert B-roll, zoom keyframe, or kinetic graphic beat "
                            f"every <= {max_allowed_gap:.1f}s."
                        ),
                    )
                )

    beats_per_min = (max(1, visual_event_count) / total_dur) * 60.0
    target_bpm = 16.0 if format_kind == "short" else 6.0

    pacing_score = 100.0
    for finding in dead_air_findings:
        excess = finding.gap_duration_s - finding.max_allowed_gap_s
        pacing_score -= min(40.0, 18.0 + excess * 4.5)
    if beats_per_min < target_bpm:
        pacing_score -= min(22.0, (target_bpm - beats_per_min) * 1.8)
    pacing_score = round(max(0.0, min(100.0, pacing_score)), 2)

    # Deterministic syllable-based Flesch-Kincaid grade level across full narration
    full_text = " ".join(sc.narration_text for sc in validated)
    all_words = _extract_words(full_text)
    sentence_splits = [s.strip() for s in re.split(r"[.!?]+", full_text) if _extract_words(s)]
    sentence_count = max(1, len(sentence_splits))
    word_count = max(1, len(all_words))
    syllable_count = sum(count_english_syllables(w) for w in all_words)

    fk_grade = max(
        0.0,
        0.39 * (word_count / float(sentence_count)) + 11.8 * (syllable_count / float(word_count)) - 15.59,
    )
    rep_ratio = _compute_ngram_repetition_ratio(all_words)

    readability_score = 100.0
    if fk_grade > target_fk:
        readability_score -= min(65.0, (fk_grade - target_fk) * 7.5)
    if rep_ratio > 0.08:
        readability_score -= min(30.0, (rep_ratio - 0.08) * 120.0)
    readability_score = round(max(0.0, min(100.0, readability_score)), 2)

    if fk_grade > target_fk + 0.5:
        # Pinpoint the scene with highest average syllables per word
        worst_sc = max(
            validated,
            key=lambda s: (
                sum(count_english_syllables(w) for w in _extract_words(s.narration_text))
                / float(max(1, len(_extract_words(s.narration_text))))
            ),
        )
        prescriptions.append(
            RewritePrescription(
                scene_index=worst_sc.scene_index,
                category="readability",
                severity="critical" if fk_grade > target_fk + 4.0 else "warning",
                start_s=round(worst_sc.start_s, 3),
                end_s=round(worst_sc.end_s, 3),
                issue=(
                    f"Flesch-Kincaid grade ({fk_grade:.1f}) exceeds viral comprehension target (<= {target_fk:.1f})."
                ),
                action="Replace multisyllabic jargon with concrete 1-2 syllable spoken words and shorter clauses.",
            )
        )

    return PacingCadenceAudit(
        pacing_score=pacing_score,
        readability_score=readability_score,
        format_kind=format_kind,
        total_duration_s=round(total_dur, 4),
        visual_beats_per_minute=round(beats_per_min, 2),
        max_static_stretch_s=round(max_stretch, 4),
        max_allowed_static_gap_s=max_allowed_gap,
        flesch_kincaid_grade=round(fk_grade, 2),
        ngram_repetition_ratio=round(rep_ratio, 4),
        dead_air_findings=dead_air_findings,
        prescriptions=prescriptions,
    )


def score_short_loop_seam(
    scenes: Sequence[RetentionSceneInput | Mapping[str, Any]],
    *,
    format_kind: FormatKind = "short",
    clip_total_duration_s: float | None = None,
    max_trailing_silence_s: float = 0.150,
) -> LoopSeamScore:
    """Analyze the final 2.5s -> word 0 infinite-replay loop seam and <=150ms tail-silence gate."""
    if format_kind not in ("short", "longform"):
        raise RetentionScorerValidationError(f"Unsupported format_kind '{format_kind}'.")
    max_tail_s = _ensure_finite_non_negative(max_trailing_silence_s, "max_trailing_silence_s")
    validated = _validate_scenes(scenes)

    first_words = _extract_words(validated[0].narration_text)
    opening_word_0 = first_words[0] if first_words else ""
    last_scene = validated[-1]
    audio_end_s = last_scene.end_s
    resolved_clip_dur = (
        _ensure_finite_positive(clip_total_duration_s, "clip_total_duration_s")
        if clip_total_duration_s is not None
        else audio_end_s
    )
    if resolved_clip_dur < audio_end_s - 1e-6:
        raise RetentionScorerValidationError(
            f"clip_total_duration_s ({resolved_clip_dur}s) cannot be shorter than final scene end_s ({audio_end_s}s)."
        )
    trailing_silence = max(0.0, resolved_clip_dur - audio_end_s)

    if format_kind == "longform":
        return LoopSeamScore(
            applicable=False,
            score=100.0,
            closing_excerpt="",
            opening_first_word=opening_word_0,
            has_open_connector=False,
            matched_hard_outros=[],
            trailing_silence_s=round(trailing_silence, 6),
            max_trailing_silence_s=max_tail_s,
            prescriptions=[],
        )

    # Gather words from final 2.5s window
    seam_horizon_start = max(0.0, audio_end_s - 2.5)
    closing_words: list[str] = []
    for sc in validated:
        if sc.end_s <= seam_horizon_start:
            continue
        words = _extract_words(sc.narration_text)
        if not words:
            continue
        if sc.start_s >= seam_horizon_start:
            closing_words.extend(words)
        else:
            frac_tail = max(0.0, min(1.0, (sc.end_s - seam_horizon_start) / (sc.end_s - sc.start_s)))
            keep_n = max(1, round(len(words) * frac_tail))
            closing_words.extend(words[-keep_n:])

    closing_raw = last_scene.narration_text.strip()
    closing_excerpt = " ".join(closing_words[-14:])
    norm_closing = _normalize_text_for_phrase_match(closing_raw)
    padded_closing = f" {norm_closing} "

    matched_outros: list[str] = []
    for phrase in _HARD_OUTRO_PHRASES:
        if f" {phrase} " in padded_closing:
            matched_outros.append(phrase)

    has_connector = any(
        norm_closing.endswith(conn) or f" {conn} " in f" {' '.join(norm_closing.split()[-7:])} "
        for conn in _OPEN_LOOP_CONNECTORS
    ) or closing_raw.endswith(("...", "—", ","))

    ends_clean_unpunctuated = bool(closing_raw) and closing_raw[-1] not in ".!?"

    score = 72.0
    if has_connector:
        score += 24.0
    elif ends_clean_unpunctuated:
        score += 10.0

    if trailing_silence <= max_tail_s + 1e-9:
        score += 4.0
    else:
        excess_s = trailing_silence - max_tail_s
        score -= min(38.0, 16.0 + excess_s * 45.0)

    if matched_outros:
        score -= 42.0 + 10.0 * (len(matched_outros) - 1)

    clamped = round(max(0.0, min(100.0, score)), 2)

    prescriptions: list[RewritePrescription] = []
    seam_start = round(max(last_scene.start_s, seam_horizon_start), 3)
    if matched_outros:
        outro_list = ", ".join(f"'{o}'" for o in matched_outros)
        prescriptions.append(
            RewritePrescription(
                scene_index=last_scene.scene_index,
                category="loop_seam",
                severity="critical",
                start_s=seam_start,
                end_s=round(audio_end_s, 3),
                issue=f"Hard sign-off phrase(s) trigger immediate viewer swipe-away: {outro_list}.",
                action=(
                    f"Cut sign-off and end mid-bridge ('and that's why', 'which means') "
                    f"leading syntactically into '{opening_word_0}'."
                ),
            )
        )
    elif not has_connector:
        prescriptions.append(
            RewritePrescription(
                scene_index=last_scene.scene_index,
                category="loop_seam",
                severity="warning",
                start_s=seam_start,
                end_s=round(audio_end_s, 3),
                issue="Closing beat ends on a full stop without an infinite-loop bridge into frame 0.",
                action=f"End final clause with an open connector bridging directly into '{opening_word_0}'.",
            )
        )

    if trailing_silence > max_tail_s + 1e-9:
        prescriptions.append(
            RewritePrescription(
                scene_index=last_scene.scene_index,
                category="loop_seam",
                severity="critical" if trailing_silence > 0.35 else "warning",
                start_s=round(audio_end_s, 3),
                end_s=round(resolved_clip_dur, 3),
                issue=(
                    f"Trailing tail silence ({trailing_silence * 1000:.0f}ms) exceeds "
                    f"{max_tail_s * 1000:.0f}ms seamless loop ceiling."
                ),
                action=f"Trim tail pad so audio-to-frame-0 replay gap is <= {max_tail_s * 1000:.0f}ms.",
            )
        )

    return LoopSeamScore(
        applicable=True,
        score=clamped,
        closing_excerpt=closing_excerpt,
        opening_first_word=opening_word_0,
        has_open_connector=has_connector,
        matched_hard_outros=matched_outros,
        trailing_silence_s=round(trailing_silence, 6),
        max_trailing_silence_s=max_tail_s,
        prescriptions=prescriptions,
    )


def evaluate_script_retention(
    scenes: Sequence[RetentionSceneInput | Mapping[str, Any]],
    *,
    format_kind: FormatKind = "short",
    clip_total_duration_s: float | None = None,
    min_overall_score: float = 75.0,
) -> RetentionReadinessReport:
    """Compute composite `0..100` pre-render viral retention score, prescriptions, and spend-gate verdict."""
    min_bar = _ensure_finite_non_negative(min_overall_score, "min_overall_score")
    if min_bar > 100.0:
        raise RetentionScorerValidationError("min_overall_score must be <= 100.0.")

    hook = score_opening_hook(scenes)
    pacing = audit_pacing_cadence(scenes, format_kind=format_kind)
    seam = score_short_loop_seam(
        scenes,
        format_kind=format_kind,
        clip_total_duration_s=clip_total_duration_s,
    )

    if format_kind == "short":
        overall = 0.38 * hook.score + 0.27 * pacing.pacing_score + 0.15 * pacing.readability_score + 0.20 * seam.score
    else:
        overall = 0.38 * hook.score + 0.37 * pacing.pacing_score + 0.25 * pacing.readability_score

    overall_rounded = round(max(0.0, min(100.0, overall)), 2)
    verdict: RetentionVerdict = "PASS" if overall_rounded >= min_bar else "NEEDS_REWRITE"

    all_prescriptions = [*hook.prescriptions, *pacing.prescriptions, *seam.prescriptions]
    all_prescriptions.sort(key=lambda p: (0 if p.severity == "critical" else 1, p.start_s, p.scene_index))

    return RetentionReadinessReport(
        format_kind=format_kind,
        overall_score=overall_rounded,
        min_overall_score=min_bar,
        verdict=verdict,
        hook_score=hook.score,
        pacing_score=pacing.pacing_score,
        readability_score=pacing.readability_score,
        loop_seam_score=seam.score,
        hook=hook,
        pacing=pacing,
        loop_seam=seam,
        prescriptions=all_prescriptions,
    )


def _coerce_secret(signing_secret: str | bytes) -> bytes:
    raw = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else bytes(signing_secret)
    if len(raw) < 16:
        raise RetentionScorerValidationError("signing_secret must be at least 16 bytes.")
    return raw


def _canonical_receipt_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    project_id: str,
    script_id: str,
    format_kind: FormatKind,
    overall_score: float,
    min_overall_score: float,
    verdict: RetentionVerdict,
    report_sha256: str,
    created_at: str,
) -> bytes:
    payload = {
        "receipt_id": receipt_id,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "script_id": script_id,
        "format_kind": format_kind,
        "overall_score": round(float(overall_score), 2),
        "min_overall_score": round(float(min_overall_score), 2),
        "verdict": verdict,
        "report_sha256": report_sha256,
        "created_at": created_at,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _report_sha256(report: RetentionReadinessReport) -> str:
    canonical_report = json.dumps(
        report.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical_report).hexdigest()


def verify_retention_receipt(receipt: RetentionScoreReceipt, *, signing_secret: str | bytes) -> bool:
    """Verify HMAC-SHA256 signature and report digest of a `RetentionScoreReceipt` (`422` on tamper)."""
    secret_bytes = _coerce_secret(signing_secret)
    actual_report_hash = _report_sha256(receipt.report)
    if not hmac.compare_digest(actual_report_hash, receipt.report_sha256):
        raise RetentionScorerValidationError(f"Report SHA-256 mismatch on retention receipt '{receipt.receipt_id}'.")
    canonical = _canonical_receipt_bytes(
        receipt_id=receipt.receipt_id,
        tenant_id=receipt.tenant_id,
        project_id=receipt.project_id,
        script_id=receipt.script_id,
        format_kind=receipt.format_kind,
        overall_score=receipt.overall_score,
        min_overall_score=receipt.min_overall_score,
        verdict=receipt.verdict,
        report_sha256=receipt.report_sha256,
        created_at=receipt.created_at,
    )
    expected_sig = hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, receipt.signature_hex):
        raise RetentionScorerValidationError(
            f"HMAC-SHA256 signature verification failed for retention receipt '{receipt.receipt_id}'."
        )
    return True


class RetentionScoreStore:
    """SQLite WAL store for signed `RetentionScoreReceipt` records with strict tenant isolation."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        target = Path(db_path)
        _reject_symlink_chain(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_chain(target.parent)

        self._db_path = target
        self._signing_key = _coerce_secret(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"RetentionScoreStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        _reject_symlink_chain(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def inspect_pragmas(self) -> dict[str, int | str]:
        with self._connect() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        return {
            "journal_mode": journal_mode,
            "busy_timeout": busy_timeout,
            "foreign_keys": foreign_keys,
        }

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS retention_score_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    script_id TEXT NOT NULL,
                    format_kind TEXT NOT NULL,
                    overall_score REAL NOT NULL,
                    min_overall_score REAL NOT NULL,
                    verdict TEXT NOT NULL,
                    report_sha256 TEXT NOT NULL,
                    report_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hex TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_retention_scores_tenant_created
                ON retention_score_receipts (tenant_id, created_at DESC);
                """
            )
            conn.commit()

    @staticmethod
    def _clean_id(value: str, field_name: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 128:
            raise RetentionScorerValidationError(f"{field_name} must be 1..128 non-empty characters.")
        return cleaned

    def save_evaluation(
        self,
        *,
        tenant_id: str,
        project_id: str,
        script_id: str,
        report: RetentionReadinessReport,
        receipt_id: str | None = None,
    ) -> RetentionScoreReceipt:
        t_id = self._clean_id(tenant_id, "tenant_id")
        p_id = self._clean_id(project_id, "project_id")
        s_id = self._clean_id(script_id, "script_id")
        r_id = self._clean_id(receipt_id or f"rsr_{uuid.uuid4().hex}", "receipt_id")
        created_at = datetime.now(UTC).isoformat()

        rep_dict = report.model_dump(mode="json")
        rep_json = json.dumps(rep_dict, sort_keys=True, separators=(",", ":"))
        rep_hash = hashlib.sha256(rep_json.encode("utf-8")).hexdigest()

        canonical = _canonical_receipt_bytes(
            receipt_id=r_id,
            tenant_id=t_id,
            project_id=p_id,
            script_id=s_id,
            format_kind=report.format_kind,
            overall_score=report.overall_score,
            min_overall_score=report.min_overall_score,
            verdict=report.verdict,
            report_sha256=rep_hash,
            created_at=created_at,
        )
        sig_hex = hmac.new(self._signing_key, canonical, hashlib.sha256).hexdigest()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT tenant_id FROM retention_score_receipts WHERE receipt_id = ?",
                (r_id,),
            ).fetchone()
            if existing is not None and str(existing["tenant_id"]) != t_id:
                raise RetentionScoreNotFoundError(f"Retention receipt '{r_id}' not found.")
            conn.execute(
                """
                INSERT OR REPLACE INTO retention_score_receipts (
                    receipt_id, tenant_id, project_id, script_id, format_kind,
                    overall_score, min_overall_score, verdict, report_sha256,
                    report_json, created_at, signature_hex
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r_id,
                    t_id,
                    p_id,
                    s_id,
                    report.format_kind,
                    float(report.overall_score),
                    float(report.min_overall_score),
                    report.verdict,
                    rep_hash,
                    rep_json,
                    created_at,
                    sig_hex,
                ),
            )
            conn.commit()

        return RetentionScoreReceipt(
            receipt_id=r_id,
            tenant_id=t_id,
            project_id=p_id,
            script_id=s_id,
            format_kind=report.format_kind,
            overall_score=report.overall_score,
            min_overall_score=report.min_overall_score,
            verdict=report.verdict,
            report_sha256=rep_hash,
            report=report,
            created_at=created_at,
            signature_hex=sig_hex,
        )

    def _row_to_receipt(self, row: sqlite3.Row) -> RetentionScoreReceipt:
        try:
            parsed_report = RetentionReadinessReport.model_validate(json.loads(str(row["report_json"])))
        except Exception as exc:
            raise RetentionScorerValidationError(f"Corrupted report_json in stored receipt: {exc}") from exc

        fmt = str(row["format_kind"])
        verd = str(row["verdict"])
        if fmt not in ("short", "longform") or verd not in ("PASS", "NEEDS_REWRITE"):
            raise RetentionScorerValidationError("Tampered enum column in retention receipt.")

        receipt = RetentionScoreReceipt(
            receipt_id=str(row["receipt_id"]),
            tenant_id=str(row["tenant_id"]),
            project_id=str(row["project_id"]),
            script_id=str(row["script_id"]),
            format_kind=fmt,
            overall_score=float(row["overall_score"]),
            min_overall_score=float(row["min_overall_score"]),
            verdict=verd,
            report_sha256=str(row["report_sha256"]),
            report=parsed_report,
            created_at=str(row["created_at"]),
            signature_hex=str(row["signature_hex"]),
        )
        verify_retention_receipt(receipt, signing_secret=self._signing_key)
        return receipt

    def get_receipt(self, tenant_id: str, receipt_id: str) -> RetentionScoreReceipt:
        t_id = self._clean_id(tenant_id, "tenant_id")
        r_id = self._clean_id(receipt_id, "receipt_id")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT receipt_id, tenant_id, project_id, script_id, format_kind,
                       overall_score, min_overall_score, verdict, report_sha256,
                       report_json, created_at, signature_hex
                FROM retention_score_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (r_id, t_id),
            ).fetchone()
        if row is None:
            raise RetentionScoreNotFoundError(f"Retention score receipt '{r_id}' not found.")
        return self._row_to_receipt(row)

    def list_receipts(self, tenant_id: str, *, limit: int = 50) -> list[RetentionScoreReceipt]:
        t_id = self._clean_id(tenant_id, "tenant_id")
        if limit < 1 or limit > 500:
            raise RetentionScorerValidationError("limit must be between 1 and 500.")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT receipt_id, tenant_id, project_id, script_id, format_kind,
                       overall_score, min_overall_score, verdict, report_sha256,
                       report_json, created_at, signature_hex
                FROM retention_score_receipts
                WHERE tenant_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (t_id, limit),
            ).fetchall()
        return [self._row_to_receipt(r) for r in rows]
