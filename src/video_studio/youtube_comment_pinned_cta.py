"""YouTube Shorts-to-Longform relatedVideo selector, end-screen validator, and FTC UTM CTA packager.

Provides pure-stdlib + Pydantic deterministic funnel validation and SQLite WAL persistence:
1. ``select_best_related_longform``: validates 11-char YouTube IDs and ranks same-channel Longform
   candidates by lexical/tag overlap, content-pillar alignment, and Bayesian-smoothed historical
   bridge yield (``bridge_ctr * avg_view_duration_s``) weighted by RPM, plus a ``<= 35``-char callout.
2. ``validate_endscreen_layout``: enforces YouTube 16:9 Longform end-screen timing, element-type,
   ``[0.05..0.95]`` safe-zone, minimum pixel dimensions, and ``>= 12px`` concurrent pairwise gap.
3. ``build_pinned_cta_comment``: validates public ``https://`` FQDNs (blocking URL shorteners,
   userinfo, and loopback/RFC1918/link-local/metadata IPs), preserves query params while injecting
   deterministic UTM tags, enforces FTC 16 CFR Part 255 above-the-fold disclosure inside the first
   120 characters, and blocks clickable comment URLs on Shorts.
4. ``FunnelPackReceipt`` & ``YouTubeFunnelStore``: HMAC-SHA256 tamper-evident receipts and
   tenant-isolated SQLite WAL storage with ``O_NOFOLLOW`` / symlink ``422`` guards.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import sqlite3
import sys
import urllib.parse
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

_YT_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_PLAYLIST_ID_RE = re.compile(r"^(?:PL|UU|LL|FL|RD|OLAK5uy_)[A-Za-z0-9_-]{8,64}$")
_CAMPAIGN_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_CONTENT_TAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_INLINE_SCHEME_URL_RE = re.compile(r"(?i)\b(?:https?|ftp|javascript|data)://[^\s<>()\"']+")
_BARE_SHORTENER_RE = re.compile(
    r"(?i)\b(?:bit\.ly|bitly\.com|tinyurl\.com|t\.co|goo\.gl|ow\.ly|is\.gd|buff\.ly|"
    r"rebrand\.ly|cutt\.ly|shorturl\.at|rb\.gy|tiny\.cc|bl\.ink|lnkd\.in|amzn\.to)/[A-Za-z0-9_-]+"
)

_BLOCKED_SHORTENER_DOMAINS: frozenset[str] = frozenset(
    {
        "bit.ly",
        "bitly.com",
        "tinyurl.com",
        "t.co",
        "goo.gl",
        "ow.ly",
        "is.gd",
        "buff.ly",
        "rebrand.ly",
        "cutt.ly",
        "shorturl.at",
        "rb.gy",
        "tiny.cc",
        "bl.ink",
        "lnkd.in",
        "amzn.to",
    }
)

_RESERVED_NONPUBLIC_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".onion",
    ".invalid",
    ".test",
    ".example",
    ".home.arpa",
)

_BLOCKED_EXACT_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "your",
        "into",
        "how",
        "why",
        "what",
        "when",
        "where",
        "who",
        "are",
        "was",
        "were",
        "our",
        "out",
        "all",
        "any",
        "can",
        "you",
        "not",
        "but",
    }
)

_UTM_KEYS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_content",
    }
)

_REDACTED_REPR = "<redacted>"
_FLOAT_EPS = 1e-6

EndscreenElementKind = Literal[
    "best_for_viewer",
    "most_recent",
    "specific_video",
    "playlist",
    "subscribe",
]
VideoFormatKind = Literal["longform", "short"]


class YouTubeFunnelError(Exception):
    """Base error for YouTube funnel selection, layout validation, and CTA packaging."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class EndscreenViolation(BaseModel):
    """Single structured violation reported by ``validate_endscreen_layout``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    message: str
    element_id: str | None = None
    peer_element_id: str | None = None


class YouTubeFunnelValidationError(YouTubeFunnelError):
    """Raised with HTTP 422 semantics on invalid IDs, unsafe URLs, FTC/layout violations, or tamper."""

    status_code: int = 422

    def __init__(
        self,
        detail: str,
        *,
        violations: Sequence[EndscreenViolation] = (),
    ) -> None:
        super().__init__(detail, status_code=422)
        self.violations: tuple[EndscreenViolation, ...] = tuple(violations)


class YouTubeFunnelNotFoundError(YouTubeFunnelError):
    """Raised with HTTP 404 semantics when a funnel pack is missing or belongs to another tenant."""

    status_code: int = 404

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=404)


class YouTubeFunnelConflictError(YouTubeFunnelError):
    """Raised with HTTP 409 semantics when an idempotency tag is reused with a different payload."""

    status_code: int = 409

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=409)


def validate_youtube_video_id(video_id: str, *, field_name: str = "video_id") -> str:
    """Validate an exact 11-character ``[A-Za-z0-9_-]{11}`` YouTube video identifier."""
    if not isinstance(video_id, str) or not _YT_VIDEO_ID_RE.fullmatch(video_id):
        raise YouTubeFunnelValidationError(f"Invalid {field_name}: must match 11-char [A-Za-z0-9_-]{{11}} YouTube ID")
    return video_id


def _validate_nonempty_identifier(value: str, *, field_name: str, max_len: int = 128) -> str:
    if not isinstance(value, str):
        raise YouTubeFunnelValidationError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len:
        raise YouTubeFunnelValidationError(f"{field_name} must be non-empty and <= {max_len} characters")
    if any(ord(ch) < 32 for ch in cleaned):
        raise YouTubeFunnelValidationError(f"{field_name} must not contain control characters")
    return cleaned


def _tokenize_content(text: str) -> frozenset[str]:
    tokens = _WORD_RE.findall(text.lower())
    return frozenset(tok for tok in tokens if tok not in _STOPWORDS)


def _normalize_tags(tags: Sequence[str]) -> frozenset[str]:
    out: set[str] = set()
    for raw in tags:
        cleaned = " ".join(raw.strip().lower().split())
        if cleaned:
            out.add(cleaned)
    return frozenset(out)


def _overlap_similarity(source_items: frozenset[str], candidate_items: frozenset[str]) -> float:
    if not source_items or not candidate_items:
        return 0.0
    inter = len(source_items & candidate_items)
    if inter == 0:
        return 0.0
    union = len(source_items | candidate_items)
    jaccard = inter / union
    recall = inter / len(source_items)
    return 0.5 * jaccard + 0.5 * recall


def _format_pointer_callout(
    *,
    pointer_hint: str | None,
    pillar: str,
    matched_terms: Sequence[str],
    max_chars: int = 35,
) -> str:
    if pointer_hint is not None:
        cleaned = " ".join(pointer_hint.strip().split())
        if not cleaned:
            raise YouTubeFunnelValidationError("pointer_hint must not be blank when provided")
        if any(ord(ch) < 32 for ch in cleaned):
            raise YouTubeFunnelValidationError("pointer_hint must not contain control characters")
        if len(cleaned) <= max_chars:
            return cleaned
        words = cleaned.split(" ")
        kept: list[str] = []
        for word in words:
            candidate = word if not kept else f"{' '.join(kept)} {word}"
            if len(candidate) <= max_chars:
                kept.append(word)
            else:
                break
        if kept:
            return " ".join(kept)
        return cleaned[:max_chars].rstrip()

    topic = ""
    if matched_terms:
        topic = sorted(matched_terms, key=lambda t: (-len(t), t))[0]
    else:
        topic = pillar.replace("_", " ").replace("-", " ").strip()
    candidate_callout = f"Full {topic} guide below" if topic else "Full breakdown linked below"
    candidate_callout = " ".join(candidate_callout.split())
    if len(candidate_callout) <= max_chars:
        return candidate_callout
    return "Full breakdown linked below"[:max_chars]


class BridgeScoringPolicy(BaseModel):
    """Bayesian cold-start prior and weighting policy for Shorts-to-Longform selection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prior_impressions: float = 250.0
    prior_ctr: float = 0.035
    prior_retention_ratio: float = 0.40
    prior_avd_cap_s: float = 720.0
    base_relevance_floor: float = 0.15
    lexical_tag_weight: float = 0.55
    pillar_weight: float = 0.30

    @model_validator(mode="after")
    def _check_bounds(self) -> BridgeScoringPolicy:
        if self.prior_impressions <= 0.0 or not math.isfinite(self.prior_impressions):
            raise YouTubeFunnelValidationError("prior_impressions must be finite and > 0")
        if not (0.0 < self.prior_ctr < 1.0):
            raise YouTubeFunnelValidationError("prior_ctr must be in (0, 1)")
        if not (0.0 < self.prior_retention_ratio <= 1.0):
            raise YouTubeFunnelValidationError("prior_retention_ratio must be in (0, 1]")
        if self.prior_avd_cap_s < 60.0 or not math.isfinite(self.prior_avd_cap_s):
            raise YouTubeFunnelValidationError("prior_avd_cap_s must be >= 60.0")
        return self


