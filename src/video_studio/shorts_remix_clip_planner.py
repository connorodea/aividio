"""Longform-to-Shorts remix waterfall planner and non-overlapping highlight extractor.

Provides deterministic sentence-aligned highlight window selection via bounded
Weighted Interval Scheduling dynamic programming, anaphoric cold-open context
synthesis with seamless loop-tail hooks, post-tentpole drip waterfall scheduling
with cannibalization guards, and SQLite WAL persistence.
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import statistics
import unicodedata
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

REDACTED_MARKER = "[REDACTED]"
MIN_LONGFORM_DURATION_SEC = 180.0
MIN_SHORTS_DURATION_SEC = 15.0
MAX_SHORTS_DURATION_SEC = 58.0
MIN_INTER_CLIP_GAP_SEC = 30.0
MIN_DRIP_SPACING_HOURS = 18.0
CANNIBALIZATION_PRE_HOURS = -6.0
CANNIBALIZATION_POST_HOURS = 12.0
DEFAULT_SPOKEN_WORDS_PER_SEC = 3.2

_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SAFE_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_WORD_RE = re.compile(r"[A-Za-z0-9%']+")
_PROPER_NOUN_PHRASE_RE = re.compile(r"\b([A-Z][A-Za-z0-9.+-]*(?:\s+[A-Za-z0-9.+-]+){0,2})\b")

_DANGLING_OPENING_TOKENS: frozenset[str] = frozenset(
    {
        "it",
        "its",
        "they",
        "them",
        "their",
        "this",
        "that",
        "these",
        "those",
        "he",
        "she",
        "his",
        "her",
        "however",
        "because",
        "therefore",
        "consequently",
        "meanwhile",
        "instead",
        "otherwise",
        "furthermore",
        "moreover",
        "nonetheless",
        "nevertheless",
        "also",
        "still",
        "yet",
    }
)

_CURIOSITY_HOOK_WORDS: frozenset[str] = frozenset(
    {
        "why",
        "how",
        "never",
        "mistake",
        "stall",
        "stalls",
        "fail",
        "fails",
        "secret",
        "hidden",
        "truth",
        "actually",
        "trap",
        "stop",
        "avoid",
        "warning",
        "myth",
        "broken",
        "crash",
        "crashes",
    }
)

_PAYOFF_RESOLUTION_WORDS: frozenset[str] = frozenset(
    {
        "cuts",
        "eliminates",
        "fixes",
        "prevents",
        "stabilizes",
        "reduces",
        "improves",
        "provenly",
        "forever",
        "result",
        "lesson",
        "rule",
        "answer",
        "solved",
        "doubles",
        "triples",
    }
)

_GENERIC_FILLER_PREFIXES: tuple[str, ...] = (
    "welcome back",
    "hey guys",
    "hey everyone",
    "thanks for watching",
    "thank you for watching",
    "don't forget to subscribe",
    "subscribe for",
    "like and subscribe",
)


class ShortsRemixError(Exception):
    """Base domain error for Shorts remix planning with HTTP-compatible status codes."""

    def __init__(self, detail: str, *, status_code: int, error_code: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.error_code = error_code


class ShortsRemixSourceError(ShortsRemixError):
    """Raised (HTTP 422) when source transcript, bounds, IDs,cold-open, or file paths are invalid."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail,
            status_code=422,
            error_code="SHORTS_REMIX_INVALID_SOURCE",
        )


class ShortsRemixCollisionError(ShortsRemixError):
    """Raised (HTTP 409) on launch-window cannibalization, spacing conflicts, or version mismatch."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail,
            status_code=409,
            error_code="SHORTS_REMIX_COLLISION",
        )


class ShortsRemixNotFoundError(ShortsRemixError):
    """Raised (HTTP 404) when querying a missing or cross-tenant Shorts remix plan."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail,
            status_code=404,
            error_code="SHORTS_REMIX_NOT_FOUND",
        )


class RemixWebhookCredential(BaseModel):
    """Secret-redacted publisher webhook signing credential."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credential_id: str = Field(min_length=1, max_length=128)
    signing_key: SecretStr

    @field_validator("signing_key")
    @classmethod
    def _validate_signing_key(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode("utf-8")) < 12:
            raise ValueError("signing_key must be at least 12 bytes")
        return value

    def __repr__(self) -> str:
        return f"RemixWebhookCredential(credential_id={self.credential_id!r}, signing_key={REDACTED_MARKER!r})"

    def __str__(self) -> str:
        return self.__repr__()


class TranscriptUtterance(BaseModel):
    """Sentence-aligned utterance from a Longform source transcript."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int = Field(ge=0)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    text: str = Field(min_length=1)
    speaker: str = "host"
    entity_mentions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_span(self) -> TranscriptUtterance:
        if not (math.isfinite(self.start_sec) and math.isfinite(self.end_sec)):
            raise ValueError("Utterance timestamps must be finite")
        if self.end_sec <= self.start_sec:
            raise ValueError("Utterance end_sec must be strictly greater than start_sec")
        if not self.text.strip():
            raise ValueError("Utterance text must not be blank")
        return self


