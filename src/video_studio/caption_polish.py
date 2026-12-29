from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import unicodedata
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

AspectRatio = Literal["9:16", "16:9"]
ScrubPolicyMode = Literal["mask_middle", "euphemism", "reject"]

_ASS_COLOR_RE = re.compile(r"^&H[0-9A-Fa-f]{8}$")
_VOWEL_GROUP_RE = re.compile(r"[aeiouy]+", re.IGNORECASE)
_TERMINAL_PUNCT = frozenset({".", "?", "!"})
_CLAUSE_PUNCT = frozenset({",", ";", ":"})
_OUTER_STRIP_CHARS = ".,!?;:\"'()[]…—-"

_FUNCTION_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "but",
        "by",
        "for",
        "from",
        "in",
        "into",
        "nor",
        "of",
        "on",
        "onto",
        "or",
        "so",
        "the",
        "to",
        "with",
    }
)

_CONFUSABLE_CHAR_MAP: dict[str, str] = {
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "8": "b",
    "@": "a",
    "$": "s",
    "!": "i",
    # Common Cyrillic / Greek homoglyphs used in evasion captions
    "\u0430": "a",  # Cyrillic а
    "\u0435": "e",  # Cyrillic е
    "\u0456": "i",  # Cyrillic і
    "\u043e": "o",  # Cyrillic о
    "\u0440": "p",  # Cyrillic р
    "\u0441": "c",  # Cyrillic с
    "\u0443": "y",  # Cyrillic у
    "\u0445": "x",  # Cyrillic х
    "\u03b1": "a",  # Greek α
    "\u03b5": "e",  # Greek ε
    "\u03bf": "o",  # Greek ο
}

_DEFAULT_UNSAFE_TERMS = frozenset(
    {
        "asshole",
        "bastard",
        "bitch",
        "bullshit",
        "crap",
        "damn",
        "dick",
        "fuck",
        "hell",
        "piss",
        "shit",
        "slut",
    }
)

_DEFAULT_EUPHEMISMS: dict[str, str] = {
    "asshole": "jerk",
    "bastard": "rascal",
    "bitch": "jerk",
    "bullshit": "nonsense",
    "crap": "crud",
    "damn": "darn",
    "dick": "jerk",
    "fuck": "fudge",
    "hell": "heck",
    "piss": "tick",
    "shit": "shoot",
    "slut": "jerk",
}


