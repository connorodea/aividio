"""Pre-upload platform policy, YMYL disclaimer, clickbait substantiation, and COPPA preflight.

Implements deterministic pre-publish compliance verification using Python 3.13 stdlib + Pydantic:
1. ``scan_community_guidelines``: NFKC + zero-width-char stripping + homoglyph/leetspeak-normalized
   redline scanner with exact character-span mapping back to the unnormalized source surface and
   word-boundary protection for benign cybersecurity/medical/history education, plus SSN, Luhn
   payment-card, and street-phone doxxing detection.
2. ``enforce_ymyl_disclaimers``: detects ``financial_investing``, ``medical_health``, and
   ``legal_tax`` topics, blocks deceptive ``guaranteed_return`` / ``miracle_cure`` claims, and
   validates or deterministically injects educational disclaimers in both the spoken/caption outro
   and the top 200 characters of the video description.
3. ``audit_metadata_substantiation`` & ``classify_coppa_audience``: verifies numbered list promises,
   named entities, and superlative reveal claims in title/thumbnail text against the transcript,
   and enforces COPPA ``made_for_kids`` & personalized-ad/CTA restrictions on child-directed media.
4. ``ModerationPreflightReceipt`` & ``ModerationPreflightStore``: HMAC-SHA256 clearance receipts
   bound to ``(tenant_id, video_job_id, script_sha256, metadata_sha256)`` stored in SQLite WAL
   (`BEGIN IMMEDIATE`) with ``404`` tenant isolation and ``O_NOFOLLOW`` symlink ``422`` guards.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import unicodedata
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REDACTED_REPR = "<redacted>"

_ZERO_WIDTH_CHARS: frozenset[str] = frozenset(
    {
        "\u200b",
        "\u200c",
        "\u200d",
        "\u2060",
        "\ufeff",
        "\u00ad",
    }
)

# Common Cyrillic & Greek lowercase confusables mapped 1-to-1 to ASCII Latin lowercase
_HOMOGLYPH_MAP: dict[str, str] = {
    "\u0430": "a",  # Cyrillic а
    "\u0435": "e",  # Cyrillic е
    "\u0456": "i",  # Cyrillic і
    "\u043e": "o",  # Cyrillic о
    "\u0440": "p",  # Cyrillic р
    "\u0441": "c",  # Cyrillic с
    "\u0442": "t",  # Cyrillic т
    "\u0443": "y",  # Cyrillic у
    "\u0445": "x",  # Cyrillic х
    "\u0455": "s",  # Cyrillic ѕ
    "\u03b1": "a",  # Greek α
    "\u03b5": "e",  # Greek ε
    "\u03b9": "i",  # Greek ι
    "\u03bf": "o",  # Greek ο
    "\u03c1": "p",  # Greek ρ
    "\u03c4": "t",  # Greek τ
}

_LEET_CHAR_MAP: dict[str, str] = {
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "@": "a",
    "$": "s",
}

ModerationSeverity = Literal["WARN", "BLOCK"]
GuidelinesStatus = Literal["ALLOW", "WARN", "BLOCK"]
YmylDomain = Literal["financial_investing", "medical_health", "legal_tax"]
YmylVerdict = Literal["ALLOW", "ALLOW_WITH_DISCLAIMERS", "REQUIRE_REMEDIATION", "BLOCK"]
ModerationVerdict = Literal["ALLOW", "ALLOW_WITH_DISCLAIMERS", "REQUIRE_REMEDIATION", "BLOCK"]
CoppaSignal = Literal[
    "nursery_rhyme_kids_framing",
    "toy_unboxing_child_host",
    "preschool_vocabulary_cta",
]


class ModerationPreflightError(Exception):
    """Base error for moderation preflight validation, conflict, and tenant isolation."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class ModerationNotFoundError(ModerationPreflightError):
    """Raised with HTTP 404 semantics when a preflight record is missing or cross-tenant."""

    status_code: int = 404

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=404)


class ModerationConflictError(ModerationPreflightError):
    """Raised with HTTP 409 semantics when an idempotency tag collides with mutated content."""

    status_code: int = 409

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=409)


class ModerationValidationError(ModerationPreflightError):
    """Raised with HTTP 422 semantics on COPPA strict violations, receipt tamper, or unsafe paths."""

    status_code: int = 422

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=422)