class RetentionSample(BaseModel):
    """Audience retention and most-replayed heatmap sample along a Longform video."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timestamp_sec: float = Field(ge=0.0)
    relative_retention: float = Field(ge=0.0, le=2.0)
    replay_intensity: float = Field(default=0.0, ge=0.0, le=1.0)


class TimeRange(BaseModel):
    """Closed-open `[start_sec, end_sec)` interval for sponsor or outro blackout exclusion."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    label: str = "sponsor"

    @model_validator(mode="after")
    def _check_bounds(self) -> TimeRange:
        if self.end_sec <= self.start_sec:
            raise ValueError("TimeRange end_sec must be > start_sec")
        return self


class LongformSourceTranscript(BaseModel):
    """Validated Longform video transcript, retention telemetry, and sponsor blackout spans."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    parent_video_id: str
    title: str = Field(min_length=1, max_length=300)
    total_duration_sec: float = Field(gt=0.0)
    utterances: list[TranscriptUtterance]
    retention_curve: list[RetentionSample] = Field(default_factory=list)
    sponsor_blackout_ranges: list[TimeRange] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_ordering(self) -> LongformSourceTranscript:
        if not _YOUTUBE_VIDEO_ID_RE.fullmatch(self.parent_video_id):
            raise ShortsRemixSourceError(f"Invalid 11-char YouTube parent_video_id: {self.parent_video_id!r}")
        prev_end = 0.0
        for expected_idx, utt in enumerate(self.utterances):
            if utt.index != expected_idx:
                raise ShortsRemixSourceError(
                    f"Utterance indices must be contiguous 0..N-1 (got {utt.index} at {expected_idx})"
                )
            if utt.start_sec + 1e-6 < prev_end:
                raise ShortsRemixSourceError(
                    f"Overlapping utterances at index {expected_idx}: {utt.start_sec} < {prev_end}"
                )
            if utt.end_sec > self.total_duration_sec + 1e-6:
                raise ShortsRemixSourceError(
                    f"Utterance {expected_idx} end_sec={utt.end_sec} exceeds "
                    f"total_duration_sec={self.total_duration_sec}"
                )
            prev_end = utt.end_sec
        return self


class ShortsCandidateWindow(BaseModel):
    """Scored sentence-aligned Shorts highlight window selected from a Longform video."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_utterance_idx: int = Field(ge=0)
    end_utterance_idx: int = Field(ge=0)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    duration_sec: float = Field(ge=MIN_SHORTS_DURATION_SEC, le=MAX_SHORTS_DURATION_SEC)
    transcript_excerpt: str
    retention_spike_z: float
    hook_curiosity_density: float = Field(ge=0.0, le=1.0)
    payoff_completeness: float = Field(ge=0.0, le=1.0)
    pacing_wpm_fit: float = Field(ge=0.0, le=1.0)
    composite_utility: float = Field(gt=0.0)


class StandaloneColdOpenRewrite(BaseModel):
    """Synthesized standalone cold-open bridge and end-to-start loop tail for a Short."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_utterance_idx: int = Field(ge=0)
    end_utterance_idx: int = Field(ge=0)
    had_dangling_opening: bool
    dangling_token: str | None = None
    resolved_antecedent: str | None = None
    cold_open_bridge: str
    loop_bridge_line: str
    estimated_total_duration_sec: float = Field(ge=MIN_SHORTS_DURATION_SEC, le=MAX_SHORTS_DURATION_SEC)


class ScheduledShortsWaterfallSlot(BaseModel):
    """Scheduled post-tentpole Shorts drip release slot linked back to the parent Longform video."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slot_index: int = Field(ge=0)
    offset_hours: float
    scheduled_publish_epoch: int
    related_video_id: str
    utm_campaign: str
    utm_content: str
    funnel_deeplink_url: str
    window: ShortsCandidateWindow
    cold_open: StandaloneColdOpenRewrite