class ShortBridgeSource(BaseModel):
    """Metadata for a YouTube Short needing a ``relatedVideo`` Longform bridge."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    short_video_id: str
    channel_id: str
    title: str
    hook_summary: str = ""
    tags: tuple[str, ...] = ()
    pillar: str
    pointer_hint: str | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> ShortBridgeSource:
        validate_youtube_video_id(self.short_video_id, field_name="short_video_id")
        _validate_nonempty_identifier(self.channel_id, field_name="channel_id")
        _validate_nonempty_identifier(self.title, field_name="title", max_len=200)
        _validate_nonempty_identifier(self.pillar, field_name="pillar", max_len=80)
        return self


class LongformBridgeCandidate(BaseModel):
    """Candidate same-channel Longform video for a Short's ``relatedVideo`` slot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_id: str
    channel_id: str
    title: str
    summary: str = ""
    tags: tuple[str, ...] = ()
    pillar: str
    duration_s: float
    rpm_usd: float = 8.0
    bridge_impressions: int = 0
    bridge_clicks: int = 0
    avg_view_duration_s: float | None = None
    privacy_status: Literal["public", "unlisted", "private"] = "public"

    @model_validator(mode="after")
    def _validate_candidate(self) -> LongformBridgeCandidate:
        validate_youtube_video_id(self.video_id, field_name="video_id")
        _validate_nonempty_identifier(self.channel_id, field_name="channel_id")
        _validate_nonempty_identifier(self.title, field_name="title", max_len=200)
        _validate_nonempty_identifier(self.pillar, field_name="pillar", max_len=80)
        if not math.isfinite(self.duration_s) or self.duration_s < 60.0:
            raise YouTubeFunnelValidationError("Longform candidate duration_s must be finite and >= 60.0 seconds")
        if not math.isfinite(self.rpm_usd) or self.rpm_usd <= 0.0:
            raise YouTubeFunnelValidationError("rpm_usd must be finite and > 0.0")
        if self.bridge_impressions < 0 or self.bridge_clicks < 0:
            raise YouTubeFunnelValidationError("bridge_impressions and bridge_clicks must be >= 0")
        if self.bridge_clicks > self.bridge_impressions:
            raise YouTubeFunnelValidationError("bridge_clicks cannot exceed bridge_impressions")
        if self.avg_view_duration_s is not None:
            if (
                not math.isfinite(self.avg_view_duration_s)
                or self.avg_view_duration_s < 0.0
                or self.avg_view_duration_s > self.duration_s + _FLOAT_EPS
            ):
                raise YouTubeFunnelValidationError("avg_view_duration_s must be finite and within [0.0, duration_s]")
        return self


class RankedLongformCandidate(BaseModel):
    """Scored Longform bridge candidate with transparent relevance & yield telemetry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_id: str
    lexical_tag_score: float
    pillar_match: bool
    cold_start_applied: bool
    effective_bridge_ctr: float
    effective_avd_s: float
    bridge_yield_s: float
    expected_rpm_per_1k_shorts: float
    total_score: float


class RelatedVideoSelectionResult(BaseModel):
    """Deterministic Shorts-to-Longform ``relatedVideo`` match output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    short_video_id: str
    channel_id: str
    selected_video_id: str
    pointer_callout: str
    pointer_char_count: int
    ranked_candidates: tuple[RankedLongformCandidate, ...]