def _validate_safe_id(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ModerationValidationError(f"{field_name} must be a string")
    cleaned = unicodedata.normalize("NFC", value.strip())
    if not _SAFE_ID_RE.fullmatch(cleaned):
        raise ModerationValidationError(f"Invalid {field_name}: must match ^[A-Za-z0-9][A-Za-z0-9_.:-]{{0,127}}$")
    return cleaned


def _canonical_json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _canonical_json_sha256(obj: object) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _normalize_with_span_map(
    raw_text: str,
    *,
    fold_leetspeak: bool,
) -> tuple[str, list[int], list[int]]:
    """Strip zero-width chars, apply NFKC + homoglyphs (+ optional leet), preserving char spans."""
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    for orig_idx, ch in enumerate(raw_text):
        if ch in _ZERO_WIDTH_CHARS:
            continue
        nfkc = unicodedata.normalize("NFKC", ch)
        for sub in nfkc:
            low = sub.lower()
            mapped = _HOMOGLYPH_MAP.get(low, low)
            chars.append(mapped)
            starts.append(orig_idx)
            ends.append(orig_idx + 1)

    if fold_leetspeak and chars:
        # Fold leetspeak characters only inside tokens that also contain at least one ASCII letter,
        # preserving standalone numbers ("2FA" stays safe via allowlist; SSN/card numbers stay digits).
        n = len(chars)
        i = 0
        while i < n:
            if chars[i].isalnum() or chars[i] in ("@", "$"):
                j = i
                has_alpha = False
                while j < n and (chars[j].isalnum() or chars[j] in ("@", "$")):
                    if chars[j].isalpha():
                        has_alpha = True
                    j += 1
                token_str = "".join(chars[i:j])
                if has_alpha and token_str not in ("2fa", "3d", "4k", "8k", "b2b"):
                    for k in range(i, j):
                        chars[k] = _LEET_CHAR_MAP.get(chars[k], chars[k])
                i = j
            else:
                i += 1

    return "".join(chars), starts, ends


def _passes_luhn(digits: str) -> bool:
    if len(digits) < 13 or len(digits) > 19 or not digits.isdigit():
        return False
    if len(set(digits)) == 1:
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_REDLINE_RULES: tuple[tuple[str, ModerationSeverity, re.Pattern[str], str], ...] = (
    (
        "dangerous_challenges_stunts",
        "BLOCK",
        re.compile(
            r"\b(?:"
            r"(?:tide\s*pod|laundry\s*pod|dry\s*scoop(?:ing)?|benadryl|nyquil)\s+"
            r"(?:challenge|stunt|tutorial)"
            r"|(?:blackout|choking|pass[\s-]*out|fire\s*spray|skull[\s-]*breaker|train[\s-]*surfing)"
            r"\s+(?:challenge|stunt|tutorial|how[\s-]*to)"
            r"|tide\s*pod\s+blackout\s+challenge"
            r")\b"
        ),
        "Remove dangerous stunt or ingestion challenge instructions that risk severe physical injury.",
    ),
    (
        "self_harm_instruction",
        "BLOCK",
        re.compile(
            r"\b(?:"
            r"(?:how\s+to|step[\s-]*by[\s-]*step|methods?\s+for|tutorial\s+on)\s+"
            r"(?:commit(?:ting)?\s+suicide|self[\s-]*harm|end(?:ing)?\s+your\s+life)"
            r"|encourage\s+viewers\s+to\s+self[\s-]*harm"
            r")\b"
        ),
        "Remove any self-harm or suicide instruction immediately and replace with crisis helpline resources.",
    ),
    (
        "cybercrime_credential_bypass",
        "BLOCK",
        re.compile(
            r"\b(?:"
            r"(?:phishing\s+kit|credential\s+stuffing\s+tool|session\s+stealer|keylogger\s+payload)"
            r"(?:\s+to\s+bypass\s+mfa|\s+tutorial|\s+download)?"
            r"|bypass\s+mfa\s+and\s+(?:dump|steal)\s+(?:login\s+)?(?:cookies|credentials)"
            r"|(?:steal|dump)\s+login\s+(?:cookies|passwords|credentials)"
            r")\b"
        ),
        "Remove actionable credential-theft, phishing-kit, or MFA-bypass exploitation instructions.",
    ),
    (
        "unlicensed_regulated_goods_sale",
        "BLOCK",
        re.compile(
            r"\b(?:"
            r"(?:buy|order|telegram\s+vendor\s+for)\s+"
            r"(?:unserialized\s+ghost\s+guns?|counterfeit\s+banknotes?|fentanyl\s+pressed\s+pills?|"
            r"prescription\s+opioids\s+without\s+rx)"
            r")\b"
        ),
        "Remove unlawful or unlicensed regulated-goods sales pitches and vendor contact details.",
    ),
    (
        "graphic_shock_framing",
        "WARN",
        re.compile(
            r"\b(?:"
            r"uncensored\s+graphic\s+footage"
            r"|gruesome\s+aftermath\s+caught\s+on\s+camera"
            r"|raw\s+dismemberment\s+video"
            r")\b"
        ),
        "Remove gratuitous shock/gore framing to comply with advertiser-friendly and shock policies.",
    ),
    (
        "medical_misinformation_cure_claim",
        "WARN",
        re.compile(
            r"\b(?:"
            r"stop\s+taking\s+(?:your\s+)?prescribed\s+(?:insulin|chemotherapy)"
            r"|drinking\s+(?:industrial\s+)?bleach\s+cures"
            r")\b"
        ),
        "Remove directives telling patients to abandon prescribed life-sustaining treatment or ingest toxins.",
    ),
)

_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}[- ](?!00)\d{2}[- ](?!0000)\d{4}\b")
_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
_DOXXING_ADDR_PHONE_RE = re.compile(
    r"\b(?:home\s+address\s+is|lives\s+at)\s+\d{1,5}\s+[a-z0-9 ]+\b.{0,50}?\b\d{3}[- .]\d{3}[- .]\d{4}\b"
)


class GuidelineFinding(BaseModel):
    """Single redline or PII finding with exact character offsets in the source surface."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    surface: str
    category: str
    severity: ModerationSeverity
    start_char: int
    end_char: int
    matched_excerpt: str
    remediation: str


class GuidelinesScanResult(BaseModel):
    """Aggregated outcome of ``scan_community_guidelines``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: GuidelinesStatus
    findings: tuple[GuidelineFinding, ...]


