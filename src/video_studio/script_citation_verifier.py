"""Script claim-to-source grounding verifier and citation appendix builder.

Extracts verifiable quantitative, temporal, direct-quote, and superlative claims
from documentary narration segments, checks magnitude/unit/polarity entailment
against a tenant-scoped source corpus before paid TTS/render execution, formats
YouTube citation footnotes and lower-third badges, and persists signed clearance
receipts in SQLite WAL storage.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ClaimClass = Literal[
    "quantitative_statistic",
    "temporal_date_event",
    "direct_attribution_quote",
    "superlative_first_record",
]

NumericUnitKind = Literal[
    "currency_usd",
    "currency_eur",
    "currency_gbp",
    "percent_ratio",
    "multiplier",
    "scalar_magnitude",
]

ClaimPolarity = Literal["increase", "decrease", "neutral"]

SourceTrustTier = Literal[
    "peer_reviewed_or_primary",
    "established_editorial",
    "industry_secondary",
    "untrusted_blog_rumor",
]

ClaimGroundingVerdict = Literal[
    "GROUNDED",
    "CONTRADICTED_BY_SOURCE",
    "UNVERIFIED_QUOTE",
    "UNSUPPORTED_HALLUCINATION",
]

GroundingGateAction = Literal["ALLOW", "BLOCK"]

TRUST_TIER_RANK: dict[SourceTrustTier, int] = {
    "peer_reviewed_or_primary": 4,
    "established_editorial": 3,
    "industry_secondary": 2,
    "untrusted_blog_rumor": 1,
}

HEDGED_REL_TOL: float = 0.02
EXACT_REL_TOL: float = 0.005
MAX_LOWER_THIRD_BADGE_CHARS: int = 45

_ABBREV_WORDS: frozenset[str] = frozenset(
    {
        "dr",
        "mr",
        "mrs",
        "ms",
        "prof",
        "sr",
        "jr",
        "st",
        "mt",
        "vs",
        "etc",
        "inc",
        "corp",
        "co",
        "ltd",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
        "fig",
        "no",
    }
)

_MONTH_TO_NUM: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_SCALE_FACTORS: dict[str, float] = {
    "trillion": 1_000_000_000_000.0,
    "tn": 1_000_000_000_000.0,
    "t": 1_000_000_000_000.0,
    "billion": 1_000_000_000.0,
    "bn": 1_000_000_000.0,
    "b": 1_000_000_000.0,
    "million": 1_000_000.0,
    "mn": 1_000_000.0,
    "m": 1_000_000.0,
    "thousand": 1_000.0,
    "k": 1_000.0,
}

_CURRENCY_SYMBOL_KIND: dict[str, NumericUnitKind] = {
    "$": "currency_usd",
    "€": "currency_eur",
    "£": "currency_gbp",
}

_CURRENCY_WORD_KIND: dict[str, NumericUnitKind] = {
    "usd": "currency_usd",
    "dollars": "currency_usd",
    "dollar": "currency_usd",
    "eur": "currency_eur",
    "euros": "currency_eur",
    "gbp": "currency_gbp",
    "pounds": "currency_gbp",
}

_HEDGE_WORDS_RE = re.compile(
    r"\b(?:nearly|about|approximately|roughly|around|almost|circa)\b|(?<!\w)~(?=\$|\d)",
    re.IGNORECASE,
)

_INCREASE_WORDS_RE = re.compile(
    r"\b(?:increased|increasing|increase|grew|grown|rose|risen|surged|jumped|climbed|expanded|doubled|tripled)\b",
    re.IGNORECASE,
)

_DECREASE_WORDS_RE = re.compile(
    r"\b(?:decreased|decreasing|decrease|fell|fallen|dropped|declined|shrank|shrunk|plunged|contracted|halved)\b",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(
    r"(?:,\s+(?:while|whereas|and|but|yet|although|though)\b|;\s*|\s+--\s+)",
    re.IGNORECASE,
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
        "into",
        "over",
        "under",
        "while",
        "across",
        "during",
        "after",
        "before",
        "between",
        "was",
        "were",
        "been",
        "being",
        "have",
        "has",
        "had",
        "its",
        "their",
        "there",
        "than",
        "then",
        "ever",
        "also",
        "more",
        "most",
        "nearly",
        "about",
        "approximately",
        "roughly",
        "around",
        "reached",
        "confirmed",
        "stated",
        "said",
        "reported",
        "compared",
        "earlier",
        "total",
        "million",
        "billion",
        "trillion",
        "thousand",
        "percent",
        "times",
    }
)

_SYNONYM_CANONICAL: dict[str, str] = {
    "investment": "cost",
    "budget": "cost",
    "spending": "cost",
    "expenditure": "cost",
    "arrays": "array",
    "maneuver": "maneuvers",
    "launched": "launch",
    "launches": "launch",
    "spacecraft": "mission",
    "probe": "mission",
}

_SENT_BOUNDARY_RE = re.compile(r'([.!?]+["”\']?)(\s+|$)')

_QUOTE_RE = re.compile(r'["“]([^"“”]{12,})["”]')

_ATTRIBUTION_CUE_RE = re.compile(
    r"\b(?:stated|said|according\s+to|wrote|reported|announced|explained|noted|confirmed|declared|testified)\b",
    re.IGNORECASE,
)

_NAMED_SPEAKER_RE = re.compile(
    r"\b(?:Dr\.|Prof\.|Mr\.|Ms\.|Mrs\.|Director|Administrator|Engineer|Senator)?\s*"
    r"([A-Z][A-Za-z0-9.\-]+(?:\s+[A-Z][A-Za-z0-9.\-]+){0,3})"
)

_MONTH_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+"
    r"(?:(\d{1,2}),?\s+)?(1[7-9]\d{2}|20\d{2}|2100)\b",
    re.IGNORECASE,
)

_ISO_DATE_RE = re.compile(r"\b(1[7-9]\d{2}|20\d{2}|2100)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")

_STANDALONE_YEAR_RE = re.compile(r"(?<![\d$€£.,-])\b(1[7-9]\d{2}|20\d{2}|2100)\b(?![\d.,-])")

_DURATION_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s+(decades?|centuries|century|years?|months?)\b",
    re.IGNORECASE,
)

_CURRENCY_PREFIX_RE = re.compile(
    r"([$€£])\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(?:\s*(trillion|billion|million|thousand|tn|bn|mn|t|b|m|k)\b)?",
    re.IGNORECASE,
)

_CURRENCY_SUFFIX_RE = re.compile(
    r"\b(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(?:\s*(trillion|billion|million|thousand|tn|bn|mn|t|b|m|k))?\s+"
    r"(usd|dollars?|eur|euros|gbp|pounds)\b",
    re.IGNORECASE,
)

_PERCENT_RE = re.compile(
    r"(?<![\w$€£])(\d+(?:\.\d+)?)\s*(%|percent\b|percentage\s+points?\b)",
    re.IGNORECASE,
)

_RATIO_CONTEXT_RE = re.compile(
    r"\b(0\.\d+)\s+(?:of\b|ratio\b|share\b|fraction\b|proportion\b)",
    re.IGNORECASE,
)

_MULTIPLIER_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:x\b|times\b|-fold\b)",
    re.IGNORECASE,
)

_SCALAR_MAGNITUDE_RE = re.compile(
    r"(?<![$€£\w])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s+"
    r"(trillion|billion|million|thousand)\b",
    re.IGNORECASE,
)

_SUPERLATIVE_RE = re.compile(
    r"\b(?:the\s+)?(first|largest|fastest|biggest|oldest|highest|deepest|longest)\b|\bthe\s+(only)\b",
    re.IGNORECASE,
)

_SUPERLATIVE_NEGATION_RE = re.compile(
    r"\b(?:not\s+the\s+|never\s+the\s+|second\s+|third\s+)(first|largest|fastest|biggest|oldest|highest|only)\b",
    re.IGNORECASE,
)


class ScriptCitationError(Exception):
    """Base typed error for script citation grounding operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ScriptCitationValidationError(ScriptCitationError):
    """Raised when citation inputs, URLs, or file paths violate validation invariants (HTTP 422)."""

    status_code: int = 422