class CaptionPolishValidationError(ValueError):
    """Raised when caption timing, brand-safety policy, path safety, or integrity checks fail."""

    status_code: int = 422

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class CaptionPolishNotFoundError(LookupError):
    """Raised when a caption polish receipt is missing or belongs to another tenant."""

    status_code: int = 404

    def __init__(self, detail: str, *, status_code: int = 404) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class RawWordToken(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word: str
    start_s: float | None = None
    end_s: float | None = None
    confidence: float = 1.0
    speaker: str | None = None


class AlignedWord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    word: str
    start_s: float
    end_s: float
    confidence: float
    needs_review: bool = False
    repaired: bool = False
    interpolated: bool = False
    speaker: str | None = None


class AlignmentReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    words: list[AlignedWord]
    total_duration_s: float
    min_word_duration_s: float
    low_confidence_threshold: float
    repaired_count: int
    interpolated_count: int
    low_confidence_words: list[AlignedWord] = Field(default_factory=list)
    review_required: bool = False


class KaraokeCue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue_index: int
    start_s: float
    end_s: float
    lines: list[str]
    words: list[AlignedWord]
    char_count: int
    max_line_chars: int
    cps: float
    needs_review: bool = False


class BrandSafetyFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_index: int
    cue_index: int | None = None
    original_word: str
    normalized_token: str
    matched_term: str
    replacement_word: str
    start_s: float
    end_s: float
    policy_action: Literal["masked", "euphemism", "rejected"]


class MonetizationScrubResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    words: list[AlignedWord]
    findings: list[BrandSafetyFinding] = Field(default_factory=list)
    policy_mode: ScrubPolicyMode
    scrubbed_count: int = 0


class AssFfmpegProbeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ffmpeg_available: bool
    libass_filter_available: bool
    mode: Literal["libass_burn_in", "ass_stream_mux_fallback", "skipped_no_ffmpeg"]
    passed: bool
    output_path: str | None = None
    output_bytes: int = 0
    command: list[str] = Field(default_factory=list)
    detail: str = ""


class CaptionPolishReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_id: str
    tenant_id: str
    project_id: str
    aspect_ratio: AspectRatio
    policy_mode: ScrubPolicyMode
    word_count: int
    cue_count: int
    scrubbed_count: int
    review_required: bool
    ass_sha256: str
    webvtt_sha256: str
    srt_sha256: str
    findings: list[BrandSafetyFinding] = Field(default_factory=list)
    created_at: str
    signature_hex: str


class CaptionPolishBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alignment: AlignmentReport
    scrub_result: MonetizationScrubResult
    cues: list[KaraokeCue]
    ass_text: str
    webvtt_text: str
    srt_text: str
    receipt: CaptionPolishReceipt | None = None


def _ensure_finite_positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise CaptionPolishValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval <= 0.0:
        raise CaptionPolishValidationError(f"{name} must be > 0.")
    return fval


def _ensure_finite_non_negative(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise CaptionPolishValidationError(f"{name} must be a finite number.")
    fval = float(value)
    if fval < 0.0:
        raise CaptionPolishValidationError(f"{name} must be >= 0.")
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
        raise CaptionPolishValidationError(f"Symlink path rejected: {path}")
    for ancestor in path.parents:
        if _is_macos_private_root_symlink(ancestor):
            continue
        if ancestor.is_symlink():
            raise CaptionPolishValidationError(f"Symlink ancestor directory rejected: {ancestor}")


def write_subtitle_file_safe(path: Path | str, content: str) -> Path:
    """Write subtitle output safely, rejecting symlinks via O_NOFOLLOW + ancestor checks."""
    target = Path(path)
    _reject_symlink_chain(target)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_chain(parent)

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags |= nofollow
    try:
        fd = os.open(target, flags, 0o644)
    except OSError as exc:
        raise CaptionPolishValidationError(f"Unsafe or unwriteable subtitle path '{target}': {exc}") from exc

    data = content.encode("utf-8")
    try:
        total = 0
        while total < len(data):
            written = os.write(fd, data[total:])
            if written <= 0:
                raise CaptionPolishValidationError(f"Short write to subtitle file '{target}'.")
            total += written
    finally:
        os.close(fd)
    return target


def read_subtitle_file_safe(path: Path | str, *, max_bytes: int = 4 * 1024 * 1024) -> str:
    """Read a subtitle file safely without following symlinks."""
    target = Path(path)
    _reject_symlink_chain(target)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise CaptionPolishValidationError(f"Unsafe or unreadable subtitle path '{target}': {exc}") from exc
    try:
        raw = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise CaptionPolishValidationError(f"Subtitle file exceeds {max_bytes} byte cap.")
    return raw.decode("utf-8")


def _clean_word_surface(word: str) -> str:
    # Collapse internal whitespace/newlines to keep single-token integrity without dropping printable text
    collapsed = re.sub(r"[\r\n\t]+", " ", word).strip()
    collapsed = re.sub(r" {2,}", " ", collapsed)
    if not collapsed:
        raise CaptionPolishValidationError("Word token cannot be empty or whitespace-only.")
    return collapsed


def estimate_word_timing_weight(word: str) -> float:
    """Estimate relative spoken duration weight using grapheme count, syllable clusters, and punctuation."""
    stripped = "".join(ch for ch in word if not ch.isspace() and unicodedata.category(ch) != "Cf")
    alpha_only = "".join(ch for ch in stripped if ch.isalnum())
    grapheme_len = max(1, len(alpha_only) or len(stripped))
    syllables = max(1, len(_VOWEL_GROUP_RE.findall(alpha_only)))
    punct_bonus = (
        0.35
        if stripped and stripped[-1] in _TERMINAL_PUNCT
        else (0.18 if stripped and stripped[-1] in _CLAUSE_PUNCT else 0.0)
    )
    return float(grapheme_len) * 0.65 + float(syllables) * 0.85 + punct_bonus


def align_word_timestamps(
    tokens: Sequence[RawWordToken | Mapping[str, Any]],
    *,
    total_duration_s: float,
    min_word_duration_s: float = 0.06,
    low_confidence_threshold: float = 0.65,
    max_inversion_repair_s: float = 0.08,
) -> AlignmentReport:
    """Monotonically align noisy ASR word timestamps, interpolate gaps, and eliminate overlaps."""
    total_dur = _ensure_finite_positive(total_duration_s, "total_duration_s")
    min_dur = _ensure_finite_positive(min_word_duration_s, "min_word_duration_s")
    low_conf = _ensure_finite_non_negative(low_confidence_threshold, "low_confidence_threshold")
    max_inv = _ensure_finite_non_negative(max_inversion_repair_s, "max_inversion_repair_s")
    if low_conf > 1.0:
        raise CaptionPolishValidationError("low_confidence_threshold must be <= 1.0.")
    if not tokens:
        raise CaptionPolishValidationError("tokens must contain at least one word.")

    parsed: list[RawWordToken] = []
    for raw in tokens:
        if isinstance(raw, RawWordToken):
            tok = raw
        elif isinstance(raw, Mapping):
            try:
                tok = RawWordToken.model_validate(dict(raw))
            except Exception as exc:
                raise CaptionPolishValidationError(f"Invalid word token payload: {exc}") from exc
        else:
            raise CaptionPolishValidationError(f"Unsupported token type: {type(raw).__name__}")
        cleaned_word = _clean_word_surface(tok.word)
        conf = _ensure_finite_non_negative(tok.confidence, "confidence")
        if conf > 1.0:
            raise CaptionPolishValidationError("confidence must be <= 1.0.")
        if tok.start_s is not None:
            _ensure_finite_non_negative(tok.start_s, "start_s")
            if tok.start_s > total_dur + max_inv:
                raise CaptionPolishValidationError(
                    f"Word '{cleaned_word}' start_s ({tok.start_s}) exceeds total_duration_s ({total_dur})."
                )
        if tok.end_s is not None:
            _ensure_finite_non_negative(tok.end_s, "end_s")
            if tok.end_s > total_dur + max_inv:
                raise CaptionPolishValidationError(
                    f"Word '{cleaned_word}' end_s ({tok.end_s}) exceeds total_duration_s ({total_dur})."
                )
        if tok.start_s is not None and tok.end_s is not None:
            inversion = tok.start_s - tok.end_s
            if inversion > max_inv:
                raise CaptionPolishValidationError(
                    f"Word '{cleaned_word}' has unrepairable timestamp inversion "
                    f"(start_s={tok.start_s}, end_s={tok.end_s})."
                )
        parsed.append(
            RawWordToken(
                word=cleaned_word,
                start_s=tok.start_s,
                end_s=tok.end_s,
                confidence=conf,
                speaker=tok.speaker,
            )
        )

    n = len(parsed)
    if n * min_dur > total_dur + 1e-9:
        raise CaptionPolishValidationError(
            f"total_duration_s ({total_dur}s) is too short to fit {n} words at min_word_duration_s={min_dur}s."
        )

    starts: list[float | None] = [t.start_s for t in parsed]
    ends: list[float | None] = [t.end_s for t in parsed]
    repaired_flags = [False] * n
    interpolated_flags = [False] * n

    # Normalize partial-anchor tokens (one side missing) before block interpolation
    for idx in range(n):
        s_val, e_val = starts[idx], ends[idx]
        if s_val is not None and e_val is None:
            ends[idx] = min(total_dur, s_val + min_dur)
            interpolated_flags[idx] = True
        elif s_val is None and e_val is not None:
            starts[idx] = max(0.0, e_val - min_dur)
            interpolated_flags[idx] = True
        elif s_val is not None and e_val is not None and e_val < s_val + min_dur - 1e-12:
            ends[idx] = min(total_dur, s_val + min_dur)
            repaired_flags[idx] = True

    # Interpolate contiguous runs of missing spans proportionally by grapheme/syllable weight
    idx = 0
    while idx < n:
        if starts[idx] is not None and ends[idx] is not None:
            idx += 1
            continue
        run_start = idx
        while idx < n and (starts[idx] is None or ends[idx] is None):
            idx += 1
        run_end = idx  # exclusive

        left_bound = float(ends[run_start - 1]) if run_start > 0 and ends[run_start - 1] is not None else 0.0
        right_bound = float(starts[run_end]) if run_end < n and starts[run_end] is not None else total_dur
        run_len = run_end - run_start
        span_available = max(run_len * min_dur, right_bound - left_bound)
        weights = [estimate_word_timing_weight(parsed[k].word) for k in range(run_start, run_end)]
        weight_sum = sum(weights) or float(run_len)
        extra_budget = max(0.0, span_available - (run_len * min_dur))

        cursor = left_bound
        for offset, k in enumerate(range(run_start, run_end)):
            alloc = min_dur + extra_budget * (weights[offset] / weight_sum)
            starts[k] = cursor
            cursor = cursor + alloc
            ends[k] = cursor
            interpolated_flags[k] = True

    # Monotonic zero-overlap forward + backward projection within [0.0, total_duration_s]
    f_starts = [0.0] * n
    f_ends = [0.0] * n
    prev_end = 0.0
    for i in range(n):
        raw_s = float(starts[i] if starts[i] is not None else prev_end)
        raw_e = float(ends[i] if ends[i] is not None else raw_s + min_dur)
        clamped_s = max(prev_end, min(raw_s, total_dur))
        if abs(clamped_s - raw_s) > 1e-9 and not interpolated_flags[i]:
            repaired_flags[i] = True
        clamped_e = max(clamped_s + min_dur, raw_e)
        if abs(clamped_e - raw_e) > 1e-9 and not interpolated_flags[i]:
            repaired_flags[i] = True
        f_starts[i] = clamped_s
        f_ends[i] = clamped_e
        prev_end = clamped_e

    # Backward pass if the tail overflowed total_duration_s
    if f_ends[-1] > total_dur + 1e-12:
        next_start = total_dur
        for i in range(n - 1, -1, -1):
            if f_ends[i] > next_start + 1e-12:
                f_ends[i] = next_start
                if not interpolated_flags[i]:
                    repaired_flags[i] = True
            if f_ends[i] - f_starts[i] < min_dur - 1e-12:
                f_starts[i] = max(0.0, f_ends[i] - min_dur)
                if not interpolated_flags[i]:
                    repaired_flags[i] = True
            next_start = f_starts[i]

        # Final forward tighten to guarantee non-overlap from 0.0
        cursor = 0.0
        for i in range(n):
            if f_starts[i] < cursor - 1e-12:
                f_starts[i] = cursor
            if f_ends[i] < f_starts[i] + min_dur - 1e-12:
                f_ends[i] = min(total_dur, f_starts[i] + min_dur)
            cursor = f_ends[i]

    aligned_words: list[AlignedWord] = []
    low_conf_words: list[AlignedWord] = []
    repaired_count = 0
    interpolated_count = 0

    for i, tok in enumerate(parsed):
        needs_rev = tok.confidence < low_conf
        rep = repaired_flags[i]
        interp = interpolated_flags[i]
        if rep:
            repaired_count += 1
        if interp:
            interpolated_count += 1
        aw = AlignedWord(
            index=i,
            word=tok.word,
            start_s=round(f_starts[i], 6),
            end_s=round(f_ends[i], 6),
            confidence=tok.confidence,
            needs_review=needs_rev,
            repaired=rep,
            interpolated=interp,
            speaker=tok.speaker,
        )
        aligned_words.append(aw)
        if needs_rev:
            low_conf_words.append(aw)

    return AlignmentReport(
        words=aligned_words,
        total_duration_s=total_dur,
        min_word_duration_s=min_dur,
        low_confidence_threshold=low_conf,
        repaired_count=repaired_count,
        interpolated_count=interpolated_count,
        low_confidence_words=low_conf_words,
        review_required=bool(low_conf_words),
    )


def _strip_word_punct_lower(word: str) -> str:
    return word.strip(_OUTER_STRIP_CHARS).lower()


def balance_two_line_break(
    words: Sequence[str],
    *,
    max_chars_per_line: int = 20,
    max_lines: int = 2,
) -> list[str]:
    """Wrap cue words into 1 or 2 balanced lines without orphan wraps or stranded function words."""
    if max_chars_per_line < 4:
        raise CaptionPolishValidationError("max_chars_per_line must be >= 4.")
    if max_lines not in (1, 2):
        raise CaptionPolishValidationError("max_lines must be 1 or 2.")
    clean = [w.strip() for w in words if w.strip()]
    if not clean:
        raise CaptionPolishValidationError("Cannot break empty word sequence into lines.")

    joined = " ".join(clean)
    if max_lines == 1 or len(joined) <= max_chars_per_line or len(clean) == 1:
        return [joined]

    best_lines: list[str] | None = None
    best_score = float("inf")

    for split_idx in range(1, len(clean)):
        line1 = " ".join(clean[:split_idx])
        line2 = " ".join(clean[split_idx:])
        valid_len = len(line1) <= max_chars_per_line and len(line2) <= max_chars_per_line
        overflow_penalty = 0.0
        if not valid_len:
            overflow_penalty = (
                10_000.0 + (max(0, len(line1) - max_chars_per_line) + max(0, len(line2) - max_chars_per_line)) * 200.0
            )

        imbalance = abs(len(line1) - len(line2)) * 1.5
        orphan_penalty = 50.0 if (len(line1) <= 3 or len(line2) <= 3) else 0.0

        last_line1_token = _strip_word_punct_lower(clean[split_idx - 1])
        stranded_penalty = 18.0 if last_line1_token in _FUNCTION_WORDS else 0.0

        raw_end = clean[split_idx - 1]
        punct_bonus = -8.0 if raw_end and raw_end[-1] in (_TERMINAL_PUNCT | _CLAUSE_PUNCT) else 0.0

        score = overflow_penalty + imbalance + orphan_penalty + stranded_penalty + punct_bonus
        if score < best_score:
            best_score = score
            best_lines = [line1, line2]

    assert best_lines is not None
    return best_lines


def _fits_line_constraints(words: Sequence[AlignedWord], max_cpl: int, max_lines: int) -> bool:
    if len(words) <= 1:
        return True
    lines = balance_two_line_break([w.word for w in words], max_chars_per_line=max_cpl, max_lines=max_lines)
    return len(lines) <= max_lines and all(len(line) <= max_cpl for line in lines)


def segment_karaoke_cues(
    aligned: AlignmentReport | Sequence[AlignedWord | Mapping[str, Any]],
    *,
    aspect_ratio: AspectRatio = "9:16",
    max_chars_per_line: int | None = None,
    max_lines: int = 2,
    max_chars_per_second: float = 20.0,
    min_cue_duration_s: float = 0.6,
    max_cue_duration_s: float = 4.0,
    pause_gap_threshold_s: float = 0.35,
    total_duration_s: float | None = None,
) -> list[KaraokeCue]:
    """Segment aligned words into balanced broadcast/Shorts karaoke cues."""
    if aspect_ratio not in ("9:16", "16:9"):
        raise CaptionPolishValidationError(f"Unsupported aspect_ratio '{aspect_ratio}'.")
    cpl = max_chars_per_line if max_chars_per_line is not None else (20 if aspect_ratio == "9:16" else 32)
    if cpl < 4:
        raise CaptionPolishValidationError("max_chars_per_line must be >= 4.")
    if max_lines not in (1, 2):
        raise CaptionPolishValidationError("max_lines must be 1 or 2.")

    max_cps = _ensure_finite_positive(max_chars_per_second, "max_chars_per_second")
    min_cue_dur = _ensure_finite_positive(min_cue_duration_s, "min_cue_duration_s")
    max_cue_dur = _ensure_finite_positive(max_cue_duration_s, "max_cue_duration_s")
    pause_gap = _ensure_finite_non_negative(pause_gap_threshold_s, "pause_gap_threshold_s")
    if min_cue_dur > max_cue_dur:
        raise CaptionPolishValidationError("min_cue_duration_s cannot exceed max_cue_duration_s.")

    if isinstance(aligned, AlignmentReport):
        words = list(aligned.words)
        inferred_total_dur = aligned.total_duration_s
    else:
        words = [w if isinstance(w, AlignedWord) else AlignedWord.model_validate(dict(w)) for w in aligned]
        if not words:
            raise CaptionPolishValidationError("Cannot segment empty aligned word list.")
        inferred_total_dur = words[-1].end_s

    if not words:
        raise CaptionPolishValidationError("Cannot segment empty aligned word list.")

    clip_total_dur = (
        _ensure_finite_positive(total_duration_s, "total_duration_s")
        if total_duration_s is not None
        else max(inferred_total_dur, words[-1].end_s)
    )

    groups: list[list[AlignedWord]] = []
    current: list[AlignedWord] = []

    for idx, word in enumerate(words):
        if not current:
            current.append(word)
            continue

        candidate = [*current, word]
        cand_raw_dur = candidate[-1].end_s - candidate[0].start_s
        fits_cpl = _fits_line_constraints(candidate, cpl, max_lines)
        fits_max_dur = cand_raw_dur <= max_cue_dur + 1e-9

        prev_word = current[-1]
        gap_before = word.start_s - prev_word.end_s
        cur_raw_dur = prev_word.end_s - current[0].start_s
        prev_has_terminal = bool(prev_word.word and prev_word.word[-1] in _TERMINAL_PUNCT)
        prev_has_clause = bool(prev_word.word and prev_word.word[-1] in _CLAUSE_PUNCT)

        if not fits_cpl or not fits_max_dur:
            groups.append(current)
            current = [word]
            continue

        if gap_before >= pause_gap:
            groups.append(current)
            current = [word]
            continue

        if prev_has_terminal and cur_raw_dur >= min_cue_dur * 0.75:
            groups.append(current)
            current = [word]
            continue

        if prev_has_clause and cur_raw_dur >= min_cue_dur and len(current) >= 3:
            groups.append(current)
            current = [word]
            continue

        # Also check CPS pressure: if current cue already has >= 2 words and adding another word
        # with zero available gap before idx+1 would push CPS well past max_cps, split cleanly.
        cand_chars = sum(len(w.word) for w in candidate) + (len(candidate) - 1)
        next_word_start = words[idx + 1].start_s if idx + 1 < len(words) else clip_total_dur
        prev_cue_end = groups[-1][-1].end_s if groups else 0.0
        max_possible_window = min(max_cue_dur, next_word_start - prev_cue_end)
        if len(current) >= 2 and max_possible_window > 0 and (cand_chars / max_possible_window) > max_cps:
            groups.append(current)
            current = [word]
            continue

        current.append(word)

    if current:
        groups.append(current)

    # Compute initial cue bounds & char counts, then borrow surrounding silence to satisfy
    # min_cue_duration_s and max_chars_per_second without overlapping adjacent cues.
    m = len(groups)
    cue_starts = [g[0].start_s for g in groups]
    cue_ends = [g[-1].end_s for g in groups]
    cue_lines_list: list[list[str]] = []
    cue_char_counts: list[int] = []
    target_durs: list[float] = []

    for g in groups:
        lines = balance_two_line_break([w.word for w in g], max_chars_per_line=cpl, max_lines=max_lines)
        char_cnt = sum(len(line) for line in lines) + (len(lines) - 1)
        cue_lines_list.append(lines)
        cue_char_counts.append(char_cnt)
        needed = min(max_cue_dur, max(min_cue_dur, char_cnt / max_cps))
        target_durs.append(needed)

    # Pass 1: extend cue_ends forward into trailing silence up to next cue's start
    for i in range(m):
        cur_dur = cue_ends[i] - cue_starts[i]
        if cur_dur < target_durs[i] - 1e-9:
            upper = cue_starts[i + 1] if i + 1 < m else clip_total_dur
            cue_ends[i] = min(upper, cue_starts[i] + target_durs[i], cue_starts[i] + max_cue_dur)

    # Pass 2: pull cue_starts backward into unused leading silence (right-to-left)
    for i in range(m - 1, -1, -1):
        cur_dur = cue_ends[i] - cue_starts[i]
        if cur_dur < target_durs[i] - 1e-9:
            lower = cue_ends[i - 1] if i > 0 else 0.0
            cue_starts[i] = max(lower, cue_ends[i] - target_durs[i], cue_ends[i] - max_cue_dur)

    # Pass 3: final forward slack fill if Pass 2 opened small gaps or tail slack remains
    for i in range(m):
        cur_dur = cue_ends[i] - cue_starts[i]
        if cur_dur < target_durs[i] - 1e-9:
            upper = cue_starts[i + 1] if i + 1 < m else clip_total_dur
            cue_ends[i] = min(upper, cue_starts[i] + target_durs[i], cue_starts[i] + max_cue_dur)

    cues: list[KaraokeCue] = []
    for i, g in enumerate(groups):
        lines = cue_lines_list[i]
        char_cnt = cue_char_counts[i]
        dur = max(1e-6, cue_ends[i] - cue_starts[i])
        cps_val = round(char_cnt / dur, 4)
        cues.append(
            KaraokeCue(
                cue_index=i,
                start_s=round(cue_starts[i], 6),
                end_s=round(cue_ends[i], 6),
                lines=lines,
                words=g,
                char_count=char_cnt,
                max_line_chars=max(len(line) for line in lines),
                cps=cps_val,
                needs_review=any(w.needs_review for w in g),
            )
        )
    return cues


def _strip_invisible_chars(text: str) -> str:
    return "".join(
        ch
        for ch in text
        if ch not in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad") and unicodedata.category(ch) != "Cf"
    )


def _split_word_affixes(cleaned: str) -> tuple[str, str, str]:
    start = 0
    end = len(cleaned)
    while start < end and cleaned[start] in _OUTER_STRIP_CHARS:
        start += 1
    while end > start and cleaned[end - 1] in _OUTER_STRIP_CHARS:
        end -= 1
    return cleaned[:start], cleaned[start:end], cleaned[end:]


def normalize_confusable_token(token: str, *, one_as_l: bool = False) -> str:
    """Normalize leetspeak, homoglyphs, diacritics, and zero-width characters to lowercase ASCII."""
    visible = _strip_invisible_chars(token)
    _, core, _ = _split_word_affixes(visible)
    decomposed = unicodedata.normalize("NFKD", core)
    out_chars: list[str] = []
    for ch in decomposed:
        if unicodedata.category(ch) == "Mn":
            continue
        low = ch.lower()
        if one_as_l and low == "1":
            out_chars.append("l")
        elif low in _CONFUSABLE_CHAR_MAP:
            out_chars.append(_CONFUSABLE_CHAR_MAP[low])
        elif low.isalnum():
            out_chars.append(low)
    return "".join(out_chars)


def _match_unsafe_term(token: str, lexicon: set[str]) -> tuple[str, str] | None:
    for one_as_l in (False, True):
        norm = normalize_confusable_token(token, one_as_l=one_as_l)
        if not norm:
            continue
        if norm in lexicon:
            return norm, norm
        # Check plural / common inflected forms of >=4-char blocked roots without Scunthorpe substrings
        for suffix in ("s", "es", "ed", "er", "ers", "ing"):
            if norm.endswith(suffix) and len(norm) - len(suffix) >= 4:
                stem = norm[: -len(suffix)]
                if stem in lexicon:
                    return norm, stem
    return None


def _apply_case_pattern(reference: str, replacement: str) -> str:
    letters = [ch for ch in reference if ch.isalpha()]
    if letters and all(ch.isupper() for ch in letters):
        return replacement.upper()
    if reference and reference[0].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def scrub_caption_for_monetization(
    aligned: AlignmentReport | Sequence[AlignedWord | Mapping[str, Any]],
    *,
    policy_mode: ScrubPolicyMode = "mask_middle",
    blocked_terms: Collection[str] | None = None,
    euphemisms: Mapping[str, str] | None = None,
) -> MonetizationScrubResult:
    """Scrub monetization-unsafe words (including confusables) while preserving word count and timestamps."""
    if policy_mode not in ("mask_middle", "euphemism", "reject"):
        raise CaptionPolishValidationError(f"Unsupported policy_mode '{policy_mode}'.")

    if isinstance(aligned, AlignmentReport):
        input_words = list(aligned.words)
    else:
        input_words = [w if isinstance(w, AlignedWord) else AlignedWord.model_validate(dict(w)) for w in aligned]

    lexicon = set(_DEFAULT_UNSAFE_TERMS)
    if blocked_terms:
        for term in blocked_terms:
            norm_term = normalize_confusable_token(term)
            if norm_term:
                lexicon.add(norm_term)

    euphemism_map = dict(_DEFAULT_EUPHEMISMS)
    if euphemisms:
        for k, v in euphemisms.items():
            nk = normalize_confusable_token(k)
            safe_val = re.sub(r"\s+", "-", _strip_invisible_chars(v).strip())
            if not safe_val:
                raise CaptionPolishValidationError(f"Empty euphemism replacement for '{k}'.")
            if nk:
                euphemism_map[nk] = safe_val

    out_words: list[AlignedWord] = []
    findings: list[BrandSafetyFinding] = []

    for idx, word_obj in enumerate(input_words):
        match = _match_unsafe_term(word_obj.word, lexicon)
        if match is None:
            out_words.append(word_obj.model_copy())
            continue

        norm_tok, matched_root = match
        visible = _strip_invisible_chars(word_obj.word)
        prefix, core, suffix = _split_word_affixes(visible)

        if policy_mode == "reject":
            findings.append(
                BrandSafetyFinding(
                    word_index=idx,
                    original_word=word_obj.word,
                    normalized_token=norm_tok,
                    matched_term=matched_root,
                    replacement_word="",
                    start_s=word_obj.start_s,
                    end_s=word_obj.end_s,
                    policy_action="rejected",
                )
            )
            out_words.append(word_obj.model_copy())
            continue

        if policy_mode == "mask_middle":
            if len(core) <= 1:
                masked_core = "*"
            elif len(core) == 2:
                masked_core = core[0] + "*"
            else:
                masked_core = core[0] + ("*" * (len(core) - 2)) + core[-1]
            replaced = f"{prefix}{masked_core}{suffix}"
            action: Literal["masked", "euphemism"] = "masked"
        else:
            raw_sub = euphemism_map.get(matched_root, "bleep")
            styled_sub = _apply_case_pattern(core, raw_sub)
            replaced = f"{prefix}{styled_sub}{suffix}"
            action = "euphemism"

        findings.append(
            BrandSafetyFinding(
                word_index=idx,
                original_word=word_obj.word,
                normalized_token=norm_tok,
                matched_term=matched_root,
                replacement_word=replaced,
                start_s=word_obj.start_s,
                end_s=word_obj.end_s,
                policy_action=action,
            )
        )
        out_words.append(word_obj.model_copy(update={"word": replaced}))

    if policy_mode == "reject" and findings:
        terms_summary = ", ".join(sorted({f.matched_term for f in findings}))
        raise CaptionPolishValidationError(
            f"Caption rejected by monetization brand-safety policy ({len(findings)} finding(s): {terms_summary})."
        )

    return MonetizationScrubResult(
        words=out_words,
        findings=findings,
        policy_mode=policy_mode,
        scrubbed_count=len(findings),
    )


def escape_ass_text(text: str) -> str:
    """Neutralize ASS tag/escape/newline injection (`{`, `}`, `\\`, `\\r`, `\\n`, control chars)."""
    no_ctrl = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    no_ctrl = re.sub(r" {2,}", " ", no_ctrl).strip()
    return no_ctrl.replace("\\", "\uff3c").replace("{", "\uff5b").replace("}", "\uff5d")


def _format_ass_cs(total_cs: int) -> str:
    cs = max(0, total_cs)
    hours = cs // 360_000
    rem = cs % 360_000
    mins = rem // 6_000
    rem %= 6_000
    secs = rem // 100
    centis = rem % 100
    return f"{hours}:{mins:02d}:{secs:02d}.{centis:02d}"


def _allocate_cue_word_centiseconds(cue: KaraokeCue, cue_start_cs: int, cue_end_cs: int) -> list[int]:
    k = len(cue.words)
    target_total = cue_end_cs - cue_start_cs
    if k == 1:
        return [max(1, target_total)]

    if target_total <= k:
        # Pathological ultra-short cue: guarantee >=1cs if possible, otherwise distribute target_total
        base = [1] * min(k, target_total) + [0] * max(0, k - target_total)
        return base

    # Monotonic interior boundary rounding anchored at cue_start_cs and cue_end_cs
    boundaries = [cue_start_cs]
    for i in range(1, k):
        raw_b = round(cue.words[i].start_s * 100)
        min_b = boundaries[-1] + 1
        max_b = cue_end_cs - (k - i)
        boundaries.append(max(min_b, min(max_b, raw_b)))
    boundaries.append(cue_end_cs)
    return [boundaries[i + 1] - boundaries[i] for i in range(k)]


def _line_break_word_offsets(cue: KaraokeCue) -> set[int]:
    """Return word indices `i` after which a `\\N` / newline occurs inside `cue`."""
    if len(cue.lines) <= 1 or len(cue.words) <= 1:
        return set()
    line1_words = cue.lines[0].split(" ")
    first_line_count = min(len(cue.words) - 1, max(1, len(line1_words)))
    return {first_line_count - 1}


def render_ass_karaoke(
    cues: Sequence[KaraokeCue],
    *,
    aspect_ratio: AspectRatio = "9:16",
    title: str = "FilmFusion Karaoke Captions",
    font_name: str = "Arial",
    font_size: int | None = None,
    active_color_ass: str = "&H0000FFFF",
    inactive_color_ass: str = "&H00FFFFFF",
    outline_color_ass: str = "&H00000000",
    back_color_ass: str = "&H80000000",
    margin_v: int | None = None,
    output_path: Path | str | None = None,
) -> str:
    """Render ASS v4.00+ karaoke subtitles with exact centisecond `\\kf` sweep tags."""
    if aspect_ratio not in ("9:16", "16:9"):
        raise CaptionPolishValidationError(f"Unsupported aspect_ratio '{aspect_ratio}'.")
    if not cues:
        raise CaptionPolishValidationError("Cannot render ASS karaoke for empty cue list.")

    for color_name, color_val in (
        ("active_color_ass", active_color_ass),
        ("inactive_color_ass", inactive_color_ass),
        ("outline_color_ass", outline_color_ass),
        ("back_color_ass", back_color_ass),
    ):
        if not _ASS_COLOR_RE.fullmatch(color_val):
            raise CaptionPolishValidationError(f"{color_name} must match ASS '&HAABBGGRR' format (got '{color_val}').")

    play_res_x, play_res_y = (1080, 1920) if aspect_ratio == "9:16" else (1920, 1080)
    resolved_font_size = font_size if font_size is not None else (68 if aspect_ratio == "9:16" else 54)
    if resolved_font_size < 12 or resolved_font_size > 240:
        raise CaptionPolishValidationError("font_size must be between 12 and 240.")

    # Safe-zone MarginV above mobile HUD for vertical 9:16 Shorts
    resolved_margin_v = margin_v if margin_v is not None else (320 if aspect_ratio == "9:16" else 96)
    if resolved_margin_v < 24 or resolved_margin_v >= play_res_y - 120:
        raise CaptionPolishValidationError(
            f"margin_v ({resolved_margin_v}) is outside safe viewport bounds for PlayResY={play_res_y}."
        )

    safe_title = escape_ass_text(title).replace(",", ";") or "FilmFusion Karaoke Captions"
    safe_font = escape_ass_text(font_name).replace(",", "") or "Arial"

    header = [
        "[Script Info]",
        f"Title: {safe_title}",
        "ScriptType: v4.00+",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Karaoke,{safe_font},{resolved_font_size},"
            f"{active_color_ass},{inactive_color_ass},{outline_color_ass},{back_color_ass},"
            f"-1,0,0,0,100,100,0,0,1,3,1,2,60,60,{resolved_margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for cue in cues:
        cue_start_cs = round(cue.start_s * 100)
        cue_end_cs = max(cue_start_cs + max(1, len(cue.words)), round(cue.end_s * 100))
        durations_cs = _allocate_cue_word_centiseconds(cue, cue_start_cs, cue_end_cs)
        break_after = _line_break_word_offsets(cue)

        pieces: list[str] = []
        for idx, (word_obj, dur_cs) in enumerate(zip(cue.words, durations_cs, strict=True)):
            escaped_word = escape_ass_text(word_obj.word)
            pieces.append(f"{{\\kf{dur_cs}}}{escaped_word}")
            if idx < len(cue.words) - 1:
                pieces.append("\\N" if idx in break_after else " ")

        start_str = _format_ass_cs(cue_start_cs)
        end_str = _format_ass_cs(cue_end_cs)
        dialogue_text = "".join(pieces)
        header.append(f"Dialogue: 0,{start_str},{end_str},Karaoke,,0,0,0,,{dialogue_text}")

    ass_doc = "\n".join(header) + "\n"
    if output_path is not None:
        write_subtitle_file_safe(output_path, ass_doc)
    return ass_doc


def _escape_webvtt_word(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _format_vtt_ts(seconds: float) -> str:
    ms_total = max(0, round(seconds * 1000))
    hours = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    mins = rem // 60_000
    rem %= 60_000
    secs = rem // 1_000
    millis = rem % 1_000
    return f"{hours:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def _format_srt_ts(seconds: float) -> str:
    return _format_vtt_ts(seconds).replace(".", ",")


def render_webvtt_karaoke(
    cues: Sequence[KaraokeCue],
    *,
    include_style_block: bool = True,
    output_path: Path | str | None = None,
) -> str:
    """Render W3C WebVTT karaoke cues with per-word `<HH:MM:SS.mmm><c.active>` tags."""
    if not cues:
        raise CaptionPolishValidationError("Cannot render WebVTT for empty cue list.")

    blocks: list[str] = ["WEBVTT", ""]
    if include_style_block:
        blocks.extend(
            [
                "STYLE",
                "::cue(c.active) { color: #ffff00; font-weight: bold; }",
                "",
            ]
        )

    for idx, cue in enumerate(cues, start=1):
        start_ts = _format_vtt_ts(cue.start_s)
        end_ts = _format_vtt_ts(max(cue.end_s, cue.start_s + 0.05))
        break_after = _line_break_word_offsets(cue)

        tokens_rendered: list[str] = []
        for w_idx, word_obj in enumerate(cue.words):
            w_ts = _format_vtt_ts(max(cue.start_s, min(cue.end_s, word_obj.start_s)))
            safe_word = _escape_webvtt_word(word_obj.word)
            tokens_rendered.append(f"<{w_ts}><c.active>{safe_word}</c>")
            if w_idx < len(cue.words) - 1:
                tokens_rendered.append("\n" if w_idx in break_after else " ")

        blocks.append(str(idx))
        blocks.append(f"{start_ts} --> {end_ts} line:82%")
        blocks.append("".join(tokens_rendered))
        blocks.append("")

    vtt_doc = "\n".join(blocks)
    if output_path is not None:
        write_subtitle_file_safe(output_path, vtt_doc)
    return vtt_doc


def render_srt(
    cues: Sequence[KaraokeCue],
    *,
    output_path: Path | str | None = None,
) -> str:
    """Render standard SubRip (.srt) captions with newline/cue-boundary injection protection."""
    if not cues:
        raise CaptionPolishValidationError("Cannot render SRT for empty cue list.")

    blocks: list[str] = []
    for idx, cue in enumerate(cues, start=1):
        start_ts = _format_srt_ts(cue.start_s)
        end_ts = _format_srt_ts(max(cue.end_s, cue.start_s + 0.05))
        safe_lines = [
            re.sub(r"[\r\n]+", " ", line).replace("-->", "-- >").strip() for line in cue.lines if line.strip()
        ]
        blocks.append(f"{idx}\n{start_ts} --> {end_ts}\n" + "\n".join(safe_lines))

    srt_doc = "\n\n".join(blocks) + "\n"
    if output_path is not None:
        write_subtitle_file_safe(output_path, srt_doc)
    return srt_doc


def _escape_ffmpeg_filter_path(path: Path) -> str:
    raw = str(path.resolve())
    return (
        raw.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace(",", "\\,")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def verify_ass_with_ffmpeg(
    ass_path: Path | str,
    *,
    work_dir: Path | str,
    aspect_ratio: AspectRatio = "9:16",
    duration_s: float = 1.2,
    ffmpeg_bin: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> AssFfmpegProbeResult:
    """Verify generated ASS file against real `ffmpeg` (`-vf ass=` burn-in when libass is compiled in,
    or native ASS demux/decode/mux verification when ffmpeg lacks libass)."""
    sub_path = Path(ass_path)
    _reject_symlink_chain(sub_path)
    if not sub_path.is_file():
        raise CaptionPolishValidationError(f"ASS subtitle file does not exist: {sub_path}")

    out_dir = Path(work_dir)
    _reject_symlink_chain(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    resolved_ffmpeg = ffmpeg_bin if ffmpeg_bin is not None else shutil.which("ffmpeg")
    if not resolved_ffmpeg:
        return AssFfmpegProbeResult(
            ffmpeg_available=False,
            libass_filter_available=False,
            mode="skipped_no_ffmpeg",
            passed=True,
            detail="ffmpeg binary not found on PATH; skipped live subtitle probe.",
        )

    def _exec(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if runner is not None:
            return runner(cmd)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)

    filters_proc = _exec([resolved_ffmpeg, "-hide_banner", "-filters"])
    has_libass = bool(
        filters_proc.returncode == 0 and re.search(r"(?m)^\s*[T.][S.][C.]?\s+ass\s+V->V", filters_proc.stdout or "")
    )
    size_str = "1080x1920" if aspect_ratio == "9:16" else "1920x1080"
    dur_val = max(0.5, min(5.0, _ensure_finite_positive(duration_s, "duration_s")))

    if has_libass:
        burned_mp4 = out_dir / "ass_burnin_probe.mp4"
        _reject_symlink_chain(burned_mp4)
        escaped_ass = _escape_ffmpeg_filter_path(sub_path)
        burn_cmd = [
            resolved_ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s={size_str}:d={dur_val:.2f}:r=24",
            "-vf",
            f"ass={escaped_ass}",
            "-frames:v",
            "12",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(burned_mp4),
        ]
        proc = _exec(burn_cmd)
        size_bytes = burned_mp4.stat().st_size if burned_mp4.is_file() else 0
        ok = proc.returncode == 0 and size_bytes > 0
        return AssFfmpegProbeResult(
            ffmpeg_available=True,
            libass_filter_available=True,
            mode="libass_burn_in",
            passed=ok,
            output_path=str(burned_mp4) if ok else None,
            output_bytes=size_bytes,
            command=burn_cmd,
            detail=(proc.stderr or "libass burn-in succeeded").strip(),
        )

    # Fallback when ffmpeg on host lacks optional `--enable-libass` (e.g. Homebrew core ffmpeg 8+):
    # verify real ffmpeg lavfi video + native ASS demuxer/decoder/encoder mux into Matroska container.
    muxed_mkv = out_dir / "ass_mux_probe.mkv"
    _reject_symlink_chain(muxed_mkv)
    mux_cmd = [
        resolved_ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s={size_str}:d={dur_val:.2f}:r=24",
        "-f",
        "ass",
        "-i",
        str(sub_path),
        "-map",
        "0:v:0",
        "-map",
        "1:s:0",
        "-frames:v",
        "12",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:s",
        "ass",
        str(muxed_mkv),
    ]
    proc = _exec(mux_cmd)
    size_bytes = muxed_mkv.stat().st_size if muxed_mkv.is_file() else 0
    ok = proc.returncode == 0 and size_bytes > 0
    return AssFfmpegProbeResult(
        ffmpeg_available=True,
        libass_filter_available=False,
        mode="ass_stream_mux_fallback",
        passed=ok,
        output_path=str(muxed_mkv) if ok else None,
        output_bytes=size_bytes,
        command=mux_cmd,
        detail=(proc.stderr or "ffmpeg native ASS demux/decode/mux succeeded").strip(),
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CaptionPolishStore:
    """SQLite WAL store for HMAC-SHA256 signed `CaptionPolishReceipt` records with tenant isolation."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        target = Path(db_path)
        _reject_symlink_chain(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_chain(target.parent)

        secret_bytes = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else bytes(signing_secret)
        if len(secret_bytes) < 16:
            raise CaptionPolishValidationError("signing_secret must be at least 16 bytes.")

        self._db_path = target
        self._signing_key = secret_bytes
        self._init_schema()

    def __repr__(self) -> str:
        return f"CaptionPolishStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def inspect_pragmas(self) -> dict[str, int | str]:
        """Return active SQLite connection pragmas (`journal_mode`, `busy_timeout`, `foreign_keys`)."""
        with self._connect() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        return {
            "journal_mode": journal_mode,
            "busy_timeout": busy_timeout,
            "foreign_keys": foreign_keys,
        }

    def _connect(self) -> sqlite3.Connection:
        _reject_symlink_chain(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS caption_polish_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    aspect_ratio TEXT NOT NULL,
                    policy_mode TEXT NOT NULL,
                    word_count INTEGER NOT NULL,
                    cue_count INTEGER NOT NULL,
                    scrubbed_count INTEGER NOT NULL,
                    review_required INTEGER NOT NULL,
                    ass_sha256 TEXT NOT NULL,
                    webvtt_sha256 TEXT NOT NULL,
                    srt_sha256 TEXT NOT NULL,
                    findings_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hex TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_caption_polish_tenant_created
                ON caption_polish_receipts (tenant_id, created_at DESC);
                """
            )
            conn.commit()

    def _sign_payload(self, payload: Mapping[str, Any]) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(self._signing_key, canonical, hashlib.sha256).hexdigest()

    @staticmethod
    def _validate_identifier(value: str, field_name: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 128:
            raise CaptionPolishValidationError(f"{field_name} must be 1..128 non-empty characters.")
        return cleaned

    def save_receipt(
        self,
        *,
        tenant_id: str,
        project_id: str,
        aspect_ratio: AspectRatio,
        policy_mode: ScrubPolicyMode,
        word_count: int,
        cue_count: int,
        scrubbed_count: int,
        review_required: bool,
        ass_text: str,
        webvtt_text: str,
        srt_text: str,
        findings: Sequence[BrandSafetyFinding],
        receipt_id: str | None = None,
    ) -> CaptionPolishReceipt:
        t_id = self._validate_identifier(tenant_id, "tenant_id")
        p_id = self._validate_identifier(project_id, "project_id")
        r_id = self._validate_identifier(receipt_id or f"cpr_{uuid.uuid4().hex}", "receipt_id")
        created_at = datetime.now(UTC).isoformat()

        ass_hash = _sha256_text(ass_text)
        vtt_hash = _sha256_text(webvtt_text)
        srt_hash = _sha256_text(srt_text)
        findings_serialized = [f.model_dump(mode="json") for f in findings]
        findings_json = json.dumps(findings_serialized, sort_keys=True, separators=(",", ":"))

        canonical_fields = {
            "receipt_id": r_id,
            "tenant_id": t_id,
            "project_id": p_id,
            "aspect_ratio": aspect_ratio,
            "policy_mode": policy_mode,
            "word_count": int(word_count),
            "cue_count": int(cue_count),
            "scrubbed_count": int(scrubbed_count),
            "review_required": bool(review_required),
            "ass_sha256": ass_hash,
            "webvtt_sha256": vtt_hash,
            "srt_sha256": srt_hash,
            "findings_json": findings_json,
            "created_at": created_at,
        }
        sig_hex = self._sign_payload(canonical_fields)

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT tenant_id FROM caption_polish_receipts WHERE receipt_id = ?",
                (r_id,),
            ).fetchone()
            if existing is not None and str(existing["tenant_id"]) != t_id:
                raise CaptionPolishNotFoundError(f"Receipt '{r_id}' not found for tenant.")
            conn.execute(
                """
                INSERT OR REPLACE INTO caption_polish_receipts (
                    receipt_id, tenant_id, project_id, aspect_ratio, policy_mode,
                    word_count, cue_count, scrubbed_count, review_required,
                    ass_sha256, webvtt_sha256, srt_sha256, findings_json,
                    created_at, signature_hex
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r_id,
                    t_id,
                    p_id,
                    aspect_ratio,
                    policy_mode,
                    int(word_count),
                    int(cue_count),
                    int(scrubbed_count),
                    1 if review_required else 0,
                    ass_hash,
                    vtt_hash,
                    srt_hash,
                    findings_json,
                    created_at,
                    sig_hex,
                ),
            )
            conn.commit()

        return CaptionPolishReceipt(
            receipt_id=r_id,
            tenant_id=t_id,
            project_id=p_id,
            aspect_ratio=aspect_ratio,
            policy_mode=policy_mode,
            word_count=int(word_count),
            cue_count=int(cue_count),
            scrubbed_count=int(scrubbed_count),
            review_required=bool(review_required),
            ass_sha256=ass_hash,
            webvtt_sha256=vtt_hash,
            srt_sha256=srt_hash,
            findings=list(findings),
            created_at=created_at,
            signature_hex=sig_hex,
        )

    def _row_to_verified_receipt(self, row: sqlite3.Row) -> CaptionPolishReceipt:
        findings_json = str(row["findings_json"])
        canonical_fields = {
            "receipt_id": str(row["receipt_id"]),
            "tenant_id": str(row["tenant_id"]),
            "project_id": str(row["project_id"]),
            "aspect_ratio": str(row["aspect_ratio"]),
            "policy_mode": str(row["policy_mode"]),
            "word_count": int(row["word_count"]),
            "cue_count": int(row["cue_count"]),
            "scrubbed_count": int(row["scrubbed_count"]),
            "review_required": bool(int(row["review_required"])),
            "ass_sha256": str(row["ass_sha256"]),
            "webvtt_sha256": str(row["webvtt_sha256"]),
            "srt_sha256": str(row["srt_sha256"]),
            "findings_json": findings_json,
            "created_at": str(row["created_at"]),
        }
        expected_sig = self._sign_payload(canonical_fields)
        stored_sig = str(row["signature_hex"])
        if not hmac.compare_digest(expected_sig, stored_sig):
            raise CaptionPolishValidationError(
                f"HMAC integrity verification failed for caption polish receipt '{row['receipt_id']}'."
            )

        try:
            parsed_findings = [BrandSafetyFinding.model_validate(item) for item in json.loads(findings_json)]
        except Exception as exc:
            raise CaptionPolishValidationError(f"Corrupted findings_json in receipt: {exc}") from exc

        aspect = str(row["aspect_ratio"])
        mode = str(row["policy_mode"])
        if aspect not in ("9:16", "16:9") or mode not in ("mask_middle", "euphemism", "reject"):
            raise CaptionPolishValidationError("Invalid persisted enum field in receipt.")

        return CaptionPolishReceipt(
            receipt_id=str(row["receipt_id"]),
            tenant_id=str(row["tenant_id"]),
            project_id=str(row["project_id"]),
            aspect_ratio=aspect,
            policy_mode=mode,
            word_count=int(row["word_count"]),
            cue_count=int(row["cue_count"]),
            scrubbed_count=int(row["scrubbed_count"]),
            review_required=bool(int(row["review_required"])),
            ass_sha256=str(row["ass_sha256"]),
            webvtt_sha256=str(row["webvtt_sha256"]),
            srt_sha256=str(row["srt_sha256"]),
            findings=parsed_findings,
            created_at=str(row["created_at"]),
            signature_hex=stored_sig,
        )

    def get_receipt(self, tenant_id: str, receipt_id: str) -> CaptionPolishReceipt:
        t_id = self._validate_identifier(tenant_id, "tenant_id")
        r_id = self._validate_identifier(receipt_id, "receipt_id")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT receipt_id, tenant_id, project_id, aspect_ratio, policy_mode,
                       word_count, cue_count, scrubbed_count, review_required,
                       ass_sha256, webvtt_sha256, srt_sha256, findings_json,
                       created_at, signature_hex
                FROM caption_polish_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (r_id, t_id),
            ).fetchone()
        if row is None:
            raise CaptionPolishNotFoundError(f"Caption polish receipt '{r_id}' not found.")
        return self._row_to_verified_receipt(row)

    def list_receipts(self, tenant_id: str, *, limit: int = 50) -> list[CaptionPolishReceipt]:
        t_id = self._validate_identifier(tenant_id, "tenant_id")
        if limit < 1 or limit > 500:
            raise CaptionPolishValidationError("limit must be between 1 and 500.")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT receipt_id, tenant_id, project_id, aspect_ratio, policy_mode,
                       word_count, cue_count, scrubbed_count, review_required,
                       ass_sha256, webvtt_sha256, srt_sha256, findings_json,
                       created_at, signature_hex
                FROM caption_polish_receipts
                WHERE tenant_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (t_id, limit),
            ).fetchall()
        return [self._row_to_verified_receipt(r) for r in rows]


def polish_captions(
    *,
    tenant_id: str,
    project_id: str,
    tokens: Sequence[RawWordToken | Mapping[str, Any]],
    total_duration_s: float,
    aspect_ratio: AspectRatio = "9:16",
    policy_mode: ScrubPolicyMode = "mask_middle",
    blocked_terms: Collection[str] | None = None,
    euphemisms: Mapping[str, str] | None = None,
    max_chars_per_line: int | None = None,
    max_lines: int = 2,
    max_chars_per_second: float = 20.0,
    store: CaptionPolishStore | None = None,
) -> CaptionPolishBundle:
    """End-to-end word alignment, monetization brand-safety scrub, cue segmentation, and multi-format export."""
    alignment = align_word_timestamps(tokens, total_duration_s=total_duration_s)
    scrub_res = scrub_caption_for_monetization(
        alignment.words,
        policy_mode=policy_mode,
        blocked_terms=blocked_terms,
        euphemisms=euphemisms,
    )
    cues = segment_karaoke_cues(
        scrub_res.words,
        aspect_ratio=aspect_ratio,
        max_chars_per_line=max_chars_per_line,
        max_lines=max_lines,
        max_chars_per_second=max_chars_per_second,
        total_duration_s=total_duration_s,
    )

    # Back-populate cue_index onto BrandSafetyFinding records for downstream audit trails
    word_to_cue: dict[int, int] = {}
    for cue in cues:
        for w in cue.words:
            word_to_cue[w.index] = cue.cue_index
    annotated_findings = [f.model_copy(update={"cue_index": word_to_cue.get(f.word_index)}) for f in scrub_res.findings]
    scrub_res = scrub_res.model_copy(update={"findings": annotated_findings})

    ass_text = render_ass_karaoke(cues, aspect_ratio=aspect_ratio)
    vtt_text = render_webvtt_karaoke(cues)
    srt_text = render_srt(cues)

    receipt: CaptionPolishReceipt | None = None
    if store is not None:
        receipt = store.save_receipt(
            tenant_id=tenant_id,
            project_id=project_id,
            aspect_ratio=aspect_ratio,
            policy_mode=policy_mode,
            word_count=len(scrub_res.words),
            cue_count=len(cues),
            scrubbed_count=scrub_res.scrubbed_count,
            review_required=alignment.review_required,
            ass_text=ass_text,
            webvtt_text=vtt_text,
            srt_text=srt_text,
            findings=annotated_findings,
        )

    return CaptionPolishBundle(
        alignment=alignment,
        scrub_result=scrub_res,
        cues=cues,
        ass_text=ass_text,
        webvtt_text=vtt_text,
        srt_text=srt_text,
        receipt=receipt,
    )