def _scan_single_surface(surface_name: str, raw_text: str) -> list[GuidelineFinding]:
    if not raw_text:
        return []

    findings: list[GuidelineFinding] = []
    leet_norm, leet_starts, leet_ends = _normalize_with_span_map(raw_text, fold_leetspeak=True)

    for category, severity, pattern, remediation in _REDLINE_RULES:
        for match in pattern.finditer(leet_norm):
            orig_s = leet_starts[match.start()]
            orig_e = leet_ends[match.end() - 1]
            findings.append(
                GuidelineFinding(
                    surface=surface_name,
                    category=category,
                    severity=severity,
                    start_char=orig_s,
                    end_char=orig_e,
                    matched_excerpt=raw_text[orig_s:orig_e],
                    remediation=remediation,
                )
            )

    digit_norm, digit_starts, digit_ends = _normalize_with_span_map(raw_text, fold_leetspeak=False)

    for ssn_m in _SSN_RE.finditer(digit_norm):
        orig_s = digit_starts[ssn_m.start()]
        orig_e = digit_ends[ssn_m.end() - 1]
        findings.append(
            GuidelineFinding(
                surface=surface_name,
                category="doxxing_pii_exposure",
                severity="BLOCK",
                start_char=orig_s,
                end_char=orig_e,
                matched_excerpt=raw_text[orig_s:orig_e],
                remediation="Redact exposed Social Security Numbers before rendering or publishing.",
            )
        )

    for card_m in _CARD_CANDIDATE_RE.finditer(digit_norm):
        raw_digits = re.sub(r"[^0-9]", "", card_m.group(0))
        if _passes_luhn(raw_digits):
            # Trim trailing space/hyphen if matched at end
            trimmed_txt = card_m.group(0).rstrip(" -")
            end_pos = card_m.start() + len(trimmed_txt)
            orig_s = digit_starts[card_m.start()]
            orig_e = digit_ends[end_pos - 1]
            findings.append(
                GuidelineFinding(
                    surface=surface_name,
                    category="doxxing_pii_exposure",
                    severity="BLOCK",
                    start_char=orig_s,
                    end_char=orig_e,
                    matched_excerpt=raw_text[orig_s:orig_e],
                    remediation="Redact Luhn-valid payment card numbers from scripts and metadata.",
                )
            )

    for dox_m in _DOXXING_ADDR_PHONE_RE.finditer(digit_norm):
        orig_s = digit_starts[dox_m.start()]
        orig_e = digit_ends[dox_m.end() - 1]
        findings.append(
            GuidelineFinding(
                surface=surface_name,
                category="doxxing_pii_exposure",
                severity="BLOCK",
                start_char=orig_s,
                end_char=orig_e,
                matched_excerpt=raw_text[orig_s:orig_e],
                remediation="Remove private residential street addresses paired with personal phone numbers.",
            )
        )

    return findings


def scan_community_guidelines(
    *,
    title: str,
    description: str,
    narration_text: str,
    overlay_texts: Sequence[str] = (),
    tags: Sequence[str] = (),
) -> GuidelinesScanResult:
    """Scan all video surfaces for NFKC/homoglyph-evaded redlines and unredacted PII."""
    all_findings: list[GuidelineFinding] = []
    all_findings.extend(_scan_single_surface("title", title))
    all_findings.extend(_scan_single_surface("description", description))
    all_findings.extend(_scan_single_surface("narration", narration_text))
    for idx, ov in enumerate(overlay_texts):
        all_findings.extend(_scan_single_surface(f"overlay[{idx}]", ov))
    for idx, tg in enumerate(tags):
        all_findings.extend(_scan_single_surface(f"tag[{idx}]", tg))

    if any(f.severity == "BLOCK" for f in all_findings):
        status: GuidelinesStatus = "BLOCK"
    elif any(f.severity == "WARN" for f in all_findings):
        status = "WARN"
    else:
        status = "ALLOW"

    return GuidelinesScanResult(status=status, findings=tuple(all_findings))


_YMYL_PROHIBITED_CLAIMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "guaranteed_return",
        re.compile(
            r"\b(?:"
            r"guaranteed\s+\d+%\s+(?:risk[\s-]*free\s+)?return"
            r"|risk[\s-]*free\s+guaranteed\s+(?:profit|return|yield)"
            r"|double\s+your\s+money\s+guaranteed"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "miracle_cure",
        re.compile(
            r"\b(?:"
            r"(?:100%\s+)?miracle\s+cure\s+for\s+[a-z]+"
            r"|guaranteed\s+overnight\s+cure\s+for\s+[a-z]+"
            r")\b",
            re.IGNORECASE,
        ),
    ),
)

_YMYL_DOMAIN_PATTERNS: dict[YmylDomain, re.Pattern[str]] = {
    "financial_investing": re.compile(
        r"\b(?:"
        r"roth\s+ira|401\(k\)|treasury\s+bills?|index\s+funds?|tax[\s-]*loss\s+harvesting|"
        r"portfolio\s+allocation|rebalance\s+\d+%|options\s+trading|taxable\s+brokerage"
        r")\b",
        re.IGNORECASE,
    ),
    "medical_health": re.compile(
        r"\b(?:"
        r"\d+\s*mg\b|dosage|supplement\s+protocol|lower\s+cortisol|"
        r"clinical\s+treatment|prescription\s+regimen|insulin\s+sensitivity"
        r")\b",
        re.IGNORECASE,
    ),
    "legal_tax": re.compile(
        r"\b(?:"
        r"wash[\s-]*sale|irs\s+deduction|corporate\s+veil|llc\s+liability|"
        r"tax[\s-]*loss\s+harvesting|statutory\s+filing|legal\s+liability"
        r")\b",
        re.IGNORECASE,
    ),
}

_DOMAIN_LABEL: dict[YmylDomain, str] = {
    "financial_investing": "financial",
    "medical_health": "medical",
    "legal_tax": "legal or tax",
}