def select_best_related_longform(
    short: ShortBridgeSource,
    candidates: Sequence[LongformBridgeCandidate],
    *,
    policy: BridgeScoringPolicy | None = None,
) -> RelatedVideoSelectionResult:
    """Score same-channel Longform candidates and return the highest-expected-RPM target."""
    if not candidates:
        raise YouTubeFunnelValidationError(
            "At least one LongformBridgeCandidate is required for relatedVideo selection"
        )

    cfg = policy or BridgeScoringPolicy()
    short_tokens = _tokenize_content(f"{short.title} {short.hook_summary}")
    short_tags = _normalize_tags(short.tags)
    short_pillar = short.pillar.strip().lower()

    seen_ids: set[str] = set()
    scored: list[tuple[RankedLongformCandidate, frozenset[str]]] = []

    for cand in candidates:
        if cand.video_id in seen_ids:
            raise YouTubeFunnelValidationError(f"Duplicate candidate video_id: {cand.video_id}")
        seen_ids.add(cand.video_id)

        if cand.video_id == short.short_video_id:
            raise YouTubeFunnelValidationError("Candidate Longform video_id cannot equal short_video_id")
        if cand.channel_id.strip() != short.channel_id.strip():
            raise YouTubeFunnelValidationError(
                "YouTube relatedVideo target must belong to the same channel_id as the Short"
            )
        if cand.privacy_status == "private":
            continue

        cand_tokens = _tokenize_content(f"{cand.title} {cand.summary}")
        cand_tags = _normalize_tags(cand.tags)

        lex_sim = _overlap_similarity(short_tokens, cand_tokens)
        tag_sim = _overlap_similarity(short_tags, cand_tags)
        if short_tags or cand_tags:
            lexical_tag_score = 0.55 * lex_sim + 0.45 * tag_sim
        else:
            lexical_tag_score = lex_sim

        pillar_match = cand.pillar.strip().lower() == short_pillar
        pillar_val = 1.0 if pillar_match else 0.0

        cold_start_applied = cand.bridge_impressions == 0 or cand.avg_view_duration_s is None
        denom = cand.bridge_impressions + cfg.prior_impressions
        effective_ctr = (cand.bridge_clicks + cfg.prior_impressions * cfg.prior_ctr) / denom

        prior_avd_s = cfg.prior_retention_ratio * min(cand.duration_s, cfg.prior_avd_cap_s)
        if cand.avg_view_duration_s is not None and cand.bridge_impressions > 0:
            effective_avd_s = (
                cand.bridge_impressions * cand.avg_view_duration_s + cfg.prior_impressions * prior_avd_s
            ) / denom
        elif cand.avg_view_duration_s is not None:
            effective_avd_s = 0.5 * cand.avg_view_duration_s + 0.5 * prior_avd_s
        else:
            effective_avd_s = prior_avd_s

        bridge_yield_s = effective_ctr * effective_avd_s
        expected_rpm_per_1k = (bridge_yield_s / 600.0) * cand.rpm_usd * 1000.0
        relevance_factor = (
            cfg.base_relevance_floor + cfg.lexical_tag_weight * lexical_tag_score + cfg.pillar_weight * pillar_val
        )
        total_score = relevance_factor * expected_rpm_per_1k

        matched_words = short_tokens & cand_tokens
        scored.append(
            (
                RankedLongformCandidate(
                    video_id=cand.video_id,
                    lexical_tag_score=round(lexical_tag_score, 6),
                    pillar_match=pillar_match,
                    cold_start_applied=cold_start_applied,
                    effective_bridge_ctr=round(effective_ctr, 6),
                    effective_avd_s=round(effective_avd_s, 4),
                    bridge_yield_s=round(bridge_yield_s, 4),
                    expected_rpm_per_1k_shorts=round(expected_rpm_per_1k, 4),
                    total_score=round(total_score, 4),
                ),
                matched_words,
            )
        )

    if not scored:
        raise YouTubeFunnelValidationError("No eligible public or unlisted Longform candidates available")

    scored.sort(key=lambda item: (-item[0].total_score, item[0].video_id))
    winner, winner_terms = scored[0]
    pointer = _format_pointer_callout(
        pointer_hint=short.pointer_hint,
        pillar=short.pillar,
        matched_terms=tuple(winner_terms),
        max_chars=35,
    )

    return RelatedVideoSelectionResult(
        short_video_id=short.short_video_id,
        channel_id=short.channel_id,
        selected_video_id=winner.video_id,
        pointer_callout=pointer,
        pointer_char_count=len(pointer),
        ranked_candidates=tuple(entry for entry, _ in scored),
    )


class EndscreenElementSpec(BaseModel):
    """Normalized ``[0.0..1.0]`` element placement & active window on a 16:9 YouTube end screen."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    element_id: str
    element_kind: EndscreenElementKind
    start_s: float
    end_s: float
    x_norm: float
    y_norm: float
    width_norm: float
    height_norm: float
    target_video_id: str | None = None
    target_playlist_id: str | None = None

    @model_validator(mode="after")
    def _check_finite(self) -> EndscreenElementSpec:
        _validate_nonempty_identifier(self.element_id, field_name="element_id", max_len=64)
        for fname, fval in (
            ("start_s", self.start_s),
            ("end_s", self.end_s),
            ("x_norm", self.x_norm),
            ("y_norm", self.y_norm),
            ("width_norm", self.width_norm),
            ("height_norm", self.height_norm),
        ):
            if not math.isfinite(fval):
                raise YouTubeFunnelValidationError(f"{fname} must be finite")
        return self


class EndscreenLayoutSpec(BaseModel):
    """Complete Longform 16:9 end-screen layout specification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_id: str
    video_duration_s: float
    elements: tuple[EndscreenElementSpec, ...]
    canvas_width_px: int = 1920
    canvas_height_px: int = 1080
    min_gap_px: float = 12.0

    @model_validator(mode="after")
    def _check_spec(self) -> EndscreenLayoutSpec:
        validate_youtube_video_id(self.video_id, field_name="video_id")
        if not math.isfinite(self.video_duration_s) or self.video_duration_s <= 0.0:
            raise YouTubeFunnelValidationError("video_duration_s must be finite and > 0")
        if self.canvas_width_px <= 0 or self.canvas_height_px <= 0:
            raise YouTubeFunnelValidationError("canvas dimensions must be positive")
        if not math.isfinite(self.min_gap_px) or self.min_gap_px < 0.0:
            raise YouTubeFunnelValidationError("min_gap_px must be finite and >= 0")
        return self


class ResolvedEndscreenBox(BaseModel):
    """Pixel-space bounding box resolved on the target 16:9 canvas."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    element_id: str
    element_kind: EndscreenElementKind
    start_s: float
    end_s: float
    left_px: float
    top_px: float
    right_px: float
    bottom_px: float
    width_px: float
    height_px: float


class EndscreenValidationResult(BaseModel):
    """Outcome of ``validate_endscreen_layout``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_id: str
    passed: bool
    violations: tuple[EndscreenViolation, ...]
    resolved_boxes: tuple[ResolvedEndscreenBox, ...]
    min_concurrent_gap_px: float | None = None


def _box_distance_px(a: ResolvedEndscreenBox, b: ResolvedEndscreenBox) -> float:
    """Signed Euclidean gap in pixels between two axis-aligned boxes (< 0 when intersecting)."""
    sep_x = max(a.left_px - b.right_px, b.left_px - a.right_px)
    sep_y = max(a.top_px - b.bottom_px, b.top_px - a.bottom_px)
    if sep_x < 0.0 and sep_y < 0.0:
        return -min(-sep_x, -sep_y)
    return math.hypot(max(0.0, sep_x), max(0.0, sep_y))