class ShortsRemixPlanRecord(BaseModel):
    """Complete tenant-scoped Shorts remix waterfall plan persisted in SQLite WAL storage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    parent_video_id: str
    plan_version: int = Field(ge=1)
    tentpole_publish_epoch: int
    min_gap_sec: float = Field(ge=MIN_INTER_CLIP_GAP_SEC)
    slots: list[ScheduledShortsWaterfallSlot]
    plan_digest: str


def _validate_youtube_video_id(video_id: str) -> str:
    cleaned = unicodedata.normalize("NFC", video_id).strip()
    if not _YOUTUBE_VIDEO_ID_RE.fullmatch(cleaned):
        raise ShortsRemixSourceError(f"YouTube video ID must match ^[A-Za-z0-9_-]{{11}}$, got {video_id!r}")
    return cleaned


def _validate_tenant_id(tenant_id: str) -> str:
    cleaned = unicodedata.normalize("NFC", tenant_id).strip()
    if not _SAFE_TENANT_RE.fullmatch(cleaned):
        raise ShortsRemixSourceError(f"Invalid tenant_id: {tenant_id!r}")
    return cleaned


def _overlaps_any_blackout(
    start_sec: float,
    end_sec: float,
    blackouts: Sequence[TimeRange],
) -> bool:
    for span in blackouts:
        if max(start_sec, span.start_sec) < min(end_sec, span.end_sec):
            return True
    return False


def _retention_baseline_stats(samples: Sequence[RetentionSample]) -> tuple[float, float]:
    if not samples:
        return 0.5, 0.15
    values = [s.relative_retention + 0.6 * s.replay_intensity for s in samples]
    mean_val = statistics.fmean(values)
    std_val = statistics.pstdev(values) if len(values) >= 2 else 0.15
    return mean_val, max(std_val, 0.05)


def _score_retention_spike_z(
    start_sec: float,
    end_sec: float,
    samples: Sequence[RetentionSample],
    baseline_mean: float,
    baseline_std: float,
) -> tuple[float, float]:
    in_window = [
        s.relative_retention + 0.6 * s.replay_intensity for s in samples if start_sec <= s.timestamp_sec <= end_sec
    ]
    if not in_window:
        return 0.0, 0.5
    win_mean = statistics.fmean(in_window)
    z_score = (win_mean - baseline_mean) / baseline_std
    normalized = 0.5 + 0.5 * math.tanh(z_score / 1.8)
    return round(z_score, 4), max(0.0, min(1.0, normalized))


def _score_hook_curiosity(opening_text: str) -> float:
    cleaned = opening_text.strip()
    lowered = cleaned.lower()
    for filler in _GENERIC_FILLER_PREFIXES:
        if lowered.startswith(filler):
            return 0.05

    tokens = [tok.lower() for tok in _WORD_RE.findall(cleaned)]
    if not tokens:
        return 0.1

    score = 0.28
    curiosity_hits = sum(1 for t in tokens if t in _CURIOSITY_HOOK_WORDS)
    score += min(0.36, curiosity_hits * 0.18)
    if "?" in cleaned:
        score += 0.20
    if any(any(ch.isdigit() for ch in t) for t in tokens):
        score += 0.16
    return round(max(0.0, min(1.0, score)), 4)


def _score_payoff_completeness(closing_text: str, utterance_count: int) -> float:
    cleaned = closing_text.strip()
    lowered = cleaned.lower()
    for filler in _GENERIC_FILLER_PREFIXES:
        if filler in lowered:
            return 0.05

    if cleaned.endswith("?"):
        return 0.18

    tokens = [tok.lower() for tok in _WORD_RE.findall(cleaned)]
    if not tokens:
        return 0.1

    trailing_conjunctions = {"and", "or", "but", "so", "because", "while", "if"}
    if tokens[-1] in trailing_conjunctions:
        return 0.15

    score = 0.45 if cleaned.endswith((".", "!")) else 0.30
    payoff_hits = sum(1 for t in tokens if t in _PAYOFF_RESOLUTION_WORDS)
    score += min(0.32, payoff_hits * 0.16)
    if any(any(ch.isdigit() for ch in t) for t in tokens):
        score += 0.10
    if utterance_count >= 2:
        score += 0.13
    return round(max(0.0, min(1.0, score)), 4)


def _score_pacing_wpm_fit(total_words: int, duration_sec: float) -> float:
    if duration_sec <= 0.0 or total_words <= 0:
        return 0.0
    wpm = (total_words / duration_sec) * 60.0
    # Shorts conversational retention sweet spot centers around ~160 WPM (tolerate 25..240 WPM).
    deviation = abs(wpm - 155.0)
    raw = math.exp(-((deviation / 120.0) ** 2))
    # Prefer 24s..42s multi-beat Shorts arcs over ultra-short 15s edge fragments or near-ceiling clips.
    if 24.0 <= duration_sec <= 42.0:
        duration_factor = 1.0
    elif duration_sec < 24.0:
        duration_factor = 0.72 + 0.28 * ((duration_sec - MIN_SHORTS_DURATION_SEC) / 9.0)
    else:
        duration_factor = 0.78 + 0.22 * ((MAX_SHORTS_DURATION_SEC - duration_sec) / 16.0)
    return round(max(0.05, min(1.0, raw * duration_factor)), 4)


def select_shorts_remix_windows(
    source: LongformSourceTranscript,
    *,
    max_clips: int = 4,
    min_gap_sec: float = MIN_INTER_CLIP_GAP_SEC,
) -> list[ShortsCandidateWindow]:
    """Select globally optimal non-overlapping Shorts highlights via 2D Weighted Interval DP."""
    if source.total_duration_sec < MIN_LONGFORM_DURATION_SEC:
        raise ShortsRemixSourceError(
            f"Longform source must be >= {MIN_LONGFORM_DURATION_SEC}s (got {source.total_duration_sec}s)"
        )
    if max_clips < 1:
        raise ShortsRemixSourceError("max_clips must be >= 1")
    if min_gap_sec < MIN_INTER_CLIP_GAP_SEC:
        raise ShortsRemixSourceError(f"min_gap_sec must be >= {MIN_INTER_CLIP_GAP_SEC}s (got {min_gap_sec}s)")

    base_mean, base_std = _retention_baseline_stats(source.retention_curve)
    candidates: list[ShortsCandidateWindow] = []
    utterances = source.utterances
    n_utt = len(utterances)

    for i in range(n_utt):
        start_sec = utterances[i].start_sec
        for j in range(i, n_utt):
            end_sec = utterances[j].end_sec
            duration_sec = round(end_sec - start_sec, 6)
            if duration_sec < MIN_SHORTS_DURATION_SEC:
                continue
            if duration_sec > MAX_SHORTS_DURATION_SEC:
                break

            if _overlaps_any_blackout(start_sec, end_sec, source.sponsor_blackout_ranges):
                # Sponsor/outro blackout intervals strictly zero out candidate utility.
                continue

            span_utterances = utterances[i : j + 1]
            excerpt = " ".join(u.text.strip() for u in span_utterances)
            word_count = len(_WORD_RE.findall(excerpt))

            spike_z, norm_ret = _score_retention_spike_z(
                start_sec, end_sec, source.retention_curve, base_mean, base_std
            )
            hook_score = _score_hook_curiosity(span_utterances[0].text)
            payoff_score = _score_payoff_completeness(span_utterances[-1].text, len(span_utterances))
            pacing_score = _score_pacing_wpm_fit(word_count, duration_sec)

            composite = round(
                0.38 * norm_ret + 0.24 * hook_score + 0.24 * payoff_score + 0.14 * pacing_score,
                6,
            )
            if composite <= 0.0:
                continue

            candidates.append(
                ShortsCandidateWindow(
                    start_utterance_idx=i,
                    end_utterance_idx=j,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    duration_sec=duration_sec,
                    transcript_excerpt=excerpt,
                    retention_spike_z=spike_z,
                    hook_curiosity_density=hook_score,
                    payoff_completeness=payoff_score,
                    pacing_wpm_fit=pacing_score,
                    composite_utility=composite,
                )
            )

    if not candidates:
        return []

    candidates.sort(key=lambda c: (c.end_sec, c.start_sec, c.start_utterance_idx, c.end_utterance_idx))
    m_total = len(candidates)
    ends = [c.end_sec for c in candidates]
    # p[idx] (for 1-based candidate idx) is the 1-based count of compatible predecessors
    # whose end_sec <= candidate.start_sec - min_gap_sec.
    pred = [0] * (m_total + 1)
    for idx in range(1, m_total + 1):
        threshold = candidates[idx - 1].start_sec - min_gap_sec + 1e-9
        pred[idx] = bisect.bisect_right(ends, threshold)

    cap_k = min(max_clips, m_total)
    dp = [[0.0] * (m_total + 1) for _ in range(cap_k + 1)]
    take = [[False] * (m_total + 1) for _ in range(cap_k + 1)]

    for c_used in range(1, cap_k + 1):
        for idx in range(1, m_total + 1):
            skip_val = dp[c_used][idx - 1]
            cand_val = dp[c_used - 1][pred[idx]] + candidates[idx - 1].composite_utility
            if cand_val > skip_val + 1e-12:
                dp[c_used][idx] = cand_val
                take[c_used][idx] = True
            else:
                dp[c_used][idx] = skip_val

    best_k = max(range(1, cap_k + 1), key=lambda k: dp[k][m_total])
    chosen: list[ShortsCandidateWindow] = []
    cur_k = best_k
    cur_idx = m_total
    while cur_k > 0 and cur_idx > 0:
        if take[cur_k][cur_idx]:
            chosen.append(candidates[cur_idx - 1])
            cur_idx = pred[cur_idx]
            cur_k -= 1
        else:
            cur_idx -= 1

    chosen.reverse()
    return chosen


def _detect_dangling_opening_token(opening_text: str) -> str | None:
    words = _WORD_RE.findall(opening_text.strip())
    if not words:
        return None
    first = words[0].lower()
    if first in _DANGLING_OPENING_TOKENS:
        return words[0]
    return None


def _resolve_nearest_antecedent(
    utterances: Sequence[TranscriptUtterance],
    start_utterance_idx: int,
    *,
    max_lookback: int = 6,
) -> str | None:
    if start_utterance_idx <= 0:
        return None
    lower_bound = max(0, start_utterance_idx - max_lookback)

    # Priority 1: nearest explicit entity_mentions in preceding utterances.
    for idx in range(start_utterance_idx - 1, lower_bound - 1, -1):
        mentions = [m.strip() for m in utterances[idx].entity_mentions if m.strip()]
        if mentions:
            return mentions[-1]

    # Priority 2: capitalized technical or proper noun phrases in preceding utterances.
    stop_Initials = {
        "The",
        "This",
        "That",
        "These",
        "Those",
        "Why",
        "How",
        "When",
        "Where",
        "What",
        "It",
        "They",
        "However",
        "Because",
        "Therefore",
        "Bounding",
        "Isolating",
        "Locking",
        "Batching",
        "Welcome",
        "Use",
        "Thanks",
        "Subscribe",
    }
    for idx in range(start_utterance_idx - 1, lower_bound - 1, -1):
        matches = _PROPER_NOUN_PHRASE_RE.findall(utterances[idx].text)
        filtered = [phrase.strip() for phrase in matches if phrase.split()[0] not in stop_Initials]
        if filtered:
            return filtered[-1]
    return None


def _cap_to_max_words(text: str, max_words: int = 8) -> str:
    words = text.strip().split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words])


def _extract_topic_anchor(utterance: TranscriptUtterance) -> str:
    if utterance.entity_mentions:
        return utterance.entity_mentions[0].strip()
    words = [w for w in _WORD_RE.findall(utterance.text) if len(w) > 3]
    return " ".join(words[:2]) if words else "pipeline"


def synthesize_standalone_cold_open(
    source: LongformSourceTranscript,
    window: ShortsCandidateWindow,
    *,
    strict_standalone: bool = True,
    spoken_words_per_sec: float = DEFAULT_SPOKEN_WORDS_PER_SEC,
) -> StandaloneColdOpenRewrite:
    """Resolve mid-video dangling pronouns and synthesize <=8-word cold open + loop seam."""
    if spoken_words_per_sec <= 0.0:
        raise ShortsRemixSourceError("spoken_words_per_sec must be > 0")
    if window.end_utterance_idx >= len(source.utterances):
        raise ShortsRemixSourceError("Window utterance index exceeds source transcript length")

    opening_utt = source.utterances[window.start_utterance_idx]
    dangling = _detect_dangling_opening_token(opening_utt.text)
    antecedent: str | None = None

    if dangling is not None:
        antecedent = _resolve_nearest_antecedent(source.utterances, window.start_utterance_idx)
        if antecedent is None and strict_standalone:
            raise ShortsRemixSourceError(
                f"Unresolvable dangling cold-open token {dangling!r} at utterance "
                f"{window.start_utterance_idx} with no preceding antecedent"
            )

    remaining_sec = round(MAX_SHORTS_DURATION_SEC - window.duration_sec, 6)
    if remaining_sec < 0.0:
        raise ShortsRemixSourceError(
            f"Clip duration {window.duration_sec}s already exceeds {MAX_SHORTS_DURATION_SEC}s ceiling"
        )

    max_total_added_words = int(math.floor(remaining_sec * spoken_words_per_sec))
    if max_total_added_words < 2:
        raise ShortsRemixSourceError(
            f"Clip duration {window.duration_sec}s leaves insufficient margin for standalone hook "
            f"under {MAX_SHORTS_DURATION_SEC}s Shorts ceiling"
        )

    cold_budget = min(8, max(1, max_total_added_words // 2 + (max_total_added_words % 2)))
    loop_budget = min(8, max(1, max_total_added_words - cold_budget))

    if dangling is not None and antecedent is not None:
        ant_words = antecedent.split()
        if len(ant_words) >= cold_budget:
            cold_open_bridge = " ".join(ant_words[:cold_budget]) + ":"
        elif len(ant_words) + 3 <= cold_budget:
            cold_open_bridge = f"Inside {antecedent}, watch this:"
        elif len(ant_words) + 1 <= cold_budget:
            cold_open_bridge = f"Regarding {antecedent}:"
        else:
            cold_open_bridge = f"{antecedent}:"
    elif dangling is not None:
        cold_open_bridge = _cap_to_max_words("Critical architecture detail:", cold_budget)
    else:
        topic = _extract_topic_anchor(opening_utt)
        top_words = topic.split()
        if len(top_words) + 3 <= cold_budget:
            cold_open_bridge = f"The {topic} bottleneck explained:"
        else:
            cold_open_bridge = _cap_to_max_words(f"{topic} breakdown:", cold_budget)

    cold_open_bridge = _cap_to_max_words(cold_open_bridge, min(8, cold_budget))
    loop_bridge_line = _cap_to_max_words(
        "Which brings us right back—",
        min(8, loop_budget),
    )

    added_words = len(cold_open_bridge.split()) + len(loop_bridge_line.split())
    estimated_total = round(window.duration_sec + (added_words / spoken_words_per_sec), 4)
    if estimated_total > MAX_SHORTS_DURATION_SEC:
        raise ShortsRemixSourceError(
            f"Synthesized Short duration {estimated_total}s exceeds {MAX_SHORTS_DURATION_SEC}s ceiling"
        )

    return StandaloneColdOpenRewrite(
        start_utterance_idx=window.start_utterance_idx,
        end_utterance_idx=window.end_utterance_idx,
        had_dangling_opening=dangling is not None,
        dangling_token=dangling,
        resolved_antecedent=antecedent,
        cold_open_bridge=cold_open_bridge,
        loop_bridge_line=loop_bridge_line,
        estimated_total_duration_sec=estimated_total,
    )


def schedule_remix_drip_waterfall(
    *,
    parent_video_id: str,
    tentpole_publish_epoch: int,
    windows: Sequence[ShortsCandidateWindow],
    cold_opens: Sequence[StandaloneColdOpenRewrite],
    min_spacing_hours: float = MIN_DRIP_SPACING_HOURS,
    custom_offsets_hours: Sequence[float] | None = None,
    existing_scheduled_epochs: Sequence[int] = (),
) -> list[ScheduledShortsWaterfallSlot]:
    """Schedule Shorts in a post-tentpole drip waterfall with cannibalization and spacing guards."""
    valid_vid = _validate_youtube_video_id(parent_video_id)
    if len(windows) != len(cold_opens):
        raise ShortsRemixSourceError("windows and cold_opens counts must match")
    if min_spacing_hours < MIN_DRIP_SPACING_HOURS:
        raise ShortsRemixSourceError(f"min_spacing_hours must be >= {MIN_DRIP_SPACING_HOURS}h")
    if not windows:
        return []

    if custom_offsets_hours is not None:
        if len(custom_offsets_hours) != len(windows):
            raise ShortsRemixSourceError("custom_offsets_hours length must match windows length")
        offsets = [float(h) for h in custom_offsets_hours]
    else:
        # Default post-tentpole waterfall: +24h, +72h, +120h, ...
        offsets = [24.0 + 48.0 * idx for idx in range(len(windows))]

    min_spacing_sec = int(round(min_spacing_hours * 3600.0))
    cannibal_low_epoch = tentpole_publish_epoch + int(CANNIBALIZATION_PRE_HOURS * 3600)
    cannibal_high_epoch = tentpole_publish_epoch + int(CANNIBALIZATION_POST_HOURS * 3600)

    scheduled_epochs: list[int] = []
    slots: list[ScheduledShortsWaterfallSlot] = []

    for idx, (win, cold, offset_hr) in enumerate(zip(windows, cold_opens, offsets, strict=True)):
        pub_epoch = tentpole_publish_epoch + int(round(offset_hr * 3600.0))
        if cannibal_low_epoch <= pub_epoch <= cannibal_high_epoch:
            raise ShortsRemixCollisionError(
                f"Slot {idx} offset {offset_hr}h cannibalizes Longform launch blackout "
                f"[{CANNIBALIZATION_PRE_HOURS}h, +{CANNIBALIZATION_POST_HOURS}h]"
            )

        for prev_epoch in (*scheduled_epochs, *existing_scheduled_epochs):
            if abs(pub_epoch - prev_epoch) < min_spacing_sec:
                raise ShortsRemixCollisionError(
                    f"Slot {idx} at {pub_epoch} violates minimum spacing {min_spacing_hours}h "
                    f"against scheduled slot {prev_epoch}"
                )

        scheduled_epochs.append(pub_epoch)
        utm_campaign = f"shorts_waterfall_{valid_vid}"
        start_ms = int(round(win.start_sec * 1000))
        end_ms = int(round(win.end_sec * 1000))
        utm_content = f"clip_{idx:02d}_{start_ms}_{end_ms}"
        query = urlencode(
            {
                "v": valid_vid,
                "t": f"{int(win.start_sec)}s",
                "utm_source": "youtube_shorts",
                "utm_medium": "related_video",
                "utm_campaign": utm_campaign,
                "utm_content": utm_content,
            }
        )
        deeplink = f"https://www.youtube.com/watch?{query}"

        slots.append(
            ScheduledShortsWaterfallSlot(
                slot_index=idx,
                offset_hours=offset_hr,
                scheduled_publish_epoch=pub_epoch,
                related_video_id=valid_vid,
                utm_campaign=utm_campaign,
                utm_content=utm_content,
                funnel_deeplink_url=deeplink,
                window=win,
                cold_open=cold,
            )
        )

    slots.sort(key=lambda s: (s.scheduled_publish_epoch, s.slot_index))
    return slots


def _compute_plan_digest(
    *,
    tenant_id: str,
    parent_video_id: str,
    plan_version: int,
    tentpole_publish_epoch: int,
    min_gap_sec: float,
    slots: Sequence[ScheduledShortsWaterfallSlot],
) -> str:
    canonical_obj = {
        "min_gap_sec": round(min_gap_sec, 6),
        "parent_video_id": parent_video_id,
        "plan_version": plan_version,
        "slots": [s.model_dump(mode="json") for s in slots],
        "tenant_id": tenant_id,
        "tentpole_publish_epoch": tentpole_publish_epoch,
    }
    raw = json.dumps(
        canonical_obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(b"shorts-remix-plan-v1\x00" + raw.encode("utf-8")).hexdigest()


def build_shorts_remix_plan(
    source: LongformSourceTranscript,
    *,
    tenant_id: str,
    plan_version: int = 1,
    tentpole_publish_epoch: int,
    max_clips: int = 4,
    min_gap_sec: float = MIN_INTER_CLIP_GAP_SEC,
    min_spacing_hours: float = MIN_DRIP_SPACING_HOURS,
    custom_offsets_hours: Sequence[float] | None = None,
    strict_standalone: bool = True,
) -> ShortsRemixPlanRecord:
    """End-to-end builder: DP window selection -> cold-open synthesis -> drip waterfall schedule."""
    norm_tenant = _validate_tenant_id(tenant_id)
    if plan_version < 1:
        raise ShortsRemixSourceError("plan_version must be >= 1")

    windows = select_shorts_remix_windows(
        source,
        max_clips=max_clips,
        min_gap_sec=min_gap_sec,
    )
    cold_opens = [
        synthesize_standalone_cold_open(
            source,
            win,
            strict_standalone=strict_standalone,
        )
        for win in windows
    ]
    slots = schedule_remix_drip_waterfall(
        parent_video_id=source.parent_video_id,
        tentpole_publish_epoch=tentpole_publish_epoch,
        windows=windows,
        cold_opens=cold_opens,
        min_spacing_hours=min_spacing_hours,
        custom_offsets_hours=custom_offsets_hours,
    )
    digest = _compute_plan_digest(
        tenant_id=norm_tenant,
        parent_video_id=source.parent_video_id,
        plan_version=plan_version,
        tentpole_publish_epoch=tentpole_publish_epoch,
        min_gap_sec=min_gap_sec,
        slots=slots,
    )
    return ShortsRemixPlanRecord(
        tenant_id=norm_tenant,
        parent_video_id=source.parent_video_id,
        plan_version=plan_version,
        tentpole_publish_epoch=tentpole_publish_epoch,
        min_gap_sec=min_gap_sec,
        slots=slots,
        plan_digest=digest,
    )


def _validate_safe_db_path(db_path: Path) -> Path:
    raw = Path(db_path)
    if raw.is_symlink():
        raise ShortsRemixSourceError(f"Refusing symlink SQLite database path: {raw}")
    abs_path = Path(os.path.abspath(os.fspath(raw)))
    if os.path.islink(abs_path):
        raise ShortsRemixSourceError(f"Refusing symlink SQLite database path: {abs_path}")
    for ancestor in abs_path.parents:
        if os.path.islink(ancestor):
            raise ShortsRemixSourceError(f"Refusing database path under symlink directory: {ancestor}")
    return abs_path


class ShortsRemixStore:
    """SQLite WAL-backed persistence for tenant-isolated Longform-to-Shorts remix waterfall plans."""

    def __init__(self, db_path: Path | str) -> None:
        safe_path = _validate_safe_db_path(Path(db_path))
        safe_path.parent.mkdir(parents=True, exist_ok=True)
        _validate_safe_db_path(safe_path)
        self._db_path = safe_path
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if os.path.islink(self._db_path):
            raise ShortsRemixSourceError(f"Refusing symlink SQLite database: {self._db_path}")
        conn = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shorts_remix_plans (
                        tenant_id TEXT NOT NULL,
                        parent_video_id TEXT NOT NULL,
                        plan_version INTEGER NOT NULL CHECK (plan_version >= 1),
                        tentpole_publish_epoch INTEGER NOT NULL,
                        min_gap_sec REAL NOT NULL,
                        plan_digest TEXT NOT NULL,
                        plan_json TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, parent_video_id, plan_version)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shorts_remix_slots (
                        tenant_id TEXT NOT NULL,
                        parent_video_id TEXT NOT NULL,
                        plan_version INTEGER NOT NULL,
                        slot_index INTEGER NOT NULL,
                        offset_hours REAL NOT NULL,
                        scheduled_publish_epoch INTEGER NOT NULL,
                        related_video_id TEXT NOT NULL,
                        start_sec REAL NOT NULL,
                        end_sec REAL NOT NULL,
                        duration_sec REAL NOT NULL,
                        composite_utility REAL NOT NULL,
                        cold_open_bridge TEXT NOT NULL,
                        loop_bridge_line TEXT NOT NULL,
                        funnel_deeplink_url TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, parent_video_id, plan_version, slot_index),
                        FOREIGN KEY (tenant_id, parent_video_id, plan_version)
                            REFERENCES shorts_remix_plans(tenant_id, parent_video_id, plan_version)
                            ON DELETE CASCADE
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, Any]:
        """Inspect live SQLite WAL, foreign_keys, and busy_timeout settings."""
        with self._connect() as conn:
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            return {
                "journal_mode": str(jm),
                "foreign_keys": int(fk),
                "busy_timeout": int(bt),
            }

    def save_remix_plan(self, plan: ShortsRemixPlanRecord) -> ShortsRemixPlanRecord:
        """Idempotently persist `(tenant_id, parent_video_id, plan_version)` or raise 409 on mismatch."""
        norm_tenant = _validate_tenant_id(plan.tenant_id)
        valid_vid = _validate_youtube_video_id(plan.parent_video_id)
        recomputed_digest = _compute_plan_digest(
            tenant_id=norm_tenant,
            parent_video_id=valid_vid,
            plan_version=plan.plan_version,
            tentpole_publish_epoch=plan.tentpole_publish_epoch,
            min_gap_sec=plan.min_gap_sec,
            slots=plan.slots,
        )
        if not hmac.compare_digest(plan.plan_digest, recomputed_digest):
            raise ShortsRemixSourceError("Plan digest does not match canonical slot payload")

        serialized = json.dumps(
            plan.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT plan_digest, plan_json
                    FROM shorts_remix_plans
                    WHERE tenant_id = ? AND parent_video_id = ? AND plan_version = ?
                    """,
                    (norm_tenant, valid_vid, plan.plan_version),
                ).fetchone()
                if existing is not None:
                    if not hmac.compare_digest(str(existing["plan_digest"]), plan.plan_digest):
                        raise ShortsRemixCollisionError(
                            f"Conflicting remix plan already exists for "
                            f"({norm_tenant}, {valid_vid}, v{plan.plan_version})"
                        )
                    conn.execute("COMMIT")
                    return ShortsRemixPlanRecord.model_validate(json.loads(str(existing["plan_json"])))

                conn.execute(
                    """
                    INSERT INTO shorts_remix_plans (
                        tenant_id, parent_video_id, plan_version,
                        tentpole_publish_epoch, min_gap_sec, plan_digest, plan_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_tenant,
                        valid_vid,
                        plan.plan_version,
                        plan.tentpole_publish_epoch,
                        plan.min_gap_sec,
                        plan.plan_digest,
                        serialized,
                    ),
                )
                for slot in plan.slots:
                    conn.execute(
                        """
                        INSERT INTO shorts_remix_slots (
                            tenant_id, parent_video_id, plan_version, slot_index,
                            offset_hours, scheduled_publish_epoch, related_video_id,
                            start_sec, end_sec, duration_sec, composite_utility,
                            cold_open_bridge, loop_bridge_line, funnel_deeplink_url
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            norm_tenant,
                            valid_vid,
                            plan.plan_version,
                            slot.slot_index,
                            slot.offset_hours,
                            slot.scheduled_publish_epoch,
                            slot.related_video_id,
                            slot.window.start_sec,
                            slot.window.end_sec,
                            slot.window.duration_sec,
                            slot.window.composite_utility,
                            slot.cold_open.cold_open_bridge,
                            slot.cold_open.loop_bridge_line,
                            slot.funnel_deeplink_url,
                        ),
                    )
                conn.execute("COMMIT")
                return plan
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_remix_plan(
        self,
        tenant_id: str,
        parent_video_id: str,
        *,
        plan_version: int = 1,
    ) -> ShortsRemixPlanRecord:
        """Fetch a persisted remix plan for `tenant_id`, raising 404 if missing or cross-tenant."""
        norm_tenant = _validate_tenant_id(tenant_id)
        valid_vid = _validate_youtube_video_id(parent_video_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT plan_json
                FROM shorts_remix_plans
                WHERE tenant_id = ? AND parent_video_id = ? AND plan_version = ?
                """,
                (norm_tenant, valid_vid, plan_version),
            ).fetchone()
            if row is None:
                raise ShortsRemixNotFoundError(
                    f"Shorts remix plan not found for ({norm_tenant}, {valid_vid}, v{plan_version})"
                )
            return ShortsRemixPlanRecord.model_validate(json.loads(str(row["plan_json"])))

    def list_tenant_plans(self, tenant_id: str) -> list[ShortsRemixPlanRecord]:
        """List all persisted Shorts remix plans for `tenant_id`, raising 404 if tenant unknown."""
        norm_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT plan_json
                FROM shorts_remix_plans
                WHERE tenant_id = ?
                ORDER BY parent_video_id ASC, plan_version ASC
                """,
                (norm_tenant,),
            ).fetchall()
            if not rows:
                raise ShortsRemixNotFoundError(f"No Shorts remix plans found for tenant {norm_tenant!r}")
            return [ShortsRemixPlanRecord.model_validate(json.loads(str(r["plan_json"]))) for r in rows]