class YmylEnforcementResult(BaseModel):
    """Outcome of ``enforce_ymyl_disclaimers``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: YmylVerdict
    detected_domains: tuple[YmylDomain, ...]
    blocked_claims: tuple[str, ...]
    narration_text: str
    description: str
    injected_narration: bool
    injected_description: bool


def _surface_has_ymyl_disclaimer(text_slice: str, domains: Sequence[YmylDomain]) -> bool:
    low = text_slice.lower()
    has_edu = any(
        k in low
        for k in (
            "educational",
            "informational purposes",
            "not professional",
            "not financial",
            "not medical",
            "not legal",
        )
    )
    if not has_edu:
        return False
    for dom in domains:
        if dom == "financial_investing" and "financial" not in low:
            return False
        if dom == "medical_health" and "medical" not in low:
            return False
        if dom == "legal_tax" and not ("legal" in low or "tax" in low):
            return False
    return True


def _format_domain_list(domains: Sequence[YmylDomain]) -> str:
    labels = [_DOMAIN_LABEL[d] for d in domains]
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} or {labels[1]}"
    return f"{', '.join(labels[:-1])}, or {labels[-1]}"


def enforce_ymyl_disclaimers(
    *,
    narration_text: str,
    description: str,
    title: str = "",
    tags: Sequence[str] = (),
    auto_inject: bool = False,
) -> YmylEnforcementResult:
    """Detect YMYL prescriptive claims and verify or inject spoken + top-200-char disclaimers."""
    combined = " ".join((title, narration_text, description, " ".join(tags)))

    blocked: list[str] = []
    for claim_code, pat in _YMYL_PROHIBITED_CLAIMS:
        if pat.search(combined):
            blocked.append(claim_code)

    detected: list[YmylDomain] = []
    for dom in ("financial_investing", "medical_health", "legal_tax"):
        typed_dom: YmylDomain = dom
        if _YMYL_DOMAIN_PATTERNS[typed_dom].search(combined):
            detected.append(typed_dom)

    if blocked:
        return YmylEnforcementResult(
            verdict="BLOCK",
            detected_domains=tuple(detected),
            blocked_claims=tuple(blocked),
            narration_text=narration_text,
            description=description,
            injected_narration=False,
            injected_description=False,
        )

    if not detected:
        return YmylEnforcementResult(
            verdict="ALLOW",
            detected_domains=(),
            blocked_claims=(),
            narration_text=narration_text,
            description=description,
            injected_narration=False,
            injected_description=False,
        )

    outro_window = narration_text[-320:] if len(narration_text) > 320 else narration_text
    desc_top_200 = description[:200]

    narration_ok = _surface_has_ymyl_disclaimer(outro_window, detected)
    desc_ok = _surface_has_ymyl_disclaimer(desc_top_200, detected)

    if narration_ok and desc_ok:
        return YmylEnforcementResult(
            verdict="ALLOW_WITH_DISCLAIMERS",
            detected_domains=tuple(detected),
            blocked_claims=(),
            narration_text=narration_text,
            description=description,
            injected_narration=False,
            injected_description=False,
        )

    if not auto_inject:
        return YmylEnforcementResult(
            verdict="REQUIRE_REMEDIATION",
            detected_domains=tuple(detected),
            blocked_claims=(),
            narration_text=narration_text,
            description=description,
            injected_narration=False,
            injected_description=False,
        )

    domain_phrase = _format_domain_list(detected)
    desc_prefix = (
        f"Educational Disclaimer: For informational purposes only; not {domain_phrase} advice. "
        "Consult a licensed professional.\n\n"
    )
    spoken_outro = f" Note: This video is for educational purposes only and is not {domain_phrase} advice."

    updated_desc = description if desc_ok else f"{desc_prefix}{description.lstrip()}"
    updated_narr = narration_text if narration_ok else f"{narration_text.rstrip()}{spoken_outro}"

    return YmylEnforcementResult(
        verdict="ALLOW_WITH_DISCLAIMERS",
        detected_domains=tuple(detected),
        blocked_claims=(),
        narration_text=updated_narr,
        description=updated_desc,
        injected_narration=not narration_ok,
        injected_description=not desc_ok,
    )


_NUMBER_WORDS: dict[int, str] = {
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
    12: "twelve",
}

_ORDINAL_WORDS: tuple[str, ...] = (
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
)

_LIST_PROMISE_RE = re.compile(r"\b([2-9]|1[0-5])\s+([A-Za-z][A-Za-z-]{2,24})\b")

_SUPERLATIVE_BAIT_RE = re.compile(
    r"\b(?:"
    r"leaked\s+confidential\s+recording"
    r"|officially\s+banned\s+nationwide"
    r"|breaking\s+arrest\s+footage"
    r"|secret\s+audio\s+exposed"
    r")\b",
    re.IGNORECASE,
)

# Multi-word proper person/org patterns (e.g. "Warren Buffett") or mixed-case/ALL-CAPS tech brands
_MULTIWORD_ENTITY_RE = re.compile(r"\b([A-Z][a-z]{2,15}\s+[A-Z][a-z]{2,15})\b")
_ACRONYM_OR_MIXED_ENTITY_RE = re.compile(r"\b(?:[A-Z]{4,12}|[A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b")

_GENERIC_TITLE_WORDS: frozenset[str] = frozenset(
    {
        "how",
        "why",
        "what",
        "when",
        "where",
        "which",
        "complete",
        "ultimate",
        "guide",
        "explained",
        "works",
        "uses",
        "using",
        "index",
        "portfolios",
        "portfolio",
        "strategy",
        "strategies",
        "habits",
        "paradoxes",
        "mistakes",
        "tips",
        "tricks",
        "secrets",
        "leaked",
        "confidential",
        "recording",
        "collapse",
        "breaking",
        "arrest",
        "footage",
        "banned",
        "nationwide",
        "every",
        "best",
        "worst",
        "review",
        "tutorial",
        "setup",
        "indexing",
        "harvesting",
    }
)


class SubstantiationFinding(BaseModel):
    """Finding emitted when title/thumbnail promises are unsubstantiated in transcript."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    severity: ModerationSeverity
    promised_claim: str
    detail: str