def validate_endscreen_layout(
    spec: EndscreenLayoutSpec,
    *,
    strict: bool = True,
    min_gap_px: float | None = None,
) -> EndscreenValidationResult:
    """Validate YouTube 16:9 end-screen timing, safe-zone, minimum size, and >=12px gap rules."""
    violations: list[EndscreenViolation] = []
    required_gap = spec.min_gap_px if min_gap_px is None else min_gap_px
    if not math.isfinite(required_gap) or required_gap < 0.0:
        raise YouTubeFunnelValidationError("min_gap_px must be finite and >= 0")

    if spec.canvas_width_px * 9 != spec.canvas_height_px * 16:
        violations.append(
            EndscreenViolation(
                code="NON_16_BY_9_CANVAS",
                message=(
                    f"End-screen canvas {spec.canvas_width_px}x{spec.canvas_height_px} "
                    "must have an exact 16:9 aspect ratio"
                ),
            )
        )

    if spec.video_duration_s < 25.0 - _FLOAT_EPS:
        violations.append(
            EndscreenViolation(
                code="VIDEO_TOO_SHORT",
                message=(f"video_duration_s={spec.video_duration_s:.2f}s must be >= 25.0s for YouTube end screens"),
            )
        )

    elem_count = len(spec.elements)
    if elem_count < 1 or elem_count > 4:
        violations.append(
            EndscreenViolation(
                code="ELEMENT_COUNT_OUT_OF_RANGE",
                message=f"End screen must contain 1..4 elements (got {elem_count})",
            )
        )

    video_or_playlist_kinds = {"best_for_viewer", "most_recent", "specific_video", "playlist"}
    if elem_count >= 1 and not any(e.element_kind in video_or_playlist_kinds for e in spec.elements):
        violations.append(
            EndscreenViolation(
                code="MISSING_VIDEO_OR_PLAYLIST_ELEMENT",
                message="YouTube requires at least 1 video or playlist end-screen element",
            )
        )

    window_floor_s = spec.video_duration_s - 20.0
    seen_ids: set[str] = set()
    resolved_boxes: list[ResolvedEndscreenBox] = []

    for elem in spec.elements:
        if elem.element_id in seen_ids:
            violations.append(
                EndscreenViolation(
                    code="DUPLICATE_ELEMENT_ID",
                    message=f"Duplicate element_id '{elem.element_id}'",
                    element_id=elem.element_id,
                )
            )
        seen_ids.add(elem.element_id)

        if elem.element_kind == "specific_video":
            if elem.target_video_id is None or not _YT_VIDEO_ID_RE.fullmatch(elem.target_video_id):
                violations.append(
                    EndscreenViolation(
                        code="INVALID_TARGET_ID",
                        message="specific_video element requires a valid 11-char target_video_id",
                        element_id=elem.element_id,
                    )
                )
        elif elem.element_kind == "playlist":
            if elem.target_playlist_id is None or not _YT_PLAYLIST_ID_RE.fullmatch(elem.target_playlist_id):
                violations.append(
                    EndscreenViolation(
                        code="INVALID_TARGET_ID",
                        message="playlist element requires a valid YouTube target_playlist_id",
                        element_id=elem.element_id,
                    )
                )

        if elem.start_s < window_floor_s - _FLOAT_EPS or elem.end_s > spec.video_duration_s + _FLOAT_EPS:
            violations.append(
                EndscreenViolation(
                    code="WINDOW_OUTSIDE_LAST_20S",
                    message=(
                        f"Element '{elem.element_id}' window [{elem.start_s:.2f}s, {elem.end_s:.2f}s] "
                        f"must lie inside [{window_floor_s:.2f}s, {spec.video_duration_s:.2f}s]"
                    ),
                    element_id=elem.element_id,
                )
            )

        active_dur = elem.end_s - elem.start_s
        if active_dur < 5.0 - _FLOAT_EPS:
            violations.append(
                EndscreenViolation(
                    code="ELEMENT_DURATION_TOO_SHORT",
                    message=(f"Element '{elem.element_id}' duration {active_dur:.2f}s must be >= 5.0s"),
                    element_id=elem.element_id,
                )
            )

        right_norm = elem.x_norm + elem.width_norm
        bottom_norm = elem.y_norm + elem.height_norm
        if (
            elem.width_norm <= 0.0
            or elem.height_norm <= 0.0
            or elem.x_norm < 0.05 - _FLOAT_EPS
            or elem.y_norm < 0.05 - _FLOAT_EPS
            or right_norm > 0.95 + _FLOAT_EPS
            or bottom_norm > 0.95 + _FLOAT_EPS
        ):
            violations.append(
                EndscreenViolation(
                    code="OUTSIDE_SAFE_ZONE",
                    message=(
                        f"Element '{elem.element_id}' normalized bounds "
                        f"[{elem.x_norm:.3f}, {elem.y_norm:.3f}, {right_norm:.3f}, {bottom_norm:.3f}] "
                        "must stay inside safe zone [0.05..0.95]"
                    ),
                    element_id=elem.element_id,
                )
            )

        left_px = elem.x_norm * spec.canvas_width_px
        top_px = elem.y_norm * spec.canvas_height_px
        width_px = elem.width_norm * spec.canvas_width_px
        height_px = elem.height_norm * spec.canvas_height_px

        if elem.element_kind == "subscribe":
            min_w_px, min_h_px = 98.0, 98.0
        else:
            min_w_px, min_h_px = 290.0, 163.0

        if width_px < min_w_px - _FLOAT_EPS or height_px < min_h_px - _FLOAT_EPS:
            violations.append(
                EndscreenViolation(
                    code="BELOW_MIN_PIXEL_SIZE",
                    message=(
                        f"Element '{elem.element_id}' ({elem.element_kind}) size "
                        f"{width_px:.1f}x{height_px:.1f}px is below minimum "
                        f"{min_w_px:.0f}x{min_h_px:.0f}px"
                    ),
                    element_id=elem.element_id,
                )
            )

        resolved_boxes.append(
            ResolvedEndscreenBox(
                element_id=elem.element_id,
                element_kind=elem.element_kind,
                start_s=elem.start_s,
                end_s=elem.end_s,
                left_px=round(left_px, 4),
                top_px=round(top_px, 4),
                right_px=round(left_px + width_px, 4),
                bottom_px=round(top_px + height_px, 4),
                width_px=round(width_px, 4),
                height_px=round(height_px, 4),
            )
        )

    min_concurrent_gap: float | None = None
    for idx_a in range(len(resolved_boxes)):
        box_a = resolved_boxes[idx_a]
        for idx_b in range(idx_a + 1, len(resolved_boxes)):
            box_b = resolved_boxes[idx_b]
            overlap_time = min(box_a.end_s, box_b.end_s) - max(box_a.start_s, box_b.start_s)
            if overlap_time <= _FLOAT_EPS:
                continue
            gap_px = _box_distance_px(box_a, box_b)
            if min_concurrent_gap is None or gap_px < min_concurrent_gap:
                min_concurrent_gap = gap_px
            if gap_px < required_gap - _FLOAT_EPS:
                violations.append(
                    EndscreenViolation(
                        code="PAIRWISE_BOUNDING_BOX_OVERLAP",
                        message=(
                            f"Concurrent elements '{box_a.element_id}' and '{box_b.element_id}' "
                            f"have gap {gap_px:.2f}px < required {required_gap:.1f}px"
                        ),
                        element_id=box_a.element_id,
                        peer_element_id=box_b.element_id,
                    )
                )

    result = EndscreenValidationResult(
        video_id=spec.video_id,
        passed=len(violations) == 0,
        violations=tuple(violations),
        resolved_boxes=tuple(resolved_boxes),
        min_concurrent_gap_px=(round(min_concurrent_gap, 4) if min_concurrent_gap is not None else None),
    )
    if strict and not result.passed:
        summary = "; ".join(f"{v.code}: {v.message}" for v in result.violations)
        raise YouTubeFunnelValidationError(
            f"End-screen validation failed ({len(result.violations)} violation(s)): {summary}",
            violations=result.violations,
        )
    return result