class ScriptCitationTamperError(ScriptCitationError):
    """Raised when a GroundingClearanceReceipt fails HMAC-SHA256 verification (HTTP 422)."""

    status_code: int = 422


class CitationIdempotencyConflictError(ScriptCitationError):
    """Raised when an idempotency key is reused with a different grounding payload (HTTP 409)."""

    status_code: int = 409


class CitationRecordNotFoundError(ScriptCitationError):
    """Raised when a grounding record does not exist for the requesting tenant (HTTP 404)."""

    status_code: int = 404


def normalize_public_https_url(raw_url: str) -> str:
    """Validate and canonicalize a public HTTPS source URL, stripping fragments."""
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        raise ScriptCitationValidationError("Source URL must be a non-empty URL without whitespace.")

    parsed = urlsplit(candidate)
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise ScriptCitationValidationError(
            f"Source URL must use https:// scheme; rejected scheme '{parsed.scheme or 'empty'}'."
        )
    if parsed.username or parsed.password:
        raise ScriptCitationValidationError("Source URL must not embed userinfo credentials.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ScriptCitationValidationError(f"Source URL host '{host or 'empty'}' is not a public domain.")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None and (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        raise ScriptCitationValidationError(
            f"Source URL IP literal '{host}' must not target loopback, private, or reserved networks."
        )

    if "." not in host and ip_obj is None:
        raise ScriptCitationValidationError(f"Source URL host '{host}' must be a fully qualified public host.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ScriptCitationValidationError("Source URL contains an invalid port.") from exc

    netloc = host if port in (None, 443) else f"{host}:{port}"
    clean_path = parsed.path or "/"
    return urlunsplit(("https", netloc, clean_path, parsed.query, ""))


class SigningKeyMaterial:
    """HMAC-SHA256 signing key holder with redacted string representations."""

    __slots__ = ("_key_id", "_raw_bytes")

    def __init__(self, *, key_id: str, raw_bytes: bytes) -> None:
        clean_id = key_id.strip()
        if not clean_id:
            raise ScriptCitationValidationError("Signing key_id must be non-empty.")
        if len(raw_bytes) < 16:
            raise ScriptCitationValidationError("Signing key material must be at least 16 bytes.")
        self._key_id = clean_id
        self._raw_bytes = bytes(raw_bytes)

    @classmethod
    def from_raw_bytes(cls, *, key_id: str, raw_key: bytes) -> SigningKeyMaterial:
        return cls(key_id=key_id, raw_bytes=raw_key)

    @property
    def key_id(self) -> str:
        return self._key_id

    def compute_hex_digest(self, canonical_payload: bytes) -> str:
        return hmac.new(self._raw_bytes, canonical_payload, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return f"SigningKeyMaterial(key_id={self._key_id!r}, material='***REDACTED***')"

    def __str__(self) -> str:
        return f"SigningKeyMaterial(key_id={self._key_id}, material=***REDACTED***)"


class ScriptNarrationSegment(BaseModel):
    """Single timed narration script segment in a documentary storyboard."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: str = Field(min_length=1, max_length=128)
    start_sec: float = Field(ge=0.0)
    duration_sec: float = Field(gt=0.0)
    narration_text: str = Field(min_length=1, max_length=20_000)


class SourcePassage(BaseModel):
    """Atomic text passage within a grounded source document."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passage_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=20_000)
    section_heading: str | None = Field(default=None, max_length=256)


class GroundedSourceDocument(BaseModel):
    """Verified reference document within a tenant's research corpus."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=300)
    short_publisher: str | None = Field(default=None, max_length=80)
    url: str = Field(min_length=8, max_length=2048)
    published_year: int = Field(ge=1700, le=2100)
    trust_tier: SourceTrustTier
    authors_or_entities: tuple[str, ...] = ()
    passages: tuple[SourcePassage, ...] = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def _validate_https_url(cls, v: str) -> str:
        normalize_public_https_url(v)
        return v.strip()

    @property
    def canonical_https_url(self) -> str:
        return normalize_public_https_url(self.url)


class GroundedSourceCorpus(BaseModel):
    """Tenant-scoped collection of source documents used for script verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    corpus_id: str = Field(min_length=1, max_length=128)
    sources: tuple[GroundedSourceDocument, ...] = ()

    @model_validator(mode="after")
    def _ensure_unique_source_ids(self) -> GroundedSourceCorpus:
        seen: set[str] = set()
        for src in self.sources:
            if src.source_id in seen:
                raise ScriptCitationValidationError(f"Duplicate source_id '{src.source_id}' in corpus.")
            seen.add(src.source_id)
        return self


class ExtractedScriptClaim(BaseModel):
    """Atomic verifiable factual claim extracted from a narration script segment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str = Field(min_length=1, max_length=128)
    scene_id: str = Field(min_length=1, max_length=128)
    claim_class: ClaimClass
    char_start: int = Field(ge=0)
    char_end: int = Field(gt=0)
    sentence_text: str = Field(min_length=1)
    matched_surface_text: str = Field(min_length=1)
    canonical_numeric_value: float | None = None
    numeric_unit_kind: NumericUnitKind | None = None
    is_hedged: bool = False
    polarity: ClaimPolarity = "neutral"
    extracted_year: int | None = None
    extracted_iso_date: str | None = None
    duration_years_equiv: float | None = None
    quoted_text: str | None = None
    attributed_entity: str | None = None
    superlative_keyword: str | None = None


class ClaimVerificationItem(BaseModel):
    """Verification outcome for a single extracted factual claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim: ExtractedScriptClaim
    verdict: ClaimGroundingVerdict
    supporting_source_id: str | None = None
    supporting_passage_id: str | None = None
    observed_relative_error: float | None = None
    applied_relative_tolerance: float | None = None
    failure_reason: str | None = None


class ScriptGroundingReport(BaseModel):
    """Aggregate pre-render grounding gate report across all extracted claims."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    script_id: str = Field(min_length=1, max_length=128)
    corpus_id: str = Field(min_length=1, max_length=128)
    min_trust_tier: SourceTrustTier
    total_claims: int = Field(ge=0)
    grounded_claim_count: int = Field(ge=0)
    blocked_claim_count: int = Field(ge=0)
    gate_action: GroundingGateAction
    results: tuple[ClaimVerificationItem, ...] = ()


class SourceCitationFootnote(BaseModel):
    """Deduplicated `[1]..[K]` numbered citation entry for YouTube and on-screen overlays."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    footnote_number: int = Field(ge=1)
    first_timestamp_mm_ss: str = Field(min_length=5, max_length=12)
    first_scene_id: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=128)
    source_title: str = Field(min_length=1, max_length=300)
    published_year: int = Field(ge=1700, le=2100)
    canonical_https_url: str = Field(min_length=8, max_length=2048)
    lower_third_badge: str = Field(min_length=1, max_length=MAX_LOWER_THIRD_BADGE_CHARS)
    cited_claim_ids: tuple[str, ...] = Field(min_length=1)


class SourceCitationAppendix(BaseModel):
    """Packaged citation footnotes, lower-third badges, and YouTube description text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    script_id: str = Field(min_length=1, max_length=128)
    footnotes: tuple[SourceCitationFootnote, ...] = ()
    youtube_description_block: str


class GroundingClearanceReceipt(BaseModel):
    """HMAC-SHA256 signed provenance clearance receipt authorizing paid TTS/video render."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    script_id: str = Field(min_length=1, max_length=128)
    corpus_id: str = Field(min_length=1, max_length=128)
    gate_action: Literal["ALLOW"] = "ALLOW"
    grounded_claim_count: int = Field(ge=0)
    report_sha256: str = Field(min_length=64, max_length=64)
    appendix_sha256: str = Field(min_length=64, max_length=64)
    issued_at_epoch_s: int = Field(ge=0)
    key_id: str = Field(min_length=1, max_length=128)
    signature_hex: str = Field(min_length=64, max_length=64)


class StoredGroundingEvaluation(BaseModel):
    """Persisted tenant-scoped grounding evaluation row returned by ScriptCitationStore."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluation_id: str
    tenant_id: str
    project_id: str
    script_id: str
    idempotency_key: str
    payload_sha256: str
    report: ScriptGroundingReport
    appendix: SourceCitationAppendix
    receipt: GroundingClearanceReceipt | None = None


def _split_sentence_spans(text: str) -> list[tuple[int, int, str]]:
    """Split narration text into exact `(char_start, char_end, sentence_text)` spans."""
    spans: list[tuple[int, int, str]] = []
    cur_start = 0
    length = len(text)

    for match in _SENT_BOUNDARY_RE.finditer(text):
        punct_start = match.start(1)
        punct_end = match.end(1)
        next_pos = match.end(2)

        # Check preceding token to avoid splitting after honorifics/initials like "Dr." or "U.S."
        prefix = text[cur_start:punct_start]
        last_word_match = re.search(r"([A-Za-z]+)$", prefix)
        if last_word_match is not None and text[punct_start] == ".":
            word_low = last_word_match.group(1).lower()
            if word_low in _ABBREV_WORDS or len(word_low) == 1:
                continue

        # Only split if end-of-text or next char starts a new sentence
        if next_pos < length and text[next_pos] not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ"“0123456789':
            continue

        s_idx = cur_start
        e_idx = punct_end
        while s_idx < e_idx and text[s_idx].isspace():
            s_idx += 1
        while e_idx > s_idx and text[e_idx - 1].isspace():
            e_idx -= 1
        if s_idx < e_idx:
            spans.append((s_idx, e_idx, text[s_idx:e_idx]))
        cur_start = next_pos

    if cur_start < length:
        s_idx = cur_start
        e_idx = length
        while s_idx < e_idx and text[s_idx].isspace():
            s_idx += 1
        while e_idx > s_idx and text[e_idx - 1].isspace():
            e_idx -= 1
        if s_idx < e_idx:
            spans.append((s_idx, e_idx, text[s_idx:e_idx]))

    return spans


def _overlaps_any(span: tuple[int, int], occupied: list[tuple[int, int]]) -> bool:
    s_a, e_a = span
    return any(s_a < e_b and s_b < e_a for s_b, e_b in occupied)


def _clause_slice_for_offset(sentence: str, start: int, end: int) -> str:
    """Return the sub-clause of `sentence` containing `[start, end]` for local hedge/polarity scoping."""
    bounds: list[int] = [0]
    for match in _CLAUSE_SPLIT_RE.finditer(sentence):
        bounds.append(match.start())
        bounds.append(match.end())
    bounds.append(len(sentence))

    # Build contiguous clause ranges around split delimiters
    idx = 0
    while idx + 1 < len(bounds):
        c_start = bounds[idx]
        c_end = bounds[idx + 1]
        if c_start <= start and end <= c_end:
            return sentence[c_start:c_end]
        idx += 2
    return sentence


def _detect_polarity(clause_text: str) -> ClaimPolarity:
    has_inc = bool(_INCREASE_WORDS_RE.search(clause_text))
    has_dec = bool(_DECREASE_WORDS_RE.search(clause_text))
    if has_inc and not has_dec:
        return "increase"
    if has_dec and not has_inc:
        return "decrease"
    return "neutral"


def _parse_number_and_scale(int_part: str, frac_part: str | None, scale_word: str | None) -> float:
    clean_digits = int_part.replace(",", "")
    raw_str = f"{clean_digits}.{frac_part}" if frac_part else clean_digits
    base = float(raw_str)
    factor = _SCALE_FACTORS.get(scale_word.lower(), 1.0) if scale_word else 1.0
    return base * factor


def _extract_quantitative_candidates(
    sentence: str,
    excluded_spans: list[tuple[int, int]],
    *,
    include_decimal_ratios: bool,
) -> list[tuple[int, int, str, float, NumericUnitKind, bool, ClaimPolarity, str]]:
    """Extract `(start, end, surface, value, unit_kind, is_hedged, polarity, clause_text)` items."""
    occupied = list(excluded_spans)
    found: list[tuple[int, int, str, float, NumericUnitKind, bool, ClaimPolarity, str]] = []

    for m in _CURRENCY_PREFIX_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        symbol = m.group(1)
        val = _parse_number_and_scale(m.group(2), m.group(3), m.group(4))
        clause = _clause_slice_for_offset(sentence, sp[0], sp[1])
        hedged = bool(_HEDGE_WORDS_RE.search(clause))
        pol = _detect_polarity(clause)
        found.append((sp[0], sp[1], m.group(0), val, _CURRENCY_SYMBOL_KIND[symbol], hedged, pol, clause))

    for m in _CURRENCY_SUFFIX_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        val = _parse_number_and_scale(m.group(1), m.group(2), m.group(3))
        unit = _CURRENCY_WORD_KIND[m.group(4).lower()]
        clause = _clause_slice_for_offset(sentence, sp[0], sp[1])
        hedged = bool(_HEDGE_WORDS_RE.search(clause))
        pol = _detect_polarity(clause)
        found.append((sp[0], sp[1], m.group(0), val, unit, hedged, pol, clause))

    for m in _PERCENT_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        val = float(m.group(1)) / 100.0
        clause = _clause_slice_for_offset(sentence, sp[0], sp[1])
        hedged = bool(_HEDGE_WORDS_RE.search(clause))
        pol = _detect_polarity(clause)
        found.append((sp[0], sp[1], m.group(0), val, "percent_ratio", hedged, pol, clause))

    if include_decimal_ratios:
        for m in _RATIO_CONTEXT_RE.finditer(sentence):
            sp = (m.start(1), m.end(1))
            if _overlaps_any(sp, occupied):
                continue
            occupied.append(sp)
            val = float(m.group(1))
            clause = _clause_slice_for_offset(sentence, sp[0], sp[1])
            hedged = bool(_HEDGE_WORDS_RE.search(clause))
            pol = _detect_polarity(clause)
            found.append((sp[0], sp[1], m.group(1), val, "percent_ratio", hedged, pol, clause))

    for m in _MULTIPLIER_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        val = float(m.group(1))
        clause = _clause_slice_for_offset(sentence, sp[0], sp[1])
        hedged = bool(_HEDGE_WORDS_RE.search(clause))
        pol = _detect_polarity(clause)
        found.append((sp[0], sp[1], m.group(0), val, "multiplier", hedged, pol, clause))

    for m in _SCALAR_MAGNITUDE_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        val = _parse_number_and_scale(m.group(1), m.group(2), m.group(3))
        clause = _clause_slice_for_offset(sentence, sp[0], sp[1])
        hedged = bool(_HEDGE_WORDS_RE.search(clause))
        pol = _detect_polarity(clause)
        found.append((sp[0], sp[1], m.group(0), val, "scalar_magnitude", hedged, pol, clause))

    found.sort(key=lambda item: item[0])
    return found


def _extract_temporal_candidates(
    sentence: str,
    excluded_spans: list[tuple[int, int]],
) -> list[tuple[int, int, str, int | None, str | None, float | None]]:
    """Extract `(start, end, surface, year, iso_date, duration_years_equiv)` temporal claims."""
    occupied = list(excluded_spans)
    found: list[tuple[int, int, str, int | None, str | None, float | None]] = []

    for m in _MONTH_DATE_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        month_num = _MONTH_TO_NUM[m.group(1).lower().rstrip(".")]
        day_str = m.group(2)
        year_num = int(m.group(3))
        iso_str = f"{year_num:04d}-{month_num:02d}-{int(day_str):02d}" if day_str else f"{year_num:04d}-{month_num:02d}"
        found.append((sp[0], sp[1], m.group(0), year_num, iso_str, None))

    for m in _ISO_DATE_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        year_num = int(m.group(1))
        found.append((sp[0], sp[1], m.group(0), year_num, m.group(0), None))

    for m in _STANDALONE_YEAR_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        year_num = int(m.group(1))
        found.append((sp[0], sp[1], m.group(0), year_num, f"{year_num:04d}", None))

    for m in _DURATION_RE.finditer(sentence):
        sp = (m.start(), m.end())
        if _overlaps_any(sp, occupied):
            continue
        occupied.append(sp)
        qty = float(m.group(1))
        unit_low = m.group(2).lower()
        if unit_low.startswith("centur"):
            years_eq = qty * 100.0
        elif unit_low.startswith("decade"):
            years_eq = qty * 10.0
        elif unit_low.startswith("month"):
            years_eq = qty / 12.0
        else:
            years_eq = qty
        found.append((sp[0], sp[1], m.group(0), None, None, years_eq))

    found.sort(key=lambda item: item[0])
    return found


def _extract_speaker_outside_quote(sentence: str, q_start: int, q_end: int) -> str | None:
    outside = (sentence[:q_start] + " " + sentence[q_end:]).strip()
    if not outside:
        return None
    candidates = [m.group(1).strip() for m in _NAMED_SPEAKER_RE.finditer(outside)]
    filtered = [
        c for c in candidates if c.lower() not in {"the", "in", "on", "at", "by", "while", "according", "insiders"}
    ]
    return filtered[0] if filtered else None


def extract_verifiable_script_claims(
    segments: list[ScriptNarrationSegment] | tuple[ScriptNarrationSegment, ...],
) -> list[ExtractedScriptClaim]:
    """Parse narration script segments into atomic verifiable claims with exact offsets."""
    claims: list[ExtractedScriptClaim] = []
    seq_counter = 0

    for seg in segments:
        for sent_start, sent_end, sent_text in _split_sentence_spans(seg.narration_text):
            quote_spans: list[tuple[int, int]] = []

            # 1. Direct attribution quotes
            for qm in _QUOTE_RE.finditer(sent_text):
                q_body = qm.group(1).strip()
                if len(q_body.split()) < 3:
                    continue
                outside = sent_text[: qm.start()] + " " + sent_text[qm.end() :]
                speaker = _extract_speaker_outside_quote(sent_text, qm.start(), qm.end())
                if speaker is not None or _ATTRIBUTION_CUE_RE.search(outside):
                    quote_spans.append((qm.start(), qm.end()))
                    seq_counter += 1
                    claims.append(
                        ExtractedScriptClaim(
                            claim_id=f"claim_{seg.scene_id}_{seq_counter:04d}",
                            scene_id=seg.scene_id,
                            claim_class="direct_attribution_quote",
                            char_start=sent_start,
                            char_end=sent_end,
                            sentence_text=sent_text,
                            matched_surface_text=qm.group(0),
                            quoted_text=q_body,
                            attributed_entity=speaker,
                        )
                    )

            # 2. Temporal date/event claims (outside direct quote spans)
            temporal_items = _extract_temporal_candidates(sent_text, quote_spans)
            temporal_spans = [(it[0], it[1]) for it in temporal_items]
            for _, _, surface, year_num, iso_str, dur_years in temporal_items:
                seq_counter += 1
                claims.append(
                    ExtractedScriptClaim(
                        claim_id=f"claim_{seg.scene_id}_{seq_counter:04d}",
                        scene_id=seg.scene_id,
                        claim_class="temporal_date_event",
                        char_start=sent_start,
                        char_end=sent_end,
                        sentence_text=sent_text,
                        matched_surface_text=surface,
                        extracted_year=year_num,
                        extracted_iso_date=iso_str,
                        duration_years_equiv=dur_years,
                    )
                )

            # 3. Quantitative statistics (outside direct quotes and temporal spans)
            quant_items = _extract_quantitative_candidates(
                sent_text,
                [*quote_spans, *temporal_spans],
                include_decimal_ratios=False,
            )
            for _, _, surface, val, unit_kind, hedged, pol, _ in quant_items:
                seq_counter += 1
                claims.append(
                    ExtractedScriptClaim(
                        claim_id=f"claim_{seg.scene_id}_{seq_counter:04d}",
                        scene_id=seg.scene_id,
                        claim_class="quantitative_statistic",
                        char_start=sent_start,
                        char_end=sent_end,
                        sentence_text=sent_text,
                        matched_surface_text=surface,
                        canonical_numeric_value=val,
                        numeric_unit_kind=unit_kind,
                        is_hedged=hedged,
                        polarity=pol,
                    )
                )

            # 4. Superlative / first-record claims (checked across full sentence including quotes)
            for sm in _SUPERLATIVE_RE.finditer(sent_text):
                kw = (sm.group(1) or sm.group(2) or "").lower()
                if not kw:
                    continue
                seq_counter += 1
                claims.append(
                    ExtractedScriptClaim(
                        claim_id=f"claim_{seg.scene_id}_{seq_counter:04d}",
                        scene_id=seg.scene_id,
                        claim_class="superlative_first_record",
                        char_start=sent_start,
                        char_end=sent_end,
                        sentence_text=sent_text,
                        matched_surface_text=sm.group(0),
                        superlative_keyword=kw,
                    )
                )

    return claims


def _content_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in re.findall(r"[A-Za-z]{3,}", text.lower()):
        if raw in _STOPWORDS:
            continue
        tokens.add(_SYNONYM_CANONICAL.get(raw, raw))
    return tokens


def _normalize_quote_for_match(text: str) -> str:
    lowered = text.lower().replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
    lowered = re.sub(r'["\']', "", lowered)
    return re.sub(r"\s+", " ", lowered).strip(" .,;:!?")


def _speaker_matches_source(speaker: str | None, doc: GroundedSourceDocument, passage_text: str) -> bool:
    if not speaker:
        return True
    speaker_tokens = [
        tok.lower()
        for tok in re.findall(r"[A-Za-z0-9]{3,}", speaker)
        if tok.lower() not in {"dr", "prof", "mr", "mrs", "ms", "director", "chief", "engineer"}
    ]
    if not speaker_tokens:
        return True
    haystack = " ".join(
        [
            passage_text,
            doc.title,
            doc.short_publisher or "",
            *doc.authors_or_entities,
        ]
    ).lower()
    return any(tok in haystack for tok in speaker_tokens)


def _verify_single_quote_claim(
    claim: ExtractedScriptClaim,
    trusted_docs: list[GroundedSourceDocument],
    untrusted_docs: list[GroundedSourceDocument],
) -> ClaimVerificationItem:
    norm_quote = _normalize_quote_for_match(claim.quoted_text or "")
    saw_misattributed = False

    for doc in trusted_docs:
        for passage in doc.passages:
            if norm_quote and norm_quote in _normalize_quote_for_match(passage.text):
                if _speaker_matches_source(claim.attributed_entity, doc, passage.text):
                    return ClaimVerificationItem(
                        claim=claim,
                        verdict="GROUNDED",
                        supporting_source_id=doc.source_id,
                        supporting_passage_id=passage.passage_id,
                    )
                saw_misattributed = True

    if saw_misattributed:
        return ClaimVerificationItem(
            claim=claim,
            verdict="UNVERIFIED_QUOTE",
            failure_reason="misattributed_quote",
        )

    for doc in untrusted_docs:
        for passage in doc.passages:
            if norm_quote and norm_quote in _normalize_quote_for_match(passage.text):
                return ClaimVerificationItem(
                    claim=claim,
                    verdict="UNSUPPORTED_HALLUCINATION",
                    failure_reason="insufficient_source_trust_tier",
                )

    return ClaimVerificationItem(
        claim=claim,
        verdict="UNVERIFIED_QUOTE",
        failure_reason="quote_not_found_in_sources",
    )


def _verify_single_quant_claim(
    claim: ExtractedScriptClaim,
    trusted_docs: list[GroundedSourceDocument],
    untrusted_docs: list[GroundedSourceDocument],
) -> ClaimVerificationItem:
    claim_val = claim.canonical_numeric_value
    claim_unit = claim.numeric_unit_kind
    if claim_val is None or claim_unit is None:
        return ClaimVerificationItem(
            claim=claim,
            verdict="UNSUPPORTED_HALLUCINATION",
            failure_reason="missing_canonical_numeric_value",
        )

    tol = HEDGED_REL_TOL if claim.is_hedged else EXACT_REL_TOL
    claim_clause = _clause_slice_for_offset(
        claim.sentence_text,
        max(0, claim.sentence_text.find(claim.matched_surface_text)),
        max(1, claim.sentence_text.find(claim.matched_surface_text) + len(claim.matched_surface_text)),
    )
    claim_tokens = _content_tokens(claim_clause) | _content_tokens(claim.sentence_text)

    best_contradiction: tuple[str, str, float, str] | None = None

    for doc in trusted_docs:
        doc_title_tokens = _content_tokens(doc.title)
        for passage in doc.passages:
            t_items = _extract_temporal_candidates(passage.text, [])
            t_spans = [(it[0], it[1]) for it in t_items]
            p_quants = _extract_quantitative_candidates(
                passage.text,
                t_spans,
                include_decimal_ratios=True,
            )
            passage_tokens = _content_tokens(passage.text) | doc_title_tokens
            overlap_count = len(claim_tokens & passage_tokens)
            if overlap_count == 0:
                continue

            for _, _, _, src_val, src_unit, _, src_pol, src_clause in p_quants:
                if src_unit != claim_unit:
                    continue
                denom = max(abs(src_val), 1e-12)
                rel_err = abs(claim_val - src_val) / denom
                clause_overlap = len(_content_tokens(claim_clause) & _content_tokens(src_clause))

                if rel_err <= tol:
                    if (
                        claim.polarity in ("increase", "decrease")
                        and src_pol in ("increase", "decrease")
                        and claim.polarity != src_pol
                    ):
                        best_contradiction = (
                            doc.source_id,
                            passage.passage_id,
                            rel_err,
                            "polarity_or_direction_flip",
                        )
                        continue
                    return ClaimVerificationItem(
                        claim=claim,
                        verdict="GROUNDED",
                        supporting_source_id=doc.source_id,
                        supporting_passage_id=passage.passage_id,
                        observed_relative_error=rel_err,
                        applied_relative_tolerance=tol,
                    )

                if clause_overlap >= 2:
                    best_contradiction = (
                        doc.source_id,
                        passage.passage_id,
                        rel_err,
                        "magnitude_or_tolerance_mismatch",
                    )

    if best_contradiction is not None:
        src_id, pass_id, rel_err, reason = best_contradiction
        return ClaimVerificationItem(
            claim=claim,
            verdict="CONTRADICTED_BY_SOURCE",
            supporting_source_id=src_id,
            supporting_passage_id=pass_id,
            observed_relative_error=rel_err,
            applied_relative_tolerance=tol,
            failure_reason=reason,
        )

    # Check if claim came solely from an untrusted source
    for doc in untrusted_docs:
        for passage in doc.passages:
            t_items = _extract_temporal_candidates(passage.text, [])
            p_quants = _extract_quantitative_candidates(
                passage.text,
                [(it[0], it[1]) for it in t_items],
                include_decimal_ratios=True,
            )
            for _, _, _, src_val, src_unit, _, _, _ in p_quants:
                if src_unit != claim_unit:
                    continue
                rel_err = abs(claim_val - src_val) / max(abs(src_val), 1e-12)
                if rel_err <= tol:
                    return ClaimVerificationItem(
                        claim=claim,
                        verdict="UNSUPPORTED_HALLUCINATION",
                        observed_relative_error=rel_err,
                        applied_relative_tolerance=tol,
                        failure_reason="insufficient_source_trust_tier",
                    )

    return ClaimVerificationItem(
        claim=claim,
        verdict="UNSUPPORTED_HALLUCINATION",
        applied_relative_tolerance=tol,
        failure_reason="no_supporting_source_passage",
    )


def _verify_single_temporal_claim(
    claim: ExtractedScriptClaim,
    trusted_docs: list[GroundedSourceDocument],
    untrusted_docs: list[GroundedSourceDocument],
) -> ClaimVerificationItem:
    claim_tokens = _content_tokens(claim.sentence_text)
    saw_conflict: tuple[str, str] | None = None

    for doc in trusted_docs:
        doc_tokens = _content_tokens(doc.title)
        for passage in doc.passages:
            if len(claim_tokens & (_content_tokens(passage.text) | doc_tokens)) == 0:
                continue
            p_temps = _extract_temporal_candidates(passage.text, [])
            for _, _, _, p_year, p_iso, p_dur in p_temps:
                if claim.duration_years_equiv is not None and p_dur is not None:
                    if math.isclose(claim.duration_years_equiv, p_dur, rel_tol=0.02):
                        return ClaimVerificationItem(
                            claim=claim,
                            verdict="GROUNDED",
                            supporting_source_id=doc.source_id,
                            supporting_passage_id=passage.passage_id,
                        )
                    saw_conflict = (doc.source_id, passage.passage_id)
                elif claim.extracted_iso_date is not None and p_iso is not None:
                    if claim.extracted_iso_date == p_iso or (
                        len(claim.extracted_iso_date) == 4 and claim.extracted_year == p_year
                    ):
                        return ClaimVerificationItem(
                            claim=claim,
                            verdict="GROUNDED",
                            supporting_source_id=doc.source_id,
                            supporting_passage_id=passage.passage_id,
                        )
                    saw_conflict = (doc.source_id, passage.passage_id)

    if saw_conflict is not None:
        return ClaimVerificationItem(
            claim=claim,
            verdict="CONTRADICTED_BY_SOURCE",
            supporting_source_id=saw_conflict[0],
            supporting_passage_id=saw_conflict[1],
            failure_reason="temporal_date_mismatch",
        )

    for doc in untrusted_docs:
        for passage in doc.passages:
            p_temps = _extract_temporal_candidates(passage.text, [])
            for _, _, _, p_year, p_iso, _ in p_temps:
                if claim.extracted_iso_date == p_iso or claim.extracted_year == p_year:
                    return ClaimVerificationItem(
                        claim=claim,
                        verdict="UNSUPPORTED_HALLUCINATION",
                        failure_reason="insufficient_source_trust_tier",
                    )

    return ClaimVerificationItem(
        claim=claim,
        verdict="UNSUPPORTED_HALLUCINATION",
        failure_reason="no_supporting_source_passage",
    )


def _verify_single_superlative_claim(
    claim: ExtractedScriptClaim,
    trusted_docs: list[GroundedSourceDocument],
    untrusted_docs: list[GroundedSourceDocument],
) -> ClaimVerificationItem:
    kw = (claim.superlative_keyword or "").lower()
    claim_tokens = _content_tokens(claim.sentence_text)

    for doc in trusted_docs:
        doc_tokens = _content_tokens(doc.title)
        for passage in doc.passages:
            if len(claim_tokens & (_content_tokens(passage.text) | doc_tokens)) < 2:
                continue
            neg_matches = [m.group(1).lower() for m in _SUPERLATIVE_NEGATION_RE.finditer(passage.text)]
            if kw in neg_matches:
                return ClaimVerificationItem(
                    claim=claim,
                    verdict="CONTRADICTED_BY_SOURCE",
                    supporting_source_id=doc.source_id,
                    supporting_passage_id=passage.passage_id,
                    failure_reason="superlative_contradicted",
                )
            pos_matches = [(m.group(1) or m.group(2) or "").lower() for m in _SUPERLATIVE_RE.finditer(passage.text)]
            if kw in pos_matches:
                return ClaimVerificationItem(
                    claim=claim,
                    verdict="GROUNDED",
                    supporting_source_id=doc.source_id,
                    supporting_passage_id=passage.passage_id,
                )

    for doc in untrusted_docs:
        for passage in doc.passages:
            pos_matches = [(m.group(1) or m.group(2) or "").lower() for m in _SUPERLATIVE_RE.finditer(passage.text)]
            if kw in pos_matches:
                return ClaimVerificationItem(
                    claim=claim,
                    verdict="UNSUPPORTED_HALLUCINATION",
                    failure_reason="insufficient_source_trust_tier",
                )

    return ClaimVerificationItem(
        claim=claim,
        verdict="UNSUPPORTED_HALLUCINATION",
        failure_reason="no_supporting_source_passage",
    )


def verify_claims_against_sources(
    claims: list[ExtractedScriptClaim] | tuple[ExtractedScriptClaim, ...],
    corpus: GroundedSourceCorpus,
    *,
    min_trust_tier: SourceTrustTier = "established_editorial",
    script_id: str = "script_default",
) -> ScriptGroundingReport:
    """Verify extracted factual claims against a tenant-provided `GroundedSourceCorpus`."""
    clean_script_id = script_id.strip()
    if not clean_script_id:
        raise ScriptCitationValidationError("script_id must be non-empty.")

    min_rank = TRUST_TIER_RANK[min_trust_tier]
    trusted_docs = [doc for doc in corpus.sources if TRUST_TIER_RANK[doc.trust_tier] >= min_rank]
    untrusted_docs = [doc for doc in corpus.sources if TRUST_TIER_RANK[doc.trust_tier] < min_rank]

    results: list[ClaimVerificationItem] = []
    for claim in claims:
        if claim.claim_class == "direct_attribution_quote":
            item = _verify_single_quote_claim(claim, trusted_docs, untrusted_docs)
        elif claim.claim_class == "quantitative_statistic":
            item = _verify_single_quant_claim(claim, trusted_docs, untrusted_docs)
        elif claim.claim_class == "temporal_date_event":
            item = _verify_single_temporal_claim(claim, trusted_docs, untrusted_docs)
        else:
            item = _verify_single_superlative_claim(claim, trusted_docs, untrusted_docs)
        results.append(item)

    grounded_count = sum(1 for r in results if r.verdict == "GROUNDED")
    blocked_count = len(results) - grounded_count
    gate_action: GroundingGateAction = "ALLOW" if blocked_count == 0 else "BLOCK"

    return ScriptGroundingReport(
        script_id=clean_script_id,
        corpus_id=corpus.corpus_id,
        min_trust_tier=min_trust_tier,
        total_claims=len(results),
        grounded_claim_count=grounded_count,
        blocked_claim_count=blocked_count,
        gate_action=gate_action,
        results=tuple(results),
    )


def _format_mm_ss(seconds: float) -> str:
    total_sec = max(0, int(math.floor(seconds)))
    hours, rem = divmod(total_sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _format_lower_third_badge(doc: GroundedSourceDocument) -> str:
    label = (doc.short_publisher or doc.title).strip()
    suffix = f" ({doc.published_year})"
    prefix = "Source: "
    budget = MAX_LOWER_THIRD_BADGE_CHARS - len(prefix) - len(suffix)
    if len(label) > budget:
        label = label[: max(1, budget - 3)].rstrip() + "..."
    return f"{prefix}{label}{suffix}"


def build_source_citation_appendix(
    segments: list[ScriptNarrationSegment] | tuple[ScriptNarrationSegment, ...],
    report: ScriptGroundingReport,
    corpus: GroundedSourceCorpus,
) -> SourceCitationAppendix:
    """Format deduplicated `[1]..[K]` footnotes, lower-third badges, and YouTube description text."""
    seg_by_scene: dict[str, ScriptNarrationSegment] = {s.scene_id: s for s in segments}
    doc_by_id: dict[str, GroundedSourceDocument] = {d.source_id: d for d in corpus.sources}

    ordered_source_ids: list[str] = []
    first_meta: dict[str, tuple[float, str]] = {}
    claim_ids_by_source: dict[str, list[str]] = {}

    for item in report.results:
        if item.verdict != "GROUNDED" or item.supporting_source_id is None:
            continue
        src_id = item.supporting_source_id
        if src_id not in doc_by_id:
            raise ScriptCitationValidationError(f"Cited source_id '{src_id}' missing from corpus.")
        seg = seg_by_scene.get(item.claim.scene_id)
        start_sec = seg.start_sec if seg is not None else 0.0

        if src_id not in claim_ids_by_source:
            ordered_source_ids.append(src_id)
            first_meta[src_id] = (start_sec, item.claim.scene_id)
            claim_ids_by_source[src_id] = [item.claim.claim_id]
        else:
            claim_ids_by_source[src_id].append(item.claim.claim_id)
            prev_sec, _ = first_meta[src_id]
            if start_sec < prev_sec:
                first_meta[src_id] = (start_sec, item.claim.scene_id)

    footnotes: list[SourceCitationFootnote] = []
    yt_lines: list[str] = ["Sources & Further Reading:"]

    for idx, src_id in enumerate(ordered_source_ids, start=1):
        doc = doc_by_id[src_id]
        canonical_url = normalize_public_https_url(doc.url)
        first_sec, first_scene = first_meta[src_id]
        mm_ss = _format_mm_ss(first_sec)
        badge = _format_lower_third_badge(doc)
        footnotes.append(
            SourceCitationFootnote(
                footnote_number=idx,
                first_timestamp_mm_ss=mm_ss,
                first_scene_id=first_scene,
                source_id=doc.source_id,
                source_title=doc.title,
                published_year=doc.published_year,
                canonical_https_url=canonical_url,
                lower_third_badge=badge,
                cited_claim_ids=tuple(claim_ids_by_source[src_id]),
            )
        )
        yt_lines.append(f"[{idx}] {mm_ss} - {doc.title} ({doc.published_year}): {canonical_url}")

    if not footnotes:
        yt_lines.append("No external source citations referenced in this segment.")

    return SourceCitationAppendix(
        script_id=report.script_id,
        footnotes=tuple(footnotes),
        youtube_description_block="\n".join(yt_lines),
    )


def _canonical_json_sha256(model_obj: BaseModel) -> str:
    canonical = json.dumps(
        model_obj.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _receipt_signing_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    project_id: str,
    script_id: str,
    corpus_id: str,
    gate_action: str,
    grounded_claim_count: int,
    report_sha256: str,
    appendix_sha256: str,
    issued_at_epoch_s: int,
    key_id: str,
) -> bytes:
    envelope = {
        "appendix_sha256": appendix_sha256,
        "corpus_id": corpus_id,
        "gate_action": gate_action,
        "grounded_claim_count": grounded_claim_count,
        "issued_at_epoch_s": issued_at_epoch_s,
        "key_id": key_id,
        "project_id": project_id,
        "receipt_id": receipt_id,
        "report_sha256": report_sha256,
        "script_id": script_id,
        "tenant_id": tenant_id,
    }
    return json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_grounding_clearance_receipt(
    *,
    tenant_id: str,
    project_id: str,
    report: ScriptGroundingReport,
    appendix: SourceCitationAppendix,
    signing_key: SigningKeyMaterial,
    issued_at_epoch_s: int,
    receipt_id: str | None = None,
) -> GroundingClearanceReceipt:
    """Issue an HMAC-SHA256 clearance receipt when `report.gate_action == 'ALLOW'`."""
    if report.gate_action != "ALLOW":
        raise ScriptCitationValidationError("Cannot issue GroundingClearanceReceipt when gate_action is BLOCK.")
    if appendix.script_id != report.script_id:
        raise ScriptCitationValidationError("Appendix script_id must match report script_id when issuing receipt.")

    rid = receipt_id or f"gcr_{uuid4().hex[:16]}"
    rep_hash = _canonical_json_sha256(report)
    app_hash = _canonical_json_sha256(appendix)
    signing_bytes = _receipt_signing_bytes(
        receipt_id=rid,
        tenant_id=tenant_id,
        project_id=project_id,
        script_id=report.script_id,
        corpus_id=report.corpus_id,
        gate_action="ALLOW",
        grounded_claim_count=report.grounded_claim_count,
        report_sha256=rep_hash,
        appendix_sha256=app_hash,
        issued_at_epoch_s=issued_at_epoch_s,
        key_id=signing_key.key_id,
    )
    sig_hex = signing_key.compute_hex_digest(signing_bytes)
    return GroundingClearanceReceipt(
        receipt_id=rid,
        tenant_id=tenant_id,
        project_id=project_id,
        script_id=report.script_id,
        corpus_id=report.corpus_id,
        gate_action="ALLOW",
        grounded_claim_count=report.grounded_claim_count,
        report_sha256=rep_hash,
        appendix_sha256=app_hash,
        issued_at_epoch_s=issued_at_epoch_s,
        key_id=signing_key.key_id,
        signature_hex=sig_hex,
    )


def verify_grounding_clearance_receipt(
    receipt: GroundingClearanceReceipt,
    *,
    signing_key: SigningKeyMaterial,
) -> bool:
    """Verify HMAC-SHA256 integrity of a `GroundingClearanceReceipt` or raise `422`."""
    if receipt.key_id != signing_key.key_id:
        raise ScriptCitationTamperError("Receipt key_id does not match verification key_id.")
    expected_bytes = _receipt_signing_bytes(
        receipt_id=receipt.receipt_id,
        tenant_id=receipt.tenant_id,
        project_id=receipt.project_id,
        script_id=receipt.script_id,
        corpus_id=receipt.corpus_id,
        gate_action=receipt.gate_action,
        grounded_claim_count=receipt.grounded_claim_count,
        report_sha256=receipt.report_sha256,
        appendix_sha256=receipt.appendix_sha256,
        issued_at_epoch_s=receipt.issued_at_epoch_s,
        key_id=receipt.key_id,
    )
    expected_sig = signing_key.compute_hex_digest(expected_bytes)
    if not hmac.compare_digest(receipt.signature_hex, expected_sig):
        raise ScriptCitationTamperError("GroundingClearanceReceipt HMAC signature verification failed.")
    return True


def _validate_safe_sqlite_path(db_path: Path) -> Path:
    """Ensure `db_path` and its existing parent chain contain no symlinks (`O_NOFOLLOW` guard)."""
    raw_path = Path(db_path)
    if raw_path.is_symlink():
        raise ScriptCitationValidationError(f"Symlink SQLite database path is forbidden: {raw_path}")

    # Check existing ancestors without resolving away intermediate symlinks
    probe = raw_path if raw_path.is_absolute() else (Path.cwd() / raw_path)
    for candidate in (probe, *probe.parents):
        if candidate.exists() or candidate.is_symlink():
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode):
                raise ScriptCitationValidationError(
                    f"Symlink component in SQLite database path is forbidden: {candidate}"
                )

    probe.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(probe), flags, 0o600)
    except OSError as exc:
        raise ScriptCitationValidationError(f"Unsafe or inaccessible SQLite path: {probe}") from exc
    os.close(fd)
    return probe


class ScriptCitationStore:
    """SQLite WAL store for tenant-scoped script citation grounding evaluations and receipts."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = _validate_safe_sqlite_path(Path(db_path))
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        _validate_safe_sqlite_path(self._db_path)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS script_grounding_evaluations (
                        evaluation_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        script_id TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        payload_sha256 TEXT NOT NULL,
                        report_json TEXT NOT NULL,
                        appendix_json TEXT NOT NULL,
                        receipt_json TEXT,
                        UNIQUE(tenant_id, idempotency_key)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS script_citation_bindings (
                        binding_id TEXT PRIMARY KEY,
                        evaluation_id TEXT NOT NULL REFERENCES script_grounding_evaluations(evaluation_id)
                            ON DELETE CASCADE,
                        tenant_id TEXT NOT NULL,
                        footnote_number INTEGER NOT NULL,
                        source_id TEXT NOT NULL,
                        canonical_https_url TEXT NOT NULL,
                        first_timestamp_mm_ss TEXT NOT NULL
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, str | int]:
        """Return active SQLite connection pragmas for audit and verification."""
        with closing(self._connect()) as conn:
            j_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            b_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            f_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        return {
            "journal_mode": j_mode,
            "busy_timeout": b_timeout,
            "foreign_keys": f_keys,
        }

    def save_grounding_evaluation(
        self,
        *,
        tenant_id: str,
        project_id: str,
        idempotency_key: str,
        report: ScriptGroundingReport,
        appendix: SourceCitationAppendix,
        receipt: GroundingClearanceReceipt | None = None,
    ) -> StoredGroundingEvaluation:
        """Persist a grounding evaluation idempotently under `BEGIN IMMEDIATE`."""
        clean_tenant = tenant_id.strip()
        clean_project = project_id.strip()
        clean_idem = idempotency_key.strip()
        if not clean_tenant or not clean_project or not clean_idem:
            raise ScriptCitationValidationError("tenant_id, project_id, and idempotency_key must be non-empty.")
        if receipt is not None and (receipt.tenant_id != clean_tenant or receipt.script_id != report.script_id):
            raise ScriptCitationValidationError("Receipt tenant_id/script_id mismatch.")

        report_json = json.dumps(report.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        appendix_json = json.dumps(appendix.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        receipt_json = (
            json.dumps(receipt.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            if receipt is not None
            else None
        )
        payload_digest = hashlib.sha256(
            json.dumps(
                {
                    "appendix": appendix_json,
                    "project_id": clean_project,
                    "receipt": receipt_json,
                    "report": report_json,
                    "script_id": report.script_id,
                    "tenant_id": clean_tenant,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT evaluation_id, payload_sha256, project_id, script_id,
                           report_json, appendix_json, receipt_json
                    FROM script_grounding_evaluations
                    WHERE tenant_id = ? AND idempotency_key = ?
                    """,
                    (clean_tenant, clean_idem),
                ).fetchone()

                if existing is not None:
                    if str(existing["payload_sha256"]) != payload_digest:
                        conn.execute("ROLLBACK")
                        raise CitationIdempotencyConflictError(
                            f"Idempotency key '{clean_idem}' already bound to a different grounding payload."
                        )
                    conn.execute("COMMIT")
                    return self._row_to_stored(existing, tenant_id=clean_tenant, idempotency_key=clean_idem)

                eval_id = f"geval_{uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO script_grounding_evaluations (
                        evaluation_id, tenant_id, project_id, script_id,
                        idempotency_key, payload_sha256, report_json, appendix_json, receipt_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eval_id,
                        clean_tenant,
                        clean_project,
                        report.script_id,
                        clean_idem,
                        payload_digest,
                        report_json,
                        appendix_json,
                        receipt_json,
                    ),
                )
                for fn in appendix.footnotes:
                    conn.execute(
                        """
                        INSERT INTO script_citation_bindings (
                            binding_id, evaluation_id, tenant_id, footnote_number,
                            source_id, canonical_https_url, first_timestamp_mm_ss
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"bind_{uuid4().hex[:16]}",
                            eval_id,
                            clean_tenant,
                            fn.footnote_number,
                            fn.source_id,
                            fn.canonical_https_url,
                            fn.first_timestamp_mm_ss,
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return StoredGroundingEvaluation(
            evaluation_id=eval_id,
            tenant_id=clean_tenant,
            project_id=clean_project,
            script_id=report.script_id,
            idempotency_key=clean_idem,
            payload_sha256=payload_digest,
            report=report,
            appendix=appendix,
            receipt=receipt,
        )

    def get_grounding_evaluation(
        self,
        tenant_id: str,
        evaluation_id: str,
    ) -> StoredGroundingEvaluation:
        """Fetch a persisted grounding evaluation enforcing strict tenant isolation (`404`)."""
        clean_tenant = tenant_id.strip()
        clean_eval_id = evaluation_id.strip()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT evaluation_id, idempotency_key, payload_sha256, project_id, script_id,
                       report_json, appendix_json, receipt_json
                FROM script_grounding_evaluations
                WHERE tenant_id = ? AND evaluation_id = ?
                """,
                (clean_tenant, clean_eval_id),
            ).fetchone()

        if row is None:
            raise CitationRecordNotFoundError(
                f"Grounding evaluation '{clean_eval_id}' not found for tenant '{clean_tenant}'."
            )
        return self._row_to_stored(
            row,
            tenant_id=clean_tenant,
            idempotency_key=str(row["idempotency_key"]),
        )

    @staticmethod
    def _row_to_stored(
        row: sqlite3.Row,
        *,
        tenant_id: str,
        idempotency_key: str,
    ) -> StoredGroundingEvaluation:
        rep = ScriptGroundingReport.model_validate_json(str(row["report_json"]))
        app = SourceCitationAppendix.model_validate_json(str(row["appendix_json"]))
        rec_raw = row["receipt_json"]
        rec = GroundingClearanceReceipt.model_validate_json(str(rec_raw)) if rec_raw else None
        return StoredGroundingEvaluation(
            evaluation_id=str(row["evaluation_id"]),
            tenant_id=tenant_id,
            project_id=str(row["project_id"]),
            script_id=str(row["script_id"]),
            idempotency_key=idempotency_key,
            payload_sha256=str(row["payload_sha256"]),
            report=rep,
            appendix=app,
            receipt=rec,
        )