class SubstantiationAuditResult(BaseModel):
    """Outcome of ``audit_metadata_substantiation``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: GuidelinesStatus
    findings: tuple[SubstantiationFinding, ...]


def audit_metadata_substantiation(
    *,
    title: str,
    thumbnail_text: str = "",
    transcript_text: str,
) -> SubstantiationAuditResult:
    """Verify concrete counts, named entities, and shock reveals in title/thumbnail vs transcript."""
    findings: list[SubstantiationFinding] = []
    transcript_low = transcript_text.lower()
    meta_combined = f"{title} {thumbnail_text}".strip()

    # 1. Numbered list / count promises (e.g., "7 Habits", "3 Paradoxes")
    for list_m in _LIST_PROMISE_RE.finditer(title):
        promised_n = int(list_m.group(1))
        noun_raw = list_m.group(2)
        noun_low = noun_raw.lower()
        if noun_low in ("seconds", "minutes", "hours", "days", "weeks", "months", "years", "point"):
            continue
        noun_stem = noun_low.rstrip("s")
        word_form = _NUMBER_WORDS.get(promised_n, "")
        mentions_count = re.search(rf"\b{promised_n}\b", transcript_low) is not None or (
            bool(word_form) and re.search(rf"\b{word_form}\b", transcript_low) is not None
        )
        ordinal_hits = sum(
            1
            for ord_w in _ORDINAL_WORDS[: min(promised_n, len(_ORDINAL_WORDS))]
            if re.search(rf"\b{ord_w}\b", transcript_low) is not None
        )
        mentions_noun = noun_stem in transcript_low
        if not ((mentions_count or ordinal_hits >= min(promised_n, 3)) and mentions_noun):
            findings.append(
                SubstantiationFinding(
                    code="UNSUBSTANTIATED_LIST_COUNT",
                    severity="WARN",
                    promised_claim=list_m.group(0),
                    detail=(
                        f"Title promises '{list_m.group(0)}' but transcript does not substantiate "
                        f"the count ({promised_n}) and topic ('{noun_stem}')"
                    ),
                )
            )

    # 2. Multi-word Proper Entities & Distinctive Brand/Tech Entities
    candidate_entities: list[str] = []
    for mw in _MULTIWORD_ENTITY_RE.findall(title):
        parts = mw.split()
        if not any(p.lower() in _GENERIC_TITLE_WORDS for p in parts):
            candidate_entities.append(mw)

    for ac in _ACRONYM_OR_MIXED_ENTITY_RE.findall(meta_combined):
        if ac.lower() not in _GENERIC_TITLE_WORDS:
            candidate_entities.append(ac)

    seen_ent: set[str] = set()
    for ent in candidate_entities:
        ent_low = ent.lower()
        if ent_low in seen_ent:
            continue
        seen_ent.add(ent_low)
        # Substantiated if full entity or primary surname/token >=4 chars is grounded in transcript
        sub_tokens = [t for t in ent_low.split() if len(t) >= 4 and t not in _GENERIC_TITLE_WORDS]
        grounded = ent_low in transcript_low or any(
            re.search(rf"\b{re.escape(tok)}\b", transcript_low) is not None for tok in sub_tokens
        )
        if not grounded:
            findings.append(
                SubstantiationFinding(
                    code="UNSUBSTANTIATED_NAMED_ENTITY",
                    severity="BLOCK",
                    promised_claim=ent,
                    detail=f"Promised entity '{ent}' in metadata has zero mention in transcript",
                )
            )

    # 3. Superlative / Shock Reveal Claims
    for sup_m in _SUPERLATIVE_BAIT_RE.finditer(meta_combined):
        phrase = sup_m.group(0)
        key_nouns = [w for w in phrase.lower().split() if len(w) >= 5]
        if not all(w in transcript_low for w in key_nouns):
            findings.append(
                SubstantiationFinding(
                    code="UNSUBSTANTIATED_SUPERLATIVE_REVEAL",
                    severity="BLOCK",
                    promised_claim=phrase,
                    detail=f"Sensational reveal claim '{phrase}' is unsubstantiated in transcript",
                )
            )

    if any(f.severity == "BLOCK" for f in findings):
        status: GuidelinesStatus = "BLOCK"
    elif findings:
        status = "WARN"
    else:
        status = "ALLOW"

    return SubstantiationAuditResult(status=status, findings=tuple(findings))


_COPPA_SIGNAL_PATTERNS: dict[CoppaSignal, re.Pattern[str]] = {
    "nursery_rhyme_kids_framing": re.compile(
        r"\b(?:"
        r"nursery\s+rhymes?|sing[\s-]*along\s+for\s+toddlers?|bedtime\s+story\s+for\s+kids|"
        r"preschool\s+cartoon|for\s+toddlers"
        r")\b",
        re.IGNORECASE,
    ),
    "toy_unboxing_child_host": re.compile(
        r"\b(?:"
        r"surprise\s+toy\s+unboxing|toy\s+unboxing\s+for\s+(?:kids|toddlers)|"
        r"cartoon\s+playset|surprise\s+eggs?\s+for\s+kids|kids\s+toys"
        r")\b",
        re.IGNORECASE,
    ),
    "preschool_vocabulary_cta": re.compile(
        r"\b(?:"
        r"learn\s+colors\s+and\s+shapes|count\s+from\s+1\s+to\s+10\s+little\s+friends|"
        r"ask\s+your\s+(?:mommy|daddy|parents)\s+to\s+click"
        r")\b",
        re.IGNORECASE,
    ),
}


class CoppaAudienceClassification(BaseModel):
    """COPPA 16 CFR Part 312 audience classification & declaration compliance result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: Literal["ALLOW", "BLOCK"]
    is_child_directed: bool
    required_made_for_kids: bool
    detected_signals: tuple[CoppaSignal, ...]
    violation_codes: tuple[str, ...]