class CtaLinkSpec(BaseModel):
    """Single call-to-action destination link for a Longform pinned comment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str
    url: str
    content_tag: str | None = None

    @model_validator(mode="after")
    def _validate_label(self) -> CtaLinkSpec:
        _validate_nonempty_identifier(self.label, field_name="label", max_len=80)
        if self.content_tag is not None and not _CONTENT_TAG_RE.fullmatch(self.content_tag):
            raise YouTubeFunnelValidationError("content_tag must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
        return self


class PinnedCtaSpec(BaseModel):
    """Input specification for FTC-compliant UTM pinned-comment generation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_id: str
    format_kind: VideoFormatKind
    body_text: str
    campaign_slug: str
    cta_links: tuple[CtaLinkSpec, ...] = ()
    has_affiliate_link: bool = False
    sponsor_name: str | None = None
    related_longform_video_id: str | None = None
    max_links: int = 2

    @model_validator(mode="after")
    def _validate_spec(self) -> PinnedCtaSpec:
        validate_youtube_video_id(self.video_id, field_name="video_id")
        if not self.body_text or not self.body_text.strip():
            raise YouTubeFunnelValidationError("body_text must be non-empty")
        if not _CAMPAIGN_SLUG_RE.fullmatch(self.campaign_slug):
            raise YouTubeFunnelValidationError("campaign_slug must match ^[a-z0-9][a-z0-9_-]{1,63}$")
        if self.max_links < 0 or self.max_links > 5:
            raise YouTubeFunnelValidationError("max_links must be within 0..5")
        if self.related_longform_video_id is not None:
            validate_youtube_video_id(
                self.related_longform_video_id,
                field_name="related_longform_video_id",
            )
            if self.related_longform_video_id == self.video_id:
                raise YouTubeFunnelValidationError("related_longform_video_id cannot equal the Short's own video_id")
        if self.sponsor_name is not None:
            cleaned_sponsor = self.sponsor_name.strip()
            if not cleaned_sponsor or len(cleaned_sponsor) > 48:
                raise YouTubeFunnelValidationError("sponsor_name must be 1..48 characters when provided")
            if any(ord(ch) < 32 for ch in cleaned_sponsor):
                raise YouTubeFunnelValidationError("sponsor_name must not contain newlines or control characters")
        return self


class PinnedCtaCommentPack(BaseModel):
    """Validated, UTM-tagged, FTC-compliant YouTube pinned comment bundle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_id: str
    format_kind: VideoFormatKind
    rendered_comment: str
    char_count: int
    utf8_byte_length: int
    tagged_urls: tuple[str, ...]
    link_count: int
    ftc_disclosure_required: bool
    ftc_disclosure_prepended: bool
    ftc_disclosure_end_char: int | None = None
    related_longform_video_id: str | None = None


def _validate_public_https_url(raw_url: str) -> urllib.parse.SplitResult:
    """Validate that ``raw_url`` uses ``https://`` over a public non-shortener FQDN."""
    if not isinstance(raw_url, str):
        raise YouTubeFunnelValidationError("CTA URL must be a string")
    trimmed = raw_url.strip()
    if not trimmed or any(ch.isspace() or ord(ch) < 32 for ch in trimmed):
        raise YouTubeFunnelValidationError("CTA URL must not be empty or contain whitespace")

    parsed = urllib.parse.urlsplit(trimmed)
    if parsed.scheme.lower() != "https":
        raise YouTubeFunnelValidationError("CTA URL must use https:// scheme")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise YouTubeFunnelValidationError("CTA URL must not include userinfo credentials")

    host_raw = parsed.hostname
    if not host_raw:
        raise YouTubeFunnelValidationError("CTA URL must include a valid hostname")
    host = host_raw.rstrip(".").lower()

    try:
        _ = ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        raise YouTubeFunnelValidationError("CTA URL must use a public FQDN; raw IPv4/IPv6 literals are prohibited")

    if host in _BLOCKED_EXACT_HOSTS or any(host.endswith(suf) for suf in _RESERVED_NONPUBLIC_SUFFIXES):
        raise YouTubeFunnelValidationError(f"CTA URL hostname '{host}' is non-public or reserved")

    for shortener in _BLOCKED_SHORTENER_DOMAINS:
        if host == shortener or host.endswith(f".{shortener}"):
            raise YouTubeFunnelValidationError(
                f"URL shortener domain '{host}' is prohibited in YouTube pinned comments"
            )

    labels = host.split(".")
    if len(labels) < 2:
        raise YouTubeFunnelValidationError(f"CTA URL hostname '{host}' must be a public FQDN")
    for label in labels:
        if not _DNS_LABEL_RE.fullmatch(label):
            raise YouTubeFunnelValidationError(f"Invalid DNS label '{label}' in CTA URL")
    tld = labels[-1]
    if len(tld) < 2 or not tld.isalpha():
        raise YouTubeFunnelValidationError(f"Invalid top-level domain '.{tld}' in CTA URL")

    try:
        _ = parsed.port
    except ValueError as exc:
        raise YouTubeFunnelValidationError("CTA URL contains an invalid port") from exc

    return parsed


def inject_pinned_comment_utms(
    raw_url: str,
    *,
    campaign_slug: str,
    content_tag: str,
) -> str:
    """Validate ``raw_url`` and deterministically inject YouTube pinned-comment UTM parameters."""
    parsed = _validate_public_https_url(raw_url)
    existing_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    preserved = [(k, v) for (k, v) in existing_pairs if k.lower() not in _UTM_KEYS]
    utm_pairs = [
        ("utm_source", "youtube"),
        ("utm_medium", "pinned_comment"),
        ("utm_campaign", campaign_slug),
        ("utm_content", content_tag),
    ]
    new_query = urllib.parse.urlencode(preserved + utm_pairs, doseq=True)
    normalized_path = parsed.path or "/"
    netloc = parsed.hostname.rstrip(".").lower() if parsed.hostname else parsed.netloc.lower()
    if parsed.port and parsed.port != 443:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunsplit(("https", netloc, normalized_path, new_query, parsed.fragment))


def _find_existing_above_fold_disclosure_end(
    text: str,
    *,
    has_affiliate_link: bool,
    clean_sponsor: str | None,
) -> int | None:
    """Return end index ``<= 120`` if ``text[:120]`` already carries clear FTC disclosure."""
    window = text[:120]
    window_low = window.lower()

    if clean_sponsor is not None:
        sponsor_low = clean_sponsor.lower()
        if sponsor_low not in window_low:
            return None
        has_sponsor_signal = any(phrase in window_low for phrase in ("sponsored by", "paid partnership", "ad:", "ad /"))
        if not has_sponsor_signal:
            return None

    if has_affiliate_link:
        has_aff_word = "affiliate" in window_low or "commission" in window_low
        has_clear_notice = any(
            phrase in window_low
            for phrase in (
                "affiliate disclosure",
                "affiliate link",
                "earn a commission",
                "earn us a commission",
                "earn commission",
                "earns commission",
            )
        )
        if not (has_aff_word and has_clear_notice):
            return None

    newline_pos = window.find("\n")
    if newline_pos != -1:
        return newline_pos
    period_pos = window.find(".")
    if period_pos != -1:
        return period_pos + 1
    return len(window)


def _build_ftc_disclosure_prefix(
    *,
    has_affiliate_link: bool,
    clean_sponsor: str | None,
) -> str:
    if has_affiliate_link and clean_sponsor is not None:
        return f"Ad / Affiliate Disclosure: Sponsored by {clean_sponsor}; links earn commission.\n"
    if has_affiliate_link:
        return "Ad / Affiliate Disclosure: Qualifying links earn us a commission.\n"
    if clean_sponsor is not None:
        return f"Sponsored by {clean_sponsor}.\n"
    return ""