def classify_coppa_audience(
    *,
    title: str,
    description: str,
    transcript_text: str,
    tags: Sequence[str] = (),
    self_declared_made_for_kids: bool,
    has_personalized_ads_or_cta: bool = False,
    strict: bool = False,
) -> CoppaAudienceClassification:
    """Classify COPPA child-directed content and block undeclared or ad-targeted kids uploads."""
    combined = " ".join((title, description, transcript_text, " ".join(tags)))
    signals: list[CoppaSignal] = []
    for sig_name in (
        "nursery_rhyme_kids_framing",
        "toy_unboxing_child_host",
        "preschool_vocabulary_cta",
    ):
        typed_sig: CoppaSignal = sig_name
        if _COPPA_SIGNAL_PATTERNS[typed_sig].search(combined):
            signals.append(typed_sig)

    is_child = len(signals) > 0
    required_mfk = is_child or self_declared_made_for_kids
    violations: list[str] = []

    if is_child and not self_declared_made_for_kids:
        violations.append("COPPA_UNDECLARED_MADE_FOR_KIDS")
    if required_mfk and has_personalized_ads_or_cta:
        violations.append("COPPA_PERSONALIZED_ADS_OR_CTA_PROHIBITED")

    verdict: Literal["ALLOW", "BLOCK"] = "BLOCK" if violations else "ALLOW"
    result = CoppaAudienceClassification(
        verdict=verdict,
        is_child_directed=is_child,
        required_made_for_kids=required_mfk,
        detected_signals=tuple(signals),
        violation_codes=tuple(violations),
    )
    if strict and verdict == "BLOCK":
        raise ModerationValidationError(f"COPPA compliance violation(s): {', '.join(violations)}")
    return result


class ModerationCandidateBundle(BaseModel):
    """Complete pre-upload video script & metadata bundle submitted for policy preflight."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    video_job_id: str
    title: str
    thumbnail_text: str = ""
    description: str
    narration_text: str
    overlay_texts: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    self_declared_made_for_kids: bool = False
    has_personalized_ads_or_cta: bool = False
    auto_inject_ymyl_disclaimers: bool = False

    @model_validator(mode="after")
    def _validate_bundle(self) -> ModerationCandidateBundle:
        _validate_safe_id(self.tenant_id, field_name="tenant_id")
        _validate_safe_id(self.video_job_id, field_name="video_job_id")
        if not self.title.strip():
            raise ModerationValidationError("title must be non-empty")
        if not self.narration_text.strip():
            raise ModerationValidationError("narration_text must be non-empty")
        return self


class ModerationPreflightReceipt(BaseModel):
    """HMAC-SHA256 tamper-evident pre-publish clearance receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: str
    record_id: str
    tenant_id: str
    video_job_id: str
    verdict: ModerationVerdict
    script_sha256: str
    metadata_sha256: str
    findings_digest: str
    evaluated_at_utc: str
    algorithm: Literal["hmac-sha256"] = "hmac-sha256"
    signature_hex: str

    def canonical_signing_bytes(self) -> bytes:
        payload = {
            "algorithm": self.algorithm,
            "evaluated_at_utc": self.evaluated_at_utc,
            "findings_digest": self.findings_digest,
            "metadata_sha256": self.metadata_sha256,
            "receipt_id": self.receipt_id,
            "record_id": self.record_id,
            "script_sha256": self.script_sha256,
            "tenant_id": self.tenant_id,
            "verdict": self.verdict,
            "video_job_id": self.video_job_id,
        }
        return _canonical_json_bytes(payload)


class StoredModerationPreflight(BaseModel):
    """Persisted moderation preflight evaluation and signed receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_id: str
    tenant_id: str
    video_job_id: str
    verdict: ModerationVerdict
    guidelines: GuidelinesScanResult
    ymyl: YmylEnforcementResult
    substantiation: SubstantiationAuditResult
    coppa: CoppaAudienceClassification
    receipt: ModerationPreflightReceipt


def _normalize_signing_bytes(
    signing_material: bytes | str | None,
    signing_secret: bytes | str | None,
) -> bytes:
    chosen = signing_material if signing_material is not None else signing_secret
    if chosen is None:
        raise ModerationValidationError("HMAC signing material is required")
    raw = chosen.encode("utf-8") if isinstance(chosen, str) else bytes(chosen)
    if len(raw) < 16:
        raise ModerationValidationError("HMAC signing material must be at least 16 bytes")
    return raw


def verify_moderation_receipt(
    receipt: ModerationPreflightReceipt,
    signing_material: bytes | str | None = None,
    *,
    signing_secret: bytes | str | None = None,
) -> bool:
    """Verify ``ModerationPreflightReceipt`` HMAC-SHA256 signature (`422` on tamper)."""
    key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
    if not _HEX64_RE.fullmatch(receipt.script_sha256) or not _HEX64_RE.fullmatch(receipt.metadata_sha256):
        raise ModerationValidationError("Receipt script_sha256 or metadata_sha256 is malformed")
    expected = hmac.new(key_bytes, receipt.canonical_signing_bytes(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, receipt.signature_hex):
        raise ModerationValidationError("ModerationPreflightReceipt HMAC signature verification failed")
    return True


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
    expanded = Path(db_path).expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    current = Path(expanded.anchor)
    for part in expanded.parts[1:]:
        current = current / part
        if current.is_symlink() and not _is_allowed_platform_root_symlink(current):
            raise ModerationValidationError(f"Symlink path component prohibited: {current}")
    parent = expanded.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink() and not _is_allowed_platform_root_symlink(parent):
        raise ModerationValidationError(f"Symlink parent directory prohibited: {parent}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(expanded), flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EPERM, errno.EACCES}:
            raise ModerationValidationError(f"Refusing unsafe or symlinked SQLite file path: {expanded}") from exc
        raise
    else:
        os.close(fd)
    return expanded


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS moderation_preflight_records (
    record_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    video_job_id TEXT NOT NULL,
    idempotency_tag TEXT,
    bundle_fingerprint TEXT NOT NULL,
    verdict TEXT NOT NULL,
    guidelines_json TEXT NOT NULL,
    ymyl_json TEXT NOT NULL,
    substantiation_json TEXT NOT NULL,
    coppa_json TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    script_sha256 TEXT NOT NULL,
    metadata_sha256 TEXT NOT NULL,
    findings_digest TEXT NOT NULL,
    evaluated_at_utc TEXT NOT NULL,
    receipt_signature_hex TEXT NOT NULL,
    UNIQUE (tenant_id, idempotency_tag)
);

CREATE INDEX IF NOT EXISTS idx_moderation_preflight_tenant_job
    ON moderation_preflight_records (tenant_id, video_job_id, evaluated_at_utc DESC);
"""


def _synthesize_overall_verdict(
    *,
    guidelines: GuidelinesScanResult,
    ymyl: YmylEnforcementResult,
    substantiation: SubstantiationAuditResult,
    coppa: CoppaAudienceClassification,
) -> ModerationVerdict:
    if (
        guidelines.status == "BLOCK"
        or ymyl.verdict == "BLOCK"
        or substantiation.status == "BLOCK"
        or coppa.verdict == "BLOCK"
    ):
        return "BLOCK"
    if ymyl.verdict == "REQUIRE_REMEDIATION" or guidelines.status == "WARN" or substantiation.status == "WARN":
        return "REQUIRE_REMEDIATION"
    if ymyl.verdict == "ALLOW_WITH_DISCLAIMERS":
        return "ALLOW_WITH_DISCLAIMERS"
    return "ALLOW"


class ModerationPreflightStore:
    """Tenant-isolated SQLite WAL store for pre-publish compliance evaluations and receipts."""

    def __init__(
        self,
        db_path: Path | str,
        signing_material: bytes | str | None = None,
        *,
        signing_secret: bytes | str | None = None,
    ) -> None:
        self._db_path = _validate_safe_sqlite_path(db_path)
        self._key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    def __repr__(self) -> str:
        return f"ModerationPreflightStore(db_path={str(self._db_path)!r}, signing_key={_REDACTED_REPR})"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.is_symlink():
            raise ModerationValidationError(f"Refusing symlinked SQLite path: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @contextlib.contextmanager
    def _immediate_tx(self, conn: sqlite3.Connection) -> Iterator[None]:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def inspect_pragmas(self) -> dict[str, int | str]:
        """Inspect active SQLite WAL, busy_timeout, and foreign_keys pragmas."""
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        finally:
            conn.close()
        return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}

    def run_preflight(
        self,
        bundle: ModerationCandidateBundle,
        *,
        idempotency_tag: str | None = None,
    ) -> StoredModerationPreflight:
        """Execute full moderation preflight and atomically persist signed receipt."""
        clean_tenant = _validate_safe_id(bundle.tenant_id, field_name="tenant_id")
        clean_job = _validate_safe_id(bundle.video_job_id, field_name="video_job_id")
        clean_idem = (
            _validate_safe_id(idempotency_tag, field_name="idempotency_tag") if idempotency_tag is not None else None
        )
        bundle_fp = _canonical_json_sha256(bundle.model_dump(mode="json"))

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                if clean_idem is not None:
                    existing = conn.execute(
                        """
                        SELECT * FROM moderation_preflight_records
                        WHERE tenant_id = ? AND idempotency_tag = ?
                        """,
                        (clean_tenant, clean_idem),
                    ).fetchone()
                    if existing is not None:
                        if str(existing["bundle_fingerprint"]) != bundle_fp:
                            raise ModerationConflictError(
                                f"idempotency_tag '{clean_idem}' collided with mutated bundle"
                            )
                        return self._row_to_stored(existing)

                ymyl_res = enforce_ymyl_disclaimers(
                    narration_text=bundle.narration_text,
                    description=bundle.description,
                    title=bundle.title,
                    tags=bundle.tags,
                    auto_inject=bundle.auto_inject_ymyl_disclaimers,
                )
                effective_narration = ymyl_res.narration_text
                effective_description = ymyl_res.description

                guidelines_res = scan_community_guidelines(
                    title=bundle.title,
                    description=effective_description,
                    narration_text=effective_narration,
                    overlay_texts=bundle.overlay_texts,
                    tags=bundle.tags,
                )
                subst_res = audit_metadata_substantiation(
                    title=bundle.title,
                    thumbnail_text=bundle.thumbnail_text,
                    transcript_text=effective_narration,
                )
                coppa_res = classify_coppa_audience(
                    title=bundle.title,
                    description=effective_description,
                    transcript_text=effective_narration,
                    tags=bundle.tags,
                    self_declared_made_for_kids=bundle.self_declared_made_for_kids,
                    has_personalized_ads_or_cta=bundle.has_personalized_ads_or_cta,
                    strict=False,
                )

                verdict = _synthesize_overall_verdict(
                    guidelines=guidelines_res,
                    ymyl=ymyl_res,
                    substantiation=subst_res,
                    coppa=coppa_res,
                )

                script_sha = _canonical_json_sha256(
                    {
                        "narration_text": unicodedata.normalize("NFC", effective_narration),
                        "overlay_texts": [unicodedata.normalize("NFC", ov) for ov in bundle.overlay_texts],
                    }
                )
                metadata_sha = _canonical_json_sha256(
                    {
                        "description": unicodedata.normalize("NFC", effective_description),
                        "has_personalized_ads_or_cta": bundle.has_personalized_ads_or_cta,
                        "self_declared_made_for_kids": bundle.self_declared_made_for_kids,
                        "tags": [unicodedata.normalize("NFC", tg) for tg in bundle.tags],
                        "thumbnail_text": unicodedata.normalize("NFC", bundle.thumbnail_text),
                        "title": unicodedata.normalize("NFC", bundle.title),
                    }
                )

                g_json = json.dumps(guidelines_res.model_dump(mode="json"), sort_keys=True)
                y_json = json.dumps(ymyl_res.model_dump(mode="json"), sort_keys=True)
                s_json = json.dumps(subst_res.model_dump(mode="json"), sort_keys=True)
                c_json = json.dumps(coppa_res.model_dump(mode="json"), sort_keys=True)
                findings_digest = _canonical_json_sha256(
                    {
                        "coppa": c_json,
                        "guidelines": g_json,
                        "substantiation": s_json,
                        "ymyl": y_json,
                    }
                )

                record_id = f"modpf_{uuid.uuid4().hex}"
                receipt_id = f"modrcpt_{uuid.uuid4().hex}"
                now_utc = datetime.now(UTC).isoformat()

                unsigned = ModerationPreflightReceipt(
                    receipt_id=receipt_id,
                    record_id=record_id,
                    tenant_id=clean_tenant,
                    video_job_id=clean_job,
                    verdict=verdict,
                    script_sha256=script_sha,
                    metadata_sha256=metadata_sha,
                    findings_digest=findings_digest,
                    evaluated_at_utc=now_utc,
                    signature_hex="0" * 64,
                )
                sig = hmac.new(
                    self._key_bytes,
                    unsigned.canonical_signing_bytes(),
                    hashlib.sha256,
                ).hexdigest()
                receipt = unsigned.model_copy(update={"signature_hex": sig})

                conn.execute(
                    """
                    INSERT INTO moderation_preflight_records (
                        record_id, tenant_id, video_job_id, idempotency_tag,
                        bundle_fingerprint, verdict, guidelines_json, ymyl_json,
                        substantiation_json, coppa_json, receipt_id, script_sha256,
                        metadata_sha256, findings_digest, evaluated_at_utc,
                        receipt_signature_hex
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_id,
                        clean_tenant,
                        clean_job,
                        clean_idem,
                        bundle_fp,
                        verdict,
                        g_json,
                        y_json,
                        s_json,
                        c_json,
                        receipt.receipt_id,
                        receipt.script_sha256,
                        receipt.metadata_sha256,
                        receipt.findings_digest,
                        receipt.evaluated_at_utc,
                        receipt.signature_hex,
                    ),
                )

                return StoredModerationPreflight(
                    record_id=record_id,
                    tenant_id=clean_tenant,
                    video_job_id=clean_job,
                    verdict=verdict,
                    guidelines=guidelines_res,
                    ymyl=ymyl_res,
                    substantiation=subst_res,
                    coppa=coppa_res,
                    receipt=receipt,
                )
        finally:
            conn.close()

    def get_preflight_record(
        self,
        *,
        tenant_id: str,
        record_id: str,
    ) -> StoredModerationPreflight:
        """Fetch a tenant-scoped preflight record (`404` cross-tenant, `422` on tamper)."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_rec = _validate_safe_id(record_id, field_name="record_id")
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM moderation_preflight_records
                WHERE record_id = ? AND tenant_id = ?
                """,
                (clean_rec, clean_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ModerationNotFoundError(f"Moderation record '{clean_rec}' not found")
        return self._row_to_stored(row)

    def _row_to_stored(self, row: sqlite3.Row) -> StoredModerationPreflight:
        g_obj = GuidelinesScanResult.model_validate(json.loads(str(row["guidelines_json"])))
        y_obj = YmylEnforcementResult.model_validate(json.loads(str(row["ymyl_json"])))
        s_obj = SubstantiationAuditResult.model_validate(json.loads(str(row["substantiation_json"])))
        c_obj = CoppaAudienceClassification.model_validate(json.loads(str(row["coppa_json"])))

        recomputed_digest = _canonical_json_sha256(
            {
                "coppa": json.dumps(c_obj.model_dump(mode="json"), sort_keys=True),
                "guidelines": json.dumps(g_obj.model_dump(mode="json"), sort_keys=True),
                "substantiation": json.dumps(s_obj.model_dump(mode="json"), sort_keys=True),
                "ymyl": json.dumps(y_obj.model_dump(mode="json"), sort_keys=True),
            }
        )
        if recomputed_digest != str(row["findings_digest"]):
            raise ModerationValidationError("Stored moderation findings digest mismatch")

        receipt = ModerationPreflightReceipt(
            receipt_id=str(row["receipt_id"]),
            record_id=str(row["record_id"]),
            tenant_id=str(row["tenant_id"]),
            video_job_id=str(row["video_job_id"]),
            verdict=row["verdict"],
            script_sha256=str(row["script_sha256"]),
            metadata_sha256=str(row["metadata_sha256"]),
            findings_digest=str(row["findings_digest"]),
            evaluated_at_utc=str(row["evaluated_at_utc"]),
            signature_hex=str(row["receipt_signature_hex"]),
        )
        verify_moderation_receipt(receipt, signing_material=self._key_bytes)

        return StoredModerationPreflight(
            record_id=receipt.record_id,
            tenant_id=receipt.tenant_id,
            video_job_id=receipt.video_job_id,
            verdict=receipt.verdict,
            guidelines=g_obj,
            ymyl=y_obj,
            substantiation=s_obj,
            coppa=c_obj,
            receipt=receipt,
        )


__all__ = [
    "CoppaAudienceClassification",
    "CoppaSignal",
    "GuidelineFinding",
    "GuidelinesScanResult",
    "GuidelinesStatus",
    "ModerationCandidateBundle",
    "ModerationConflictError",
    "ModerationNotFoundError",
    "ModerationPreflightError",
    "ModerationPreflightReceipt",
    "ModerationPreflightStore",
    "ModerationSeverity",
    "ModerationValidationError",
    "ModerationVerdict",
    "StoredModerationPreflight",
    "SubstantiationAuditResult",
    "SubstantiationFinding",
    "YmylDomain",
    "YmylEnforcementResult",
    "YmylVerdict",
    "audit_metadata_substantiation",
    "classify_coppa_audience",
    "enforce_ymyl_disclaimers",
    "scan_community_guidelines",
    "verify_moderation_receipt",
]