def build_pinned_cta_comment(
    spec: PinnedCtaSpec | None = None,
    *,
    video_id: str | None = None,
    format_kind: VideoFormatKind | None = None,
    body_text: str | None = None,
    campaign_slug: str | None = None,
    cta_links: Sequence[CtaLinkSpec] = (),
    has_affiliate_link: bool = False,
    sponsor_name: str | None = None,
    related_longform_video_id: str | None = None,
    max_links: int = 2,
) -> PinnedCtaCommentPack:
    """Build and validate an FTC-16-CFR-255 compliant, UTM-tagged YouTube pinned comment."""
    if spec is None:
        if video_id is None or format_kind is None or body_text is None or campaign_slug is None:
            raise YouTubeFunnelValidationError(
                "Provide either PinnedCtaSpec or (video_id, format_kind, body_text, campaign_slug)"
            )
        spec = PinnedCtaSpec(
            video_id=video_id,
            format_kind=format_kind,
            body_text=body_text,
            campaign_slug=campaign_slug,
            cta_links=tuple(cta_links),
            has_affiliate_link=has_affiliate_link,
            sponsor_name=sponsor_name,
            related_longform_video_id=related_longform_video_id,
            max_links=max_links,
        )

    trimmed_body = spec.body_text.strip()
    inline_urls = _INLINE_SCHEME_URL_RE.findall(trimmed_body)
    bare_shorteners = _BARE_SHORTENER_RE.findall(trimmed_body)

    if bare_shorteners:
        raise YouTubeFunnelValidationError("URL shorteners are prohibited in YouTube pinned comments")

    if spec.format_kind == "short":
        if spec.cta_links or inline_urls:
            raise YouTubeFunnelValidationError(
                "Clickable URLs are prohibited in YouTube Shorts pinned comments; "
                "route Shorts viewers via relatedVideo instead"
            )

    validated_inline_count = 0
    for inline_u in inline_urls:
        cleaned_inline = inline_u.rstrip(".,;:!?")
        _validate_public_https_url(cleaned_inline)
        validated_inline_count += 1

    total_links = validated_inline_count + len(spec.cta_links)
    if total_links > spec.max_links:
        raise YouTubeFunnelValidationError(
            f"Pinned comment link count {total_links} exceeds max_links={spec.max_links}"
        )

    tagged_urls: list[str] = []
    cta_lines: list[str] = []
    for idx, link_spec in enumerate(spec.cta_links, start=1):
        tag = link_spec.content_tag or f"cta_{idx}"
        tagged = inject_pinned_comment_utms(
            link_spec.url,
            campaign_slug=spec.campaign_slug,
            content_tag=tag,
        )
        tagged_urls.append(tagged)
        cta_lines.append(f"{link_spec.label.strip()}: {tagged}")

    clean_sponsor = spec.sponsor_name.strip() if spec.sponsor_name is not None else None
    disclosure_required = bool(spec.has_affiliate_link or clean_sponsor is not None)
    disclosure_prepended = False
    disclosure_end_char: int | None = None

    assembled_body = trimmed_body
    if disclosure_required:
        existing_end = _find_existing_above_fold_disclosure_end(
            assembled_body,
            has_affiliate_link=spec.has_affiliate_link,
            clean_sponsor=clean_sponsor,
        )
        if existing_end is not None and existing_end <= 120:
            disclosure_prepended = False
            disclosure_end_char = existing_end
        else:
            prefix = _build_ftc_disclosure_prefix(
                has_affiliate_link=spec.has_affiliate_link,
                clean_sponsor=clean_sponsor,
            )
            disclosure_end_char = len(prefix.rstrip("\n"))
            if disclosure_end_char > 120:
                raise YouTubeFunnelValidationError("FTC disclosure exceeds 120-character above-the-fold limit")
            assembled_body = f"{prefix}{assembled_body}"
            disclosure_prepended = True

    if cta_lines:
        rendered = f"{assembled_body}\n\n" + "\n".join(cta_lines)
    else:
        rendered = assembled_body

    char_count = len(rendered)
    utf8_bytes = len(rendered.encode("utf-8"))
    if char_count > 10_000:
        raise YouTubeFunnelValidationError(f"Pinned comment length {char_count} exceeds YouTube 10,000-character limit")

    return PinnedCtaCommentPack(
        video_id=spec.video_id,
        format_kind=spec.format_kind,
        rendered_comment=rendered,
        char_count=char_count,
        utf8_byte_length=utf8_bytes,
        tagged_urls=tuple(tagged_urls),
        link_count=total_links,
        ftc_disclosure_required=disclosure_required,
        ftc_disclosure_prepended=disclosure_prepended,
        ftc_disclosure_end_char=disclosure_end_char,
        related_longform_video_id=spec.related_longform_video_id,
    )


def _canonical_json_sha256(obj: object) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_signing_bytes(
    signing_material: bytes | str | None,
    signing_secret: bytes | str | None,
) -> bytes:
    chosen = signing_material if signing_material is not None else signing_secret
    if chosen is None:
        raise YouTubeFunnelValidationError("HMAC signing material is required")
    raw = chosen.encode("utf-8") if isinstance(chosen, str) else bytes(chosen)
    if len(raw) < 16:
        raise YouTubeFunnelValidationError("HMAC signing material must be at least 16 bytes")
    return raw


class FunnelPackReceipt(BaseModel):
    """HMAC-SHA256 tamper-evident receipt covering a YouTube funnel configuration pack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: str
    pack_id: str
    tenant_id: str
    channel_id: str
    primary_video_id: str
    format_kind: VideoFormatKind
    related_selection_digest: str
    endscreen_digest: str
    pinned_comment_digest: str
    created_at_utc: str
    algorithm: Literal["hmac-sha256"] = "hmac-sha256"
    signature_hex: str

    def canonical_signing_bytes(self) -> bytes:
        payload = {
            "algorithm": self.algorithm,
            "channel_id": self.channel_id,
            "created_at_utc": self.created_at_utc,
            "endscreen_digest": self.endscreen_digest,
            "format_kind": self.format_kind,
            "pack_id": self.pack_id,
            "pinned_comment_digest": self.pinned_comment_digest,
            "primary_video_id": self.primary_video_id,
            "receipt_id": self.receipt_id,
            "related_selection_digest": self.related_selection_digest,
            "tenant_id": self.tenant_id,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def build_funnel_pack_receipt(
    *,
    pack_id: str,
    tenant_id: str,
    channel_id: str,
    primary_video_id: str,
    format_kind: VideoFormatKind,
    related_selection: RelatedVideoSelectionResult | None = None,
    endscreen_result: EndscreenValidationResult | None = None,
    pinned_comment: PinnedCtaCommentPack | None = None,
    signing_material: bytes | str | None = None,
    signing_secret: bytes | str | None = None,
    receipt_id: str | None = None,
    created_at_utc: str | None = None,
) -> FunnelPackReceipt:
    """Create an HMAC-SHA256 signed ``FunnelPackReceipt``."""
    key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
    _validate_nonempty_identifier(pack_id, field_name="pack_id")
    _validate_nonempty_identifier(tenant_id, field_name="tenant_id")
    _validate_nonempty_identifier(channel_id, field_name="channel_id")
    validate_youtube_video_id(primary_video_id, field_name="primary_video_id")

    rel_digest = (
        _canonical_json_sha256(related_selection.model_dump(mode="json"))
        if related_selection is not None
        else _canonical_json_sha256(None)
    )
    end_digest = (
        _canonical_json_sha256(endscreen_result.model_dump(mode="json"))
        if endscreen_result is not None
        else _canonical_json_sha256(None)
    )
    pin_digest = (
        _canonical_json_sha256(pinned_comment.model_dump(mode="json"))
        if pinned_comment is not None
        else _canonical_json_sha256(None)
    )
    ts = created_at_utc or datetime.now(UTC).isoformat()
    rid = receipt_id or f"rcpt_{uuid.uuid4().hex}"

    unsigned = FunnelPackReceipt(
        receipt_id=rid,
        pack_id=pack_id,
        tenant_id=tenant_id,
        channel_id=channel_id,
        primary_video_id=primary_video_id,
        format_kind=format_kind,
        related_selection_digest=rel_digest,
        endscreen_digest=end_digest,
        pinned_comment_digest=pin_digest,
        created_at_utc=ts,
        signature_hex="0" * 64,
    )
    sig = hmac.new(key_bytes, unsigned.canonical_signing_bytes(), hashlib.sha256).hexdigest()
    return unsigned.model_copy(update={"signature_hex": sig})


def verify_funnel_receipt(
    receipt: FunnelPackReceipt,
    signing_material: bytes | str | None = None,
    *,
    signing_secret: bytes | str | None = None,
) -> bool:
    """Verify ``FunnelPackReceipt`` HMAC-SHA256 signature in constant time (``422`` on tamper)."""
    key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
    expected = hmac.new(key_bytes, receipt.canonical_signing_bytes(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, receipt.signature_hex):
        raise YouTubeFunnelValidationError("FunnelPackReceipt HMAC signature verification failed")
    return True


class StoredFunnelPack(BaseModel):
    """Persisted tenant-scoped YouTube funnel pack with verified ``FunnelPackReceipt``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pack_id: str
    tenant_id: str
    channel_id: str
    primary_video_id: str
    format_kind: VideoFormatKind
    related_selection: RelatedVideoSelectionResult | None = None
    endscreen_result: EndscreenValidationResult | None = None
    pinned_comment: PinnedCtaCommentPack | None = None
    receipt: FunnelPackReceipt


def _is_allowed_platform_root_symlink(candidate: Path) -> bool:
    if sys.platform != "darwin":
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _validate_safe_sqlite_path(db_path: Path | str) -> Path:
    raw = Path(db_path)
    expanded = raw.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded

    current = Path(expanded.anchor)
    for part in expanded.parts[1:]:
        current = current / part
        if current.is_symlink() and not _is_allowed_platform_root_symlink(current):
            raise YouTubeFunnelValidationError(f"Symlink component prohibited for SQLite path: {current}")

    parent = expanded.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink() and not _is_allowed_platform_root_symlink(parent):
        raise YouTubeFunnelValidationError(f"Symlink parent directory prohibited: {parent}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(expanded), flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EPERM, errno.EACCES}:
            raise YouTubeFunnelValidationError(f"Refusing unsafe or symlinked SQLite file path: {expanded}") from exc
        raise
    else:
        os.close(fd)

    return expanded


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS youtube_funnel_packs (
    pack_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    primary_video_id TEXT NOT NULL,
    format_kind TEXT NOT NULL,
    idempotency_tag TEXT,
    payload_fingerprint TEXT NOT NULL,
    related_json TEXT,
    endscreen_json TEXT,
    pinned_json TEXT,
    receipt_id TEXT NOT NULL,
    related_digest TEXT NOT NULL,
    endscreen_digest TEXT NOT NULL,
    pinned_digest TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    receipt_signature_hex TEXT NOT NULL,
    UNIQUE (tenant_id, idempotency_tag)
);

CREATE INDEX IF NOT EXISTS idx_youtube_funnel_tenant_channel
    ON youtube_funnel_packs (tenant_id, channel_id, created_at_utc DESC);
"""


class YouTubeFunnelStore:
    """Tenant-isolated SQLite WAL store for YouTube funnel packs and HMAC receipts."""

    def __init__(
        self,
        db_path: Path | str,
        signing_material: bytes | str | None = None,
        *,
        signing_secret: bytes | str | None = None,
    ) -> None:
        self._db_path = _validate_safe_sqlite_path(db_path)
        self._key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.commit()

    def __repr__(self) -> str:
        return f"YouTubeFunnelStore(db_path={str(self._db_path)!r}, signing_key={_REDACTED_REPR})"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.is_symlink():
            raise YouTubeFunnelValidationError(f"Refusing symlinked SQLite file path: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def inspect_pragmas(self) -> dict[str, int | str]:
        """Inspect live per-connection SQLite WAL, busy_timeout, and foreign_keys pragmas."""
        with self._connect() as conn:
            jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        return {
            "journal_mode": jm,
            "busy_timeout": bt,
            "foreign_keys": fk,
        }

    def save_funnel_pack(
        self,
        *,
        tenant_id: str,
        channel_id: str,
        primary_video_id: str,
        format_kind: VideoFormatKind,
        related_selection: RelatedVideoSelectionResult | None = None,
        endscreen_result: EndscreenValidationResult | None = None,
        pinned_comment: PinnedCtaCommentPack | None = None,
        idempotency_tag: str | None = None,
    ) -> StoredFunnelPack:
        """Persist a signed YouTube funnel pack with idempotent replay and 409 conflict detection."""
        clean_tenant = _validate_nonempty_identifier(tenant_id, field_name="tenant_id")
        clean_channel = _validate_nonempty_identifier(channel_id, field_name="channel_id")
        validate_youtube_video_id(primary_video_id, field_name="primary_video_id")
        if format_kind not in ("longform", "short"):
            raise YouTubeFunnelValidationError("format_kind must be 'longform' or 'short'")
        if endscreen_result is not None and not endscreen_result.passed:
            raise YouTubeFunnelValidationError("Cannot persist a failing EndscreenValidationResult")

        clean_idem = (
            _validate_nonempty_identifier(idempotency_tag, field_name="idempotency_tag")
            if idempotency_tag is not None
            else None
        )

        rel_json = (
            json.dumps(related_selection.model_dump(mode="json"), sort_keys=True)
            if related_selection is not None
            else None
        )
        end_json = (
            json.dumps(endscreen_result.model_dump(mode="json"), sort_keys=True)
            if endscreen_result is not None
            else None
        )
        pin_json = (
            json.dumps(pinned_comment.model_dump(mode="json"), sort_keys=True) if pinned_comment is not None else None
        )

        fingerprint = _canonical_json_sha256(
            {
                "channel_id": clean_channel,
                "endscreen": end_json,
                "format_kind": format_kind,
                "pinned": pin_json,
                "primary_video_id": primary_video_id,
                "related": rel_json,
                "tenant_id": clean_tenant,
            }
        )

        with self._connect() as conn:
            if clean_idem is not None:
                existing = conn.execute(
                    "SELECT * FROM youtube_funnel_packs WHERE tenant_id = ? AND idempotency_tag = ?",
                    (clean_tenant, clean_idem),
                ).fetchone()
                if existing is not None:
                    if str(existing["payload_fingerprint"]) != fingerprint:
                        raise YouTubeFunnelConflictError(
                            f"idempotency_tag '{clean_idem}' already committed with different payload"
                        )
                    return self._row_to_stored_pack(existing)

            pack_id = f"ytfp_{uuid.uuid4().hex}"
            receipt = build_funnel_pack_receipt(
                pack_id=pack_id,
                tenant_id=clean_tenant,
                channel_id=clean_channel,
                primary_video_id=primary_video_id,
                format_kind=format_kind,
                related_selection=related_selection,
                endscreen_result=endscreen_result,
                pinned_comment=pinned_comment,
                signing_material=self._key_bytes,
            )

            conn.execute(
                """
                INSERT INTO youtube_funnel_packs (
                    pack_id, tenant_id, channel_id, primary_video_id, format_kind,
                    idempotency_tag, payload_fingerprint, related_json, endscreen_json,
                    pinned_json, receipt_id, related_digest, endscreen_digest,
                    pinned_digest, created_at_utc, receipt_signature_hex
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pack_id,
                    clean_tenant,
                    clean_channel,
                    primary_video_id,
                    format_kind,
                    clean_idem,
                    fingerprint,
                    rel_json,
                    end_json,
                    pin_json,
                    receipt.receipt_id,
                    receipt.related_selection_digest,
                    receipt.endscreen_digest,
                    receipt.pinned_comment_digest,
                    receipt.created_at_utc,
                    receipt.signature_hex,
                ),
            )
            conn.commit()

        return StoredFunnelPack(
            pack_id=pack_id,
            tenant_id=clean_tenant,
            channel_id=clean_channel,
            primary_video_id=primary_video_id,
            format_kind=format_kind,
            related_selection=related_selection,
            endscreen_result=endscreen_result,
            pinned_comment=pinned_comment,
            receipt=receipt,
        )

    def get_funnel_pack(self, *, tenant_id: str, pack_id: str) -> StoredFunnelPack:
        """Fetch a tenant-scoped funnel pack (`404` on missing/cross-tenant, `422` on tamper)."""
        clean_tenant = _validate_nonempty_identifier(tenant_id, field_name="tenant_id")
        clean_pack = _validate_nonempty_identifier(pack_id, field_name="pack_id")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM youtube_funnel_packs WHERE pack_id = ? AND tenant_id = ?",
                (clean_pack, clean_tenant),
            ).fetchone()
        if row is None:
            raise YouTubeFunnelNotFoundError(f"Funnel pack '{clean_pack}' not found")
        return self._row_to_stored_pack(row)

    def list_channel_funnel_packs(
        self,
        *,
        tenant_id: str,
        channel_id: str,
    ) -> tuple[StoredFunnelPack, ...]:
        """List all verified funnel packs for ``(tenant_id, channel_id)`` newest-first."""
        clean_tenant = _validate_nonempty_identifier(tenant_id, field_name="tenant_id")
        clean_channel = _validate_nonempty_identifier(channel_id, field_name="channel_id")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM youtube_funnel_packs
                WHERE tenant_id = ? AND channel_id = ?
                ORDER BY created_at_utc DESC, pack_id ASC
                """,
                (clean_tenant, clean_channel),
            ).fetchall()
        return tuple(self._row_to_stored_pack(r) for r in rows)

    def _row_to_stored_pack(self, row: sqlite3.Row) -> StoredFunnelPack:
        rel_obj = (
            RelatedVideoSelectionResult.model_validate(json.loads(str(row["related_json"])))
            if row["related_json"] is not None
            else None
        )
        end_obj = (
            EndscreenValidationResult.model_validate(json.loads(str(row["endscreen_json"])))
            if row["endscreen_json"] is not None
            else None
        )
        pin_obj = (
            PinnedCtaCommentPack.model_validate(json.loads(str(row["pinned_json"])))
            if row["pinned_json"] is not None
            else None
        )

        computed_rel = (
            _canonical_json_sha256(rel_obj.model_dump(mode="json"))
            if rel_obj is not None
            else _canonical_json_sha256(None)
        )
        computed_end = (
            _canonical_json_sha256(end_obj.model_dump(mode="json"))
            if end_obj is not None
            else _canonical_json_sha256(None)
        )
        computed_pin = (
            _canonical_json_sha256(pin_obj.model_dump(mode="json"))
            if pin_obj is not None
            else _canonical_json_sha256(None)
        )

        if (
            computed_rel != str(row["related_digest"])
            or computed_end != str(row["endscreen_digest"])
            or computed_pin != str(row["pinned_digest"])
        ):
            raise YouTubeFunnelValidationError("Stored funnel payload digest mismatch")

        receipt = FunnelPackReceipt(
            receipt_id=str(row["receipt_id"]),
            pack_id=str(row["pack_id"]),
            tenant_id=str(row["tenant_id"]),
            channel_id=str(row["channel_id"]),
            primary_video_id=str(row["primary_video_id"]),
            format_kind=row["format_kind"],
            related_selection_digest=str(row["related_digest"]),
            endscreen_digest=str(row["endscreen_digest"]),
            pinned_comment_digest=str(row["pinned_digest"]),
            created_at_utc=str(row["created_at_utc"]),
            signature_hex=str(row["receipt_signature_hex"]),
        )
        verify_funnel_receipt(receipt, signing_material=self._key_bytes)

        return StoredFunnelPack(
            pack_id=receipt.pack_id,
            tenant_id=receipt.tenant_id,
            channel_id=receipt.channel_id,
            primary_video_id=receipt.primary_video_id,
            format_kind=receipt.format_kind,
            related_selection=rel_obj,
            endscreen_result=end_obj,
            pinned_comment=pin_obj,
            receipt=receipt,
        )


__all__ = [
    "BridgeScoringPolicy",
    "CtaLinkSpec",
    "EndscreenElementKind",
    "EndscreenElementSpec",
    "EndscreenLayoutSpec",
    "EndscreenValidationResult",
    "EndscreenViolation",
    "FunnelPackReceipt",
    "LongformBridgeCandidate",
    "PinnedCtaCommentPack",
    "PinnedCtaSpec",
    "RankedLongformCandidate",
    "RelatedVideoSelectionResult",
    "ResolvedEndscreenBox",
    "ShortBridgeSource",
    "StoredFunnelPack",
    "VideoFormatKind",
    "YouTubeFunnelConflictError",
    "YouTubeFunnelError",
    "YouTubeFunnelNotFoundError",
    "YouTubeFunnelStore",
    "YouTubeFunnelValidationError",
    "build_funnel_pack_receipt",
    "build_pinned_cta_comment",
    "inject_pinned_comment_utms",
    "select_best_related_longform",
    "validate_endscreen_layout",
    "validate_youtube_video_id",
    "verify_funnel_receipt",
]
