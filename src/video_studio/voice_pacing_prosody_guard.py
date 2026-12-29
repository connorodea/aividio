"""Narration TTS pronunciation lexicon, spoken-form normalizer, and safe SSML compiler.

Eliminates robotic TTS mispronunciations and prosody slurring before paid voice
synthesis by:
1. Expanding currencies, magnitudes, years vs quantities, ordinals, Roman numerals,
   multipliers, percentages, and technical initialisms (`normalize_script_for_tts`).
2. Applying tenant-scoped brand/proper-noun spoken aliases and validated Unicode IPA
   phonemes (`apply_pronunciation_lexicon`).
3. Splitting narration into physiological breath groups (`<= 18` words, `<= 220` chars)
   with calibrated `<break>` pauses and injection-safe W3C SSML (`split_breath_groups`,
   `compile_safe_ssml`).
4. Estimating syllable-and-pause spoken duration before TTS spend and persisting signed
   `ProsodyPlanReceipt` records in SQLite WAL (`ProsodyLexiconStore`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import unicodedata
from contextlib import closing
from pathlib import Path
from typing import Literal
from uuid import uuid4
from xml.sax.saxutils import escape as _sax_escape

from pydantic import BaseModel, ConfigDict, Field, model_validator

PauseReason = Literal[
    "comma",
    "em_dash_reveal",
    "sentence_stop",
    "cliffhanger_beat",
    "breath_subclause",
]

PAUSE_BREAK_MS: dict[PauseReason, int] = {
    "comma": 180,
    "breath_subclause": 180,
    "em_dash_reveal": 320,
    "sentence_stop": 420,
    "cliffhanger_beat": 650,
}

MAX_BREATH_WORDS_DEFAULT: int = 18
MAX_BREATH_CHARS_DEFAULT: int = 220
MAX_SSML_BREAK_MS: int = 1500
DEFAULT_SYLLABLES_PER_SEC: float = 4.2

_ONES: tuple[str, ...] = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)

_TENS: tuple[str, ...] = (
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
)

_ORDINAL_EXACT: dict[str, str] = {
    "one": "first",
    "two": "second",
    "three": "third",
    "four": "fourth",
    "five": "fifth",
    "six": "sixth",
    "seven": "seventh",
    "eight": "eighth",
    "nine": "ninth",
    "twelve": "twelfth",
}

_ROMAN_VALUES: dict[str, int] = {
    "I": 1,
    "II": 2,
    "III": 3,
    "IV": 4,
    "V": 5,
    "VI": 6,
    "VII": 7,
    "VIII": 8,
    "IX": 9,
    "X": 10,
    "XI": 11,
    "XII": 12,
    "XIII": 13,
    "XIV": 14,
    "XV": 15,
    "XVI": 16,
    "XVII": 17,
    "XVIII": 18,
    "XIX": 19,
    "XX": 20,
}

_CURRENCY_META: dict[str, tuple[str, str]] = {
    "$": ("dollar", "dollars"),
    "€": ("euro", "euros"),
    "£": ("pound", "pounds"),
}

_SCALE_WORDS: dict[str, str] = {
    "t": "trillion",
    "tn": "trillion",
    "trillion": "trillion",
    "b": "billion",
    "bn": "billion",
    "billion": "billion",
    "m": "million",
    "mn": "million",
    "million": "million",
    "k": "thousand",
    "thousand": "thousand",
}

_TECH_ACRONYMS: dict[str, str] = {
    "SaaS": "sass",
    "APIs": "A P Is",
    "API": "A P I",
    "SQL": "S Q L",
    "GPUs": "G P Us",
    "GPU": "G P U",
    "CPUs": "C P Us",
    "CPU": "C P U",
    "LLMs": "L L Ms",
    "LLM": "L L M",
    "TTS": "T T S",
    "SSML": "S S M L",
    "URLs": "U R Ls",
    "URL": "U R L",
    "HTTPS": "H T T P S",
}

_COUNT_NOUNS_AFTER_YEAR: frozenset[str] = frozenset(
    {
        "users",
        "people",
        "dollars",
        "euros",
        "pounds",
        "items",
        "miles",
        "meters",
        "kilometers",
        "seconds",
        "minutes",
        "hours",
        "days",
        "weeks",
        "months",
        "frames",
        "pixels",
        "bytes",
        "watts",
        "workers",
        "videos",
        "subscribers",
        "views",
        "rows",
        "requests",
    }
)

_SOFT_SPLIT_CONJUNCTIONS: frozenset[str] = frozenset(
    {
        "and",
        "but",
        "or",
        "while",
        "without",
        "through",
        "across",
        "under",
        "into",
        "where",
        "when",
        "before",
        "after",
    }
)

_XML_SMUGGLE_RE = re.compile(r"<!DOCTYPE|<!ENTITY|[<>]", re.IGNORECASE)
_RATE_ATTR_RE = re.compile(r"^(?:\d{2,3}%|x-slow|slow|medium|fast|x-fast)$")
_PITCH_ATTR_RE = re.compile(r"^(?:[+-]\d+(?:\.\d+)?(?:st|%|Hz)|x-low|low|medium|high|x-high|default)$")

_CURRENCY_RE = re.compile(
    r"([$€£])\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(?:\s*(trillion|billion|million|thousand|tn|bn|mn|T|B|M|K)\b)?"
)
_MULTIPLIER_RE = re.compile(r"\b(\d+(?:\.\d+)?)x\b")
_PERCENT_RE = re.compile(r"(?<![\w$€£])(\d+(?:\.\d+)?)%")
_ORDINAL_NUM_RE = re.compile(r"\b(\d+)(st|nd|rd|th)\b", re.IGNORECASE)

_STRUCTURAL_ROMAN_RE = re.compile(
    r"\b(World\s+War|Part|Chapter|Act|Scene|Volume|Phase|Stage|Apollo|Saturn)\s+"
    r"(XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|X|IX|VIII|VII|VI|V|IV|III|II|I)\b"
)

_TITLED_MONARCH_ROMAN_RE = re.compile(
    r"\b((?:King|Queen|Pope|Emperor|Empress|Tsar)\s+[A-Z][a-z]+)\s+"
    r"(XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|X|IX|VIII|VII|VI|V|IV|III|II|I)\b"
)

_NAMED_MONARCH_ROMAN_RE = re.compile(
    r"\b(Henry|Elizabeth|Charles|Louis|George|Edward|Richard|Philip|William|James|Napoleon|Peter|Ivan)\s+"
    r"(XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|X|IX|VIII|VII|VI|V|IV|III|II)\b"
)

_COMMA_NUMBER_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+)(?:\.(\d+))?\b")
_DECIMAL_NUMBER_RE = re.compile(r"\b(\d+)\.(\d+)\b")
_FOUR_DIGIT_RE = re.compile(r"\b(1[1-9]\d{2}|20\d{2})\b(?:\s+([A-Za-z]+))?")
_PLAIN_INT_RE = re.compile(r"\b(\d+)\b")

_TECH_ACRONYM_RE = re.compile(r"\b(" + "|".join(sorted(_TECH_ACRONYMS.keys(), key=len, reverse=True)) + r")\b")

_PUNCT_CLAUSE_RE = re.compile(r"(\.\.\.|…|\s+—\s*|—|\s+--\s+|[,;:]|[.!?]+)(?=\s+|$)")


class ProsodyError(Exception):
    """Base typed error for TTS pronunciation and SSML prosody operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ProsodyValidationError(ProsodyError):
    """Raised on invalid IPA codepoints, XML/SSML injection, or receipt tamper (HTTP 422)."""

    status_code: int = 422


class ProsodyIdempotencyConflictError(ProsodyError):
    """Raised when an idempotency key is reused with mismatched prosody payload (HTTP 409)."""

    status_code: int = 409


class ProsodyNotFoundError(ProsodyError):
    """Raised when a prosody plan or lexicon does not exist for the tenant (HTTP 404)."""

    status_code: int = 404


def _ensure_no_xml_or_control_chars(text: str, field_name: str) -> None:
    if _XML_SMUGGLE_RE.search(text):
        raise ProsodyValidationError(f"{field_name} contains forbidden raw XML/SSML tag or DOCTYPE/ENTITY characters.")
    for ch in text:
        if ch in ("\n", "\r", "\t"):
            continue
        if unicodedata.category(ch).startswith("C"):
            raise ProsodyValidationError(f"{field_name} contains forbidden control character U+{ord(ch):04X}.")


def _is_allowed_ipa_char(ch: str) -> bool:
    if ch in " ˈˌːˑ.‿-":
        return True
    cp = ord(ch)
    if 0x0061 <= cp <= 0x007A or 0x0041 <= cp <= 0x005A:
        return True
    if 0x00C0 <= cp <= 0x02AF:  # Latin Extended + IPA Extensions
        return True
    if 0x02B0 <= cp <= 0x036F:  # Spacing Modifier Letters + Combining Diacritics
        return True
    if 0x1D00 <= cp <= 0x1DBF:  # Phonetic Extensions
        return True
    return cp in (0x03B2, 0x03B8, 0x03B4, 0x03C7)  # β, θ, δ, χ


def _escape_ssml(value: str) -> str:
    return _sax_escape(value, {'"': "&quot;", "'": "&apos;"})


def _int_to_words(n: int) -> str:
    if n < 0:
        return "minus " + _int_to_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, rem = divmod(n, 10)
        return _TENS[tens] if rem == 0 else f"{_TENS[tens]}-{_ONES[rem]}"
    if n < 1000:
        hundreds, rem = divmod(n, 100)
        prefix = f"{_ONES[hundreds]} hundred"
        return prefix if rem == 0 else f"{prefix} {_int_to_words(rem)}"

    scales = (
        (1_000_000_000_000, "trillion"),
        (1_000_000_000, "billion"),
        (1_000_000, "million"),
        (1_000, "thousand"),
    )
    for scale_val, scale_name in scales:
        if n >= scale_val:
            head, rem = divmod(n, scale_val)
            prefix = f"{_int_to_words(head)} {scale_name}"
            return prefix if rem == 0 else f"{prefix} {_int_to_words(rem)}"
    return str(n)


def _int_to_ordinal_words(n: int) -> str:
    cardinal = _int_to_words(n)
    sep = "-" if "-" in cardinal.split()[-1] else " "
    if sep == "-":
        head_parts = cardinal.split()
        last_compound = head_parts[-1]
        prefix_ten, last_word = last_compound.rsplit("-", 1)
        ord_last = _word_to_ordinal(last_word)
        head_parts[-1] = f"{prefix_ten}-{ord_last}"
        return " ".join(head_parts)

    parts = cardinal.split()
    parts[-1] = _word_to_ordinal(parts[-1])
    return " ".join(parts)


def _word_to_ordinal(word: str) -> str:
    if word in _ORDINAL_EXACT:
        return _ORDINAL_EXACT[word]
    if word.endswith("y"):
        return word[:-1] + "ieth"
    return word + "th"


def _decimal_to_words(int_str: str, frac_str: str | None) -> str:
    clean_int = int(int_str.replace(",", ""))
    int_words = _int_to_words(clean_int)
    if not frac_str:
        return int_words
    frac_digits = " ".join(_ONES[int(ch)] for ch in frac_str)
    return f"{int_words} point {frac_digits}"


def _year_to_words(year: int) -> str:
    if year == 2000:
        return "two thousand"
    if 2001 <= year <= 2009:
        return f"two thousand {_ONES[year - 2000]}"
    century, rem = divmod(year, 100)
    century_words = _int_to_words(century)
    if rem == 0:
        return f"{century_words} hundred"
    if rem < 10:
        return f"{century_words} oh {_ONES[rem]}"
    return f"{century_words} {_int_to_words(rem)}"


def normalize_script_for_tts(text: str) -> str:
    """Expand numbers, currencies, years, Roman numerals, ratios, and acronyms into spoken form."""
    _ensure_no_xml_or_control_chars(text, "script_text")
    out = text

    # 1. Currencies & magnitudes ("$4.25B" -> "four point two five billion dollars")
    def _repl_currency(m: re.Match[str]) -> str:
        sym = m.group(1)
        int_part = m.group(2)
        frac_part = m.group(3)
        scale_raw = m.group(4)
        num_spoken = _decimal_to_words(int_part, frac_part)
        singular, plural = _CURRENCY_META[sym]
        if scale_raw:
            scale_spoken = _SCALE_WORDS[scale_raw.lower()]
            return f"{num_spoken} {scale_spoken} {plural}"
        is_exact_one = int(int_part.replace(",", "")) == 1 and not frac_part
        return f"{num_spoken} {singular if is_exact_one else plural}"

    out = _CURRENCY_RE.sub(_repl_currency, out)

    # 2. Multipliers ("3.5x" -> "three point five times") & percentages ("99.9%" -> "... percent")
    def _repl_mult(m: re.Match[str]) -> str:
        raw = m.group(1)
        parts = raw.split(".", 1)
        spoken = _decimal_to_words(parts[0], parts[1] if len(parts) == 2 else None)
        return f"{spoken} times"

    out = _MULTIPLIER_RE.sub(_repl_mult, out)

    def _repl_pct(m: re.Match[str]) -> str:
        raw = m.group(1)
        parts = raw.split(".", 1)
        spoken = _decimal_to_words(parts[0], parts[1] if len(parts) == 2 else None)
        return f"{spoken} percent"

    out = _PERCENT_RE.sub(_repl_pct, out)

    # 3. Numeric ordinals ("1st" -> "first", "21st" -> "twenty-first")
    out = _ORDINAL_NUM_RE.sub(lambda m: _int_to_ordinal_words(int(m.group(1))), out)

    # 4. Roman numerals: structural ("World War II" -> "World War Two") & monarchs ("Henry VIII" -> "Henry the Eighth")
    def _repl_structural_roman(m: re.Match[str]) -> str:
        noun = m.group(1)
        val = _ROMAN_VALUES[m.group(2)]
        cardinal_cap = _int_to_words(val).title()
        return f"{noun} {cardinal_cap}"

    out = _STRUCTURAL_ROMAN_RE.sub(_repl_structural_roman, out)

    def _repl_monarch_roman(m: re.Match[str]) -> str:
        name = m.group(1)
        val = _ROMAN_VALUES[m.group(2)]
        ordinal_cap = _int_to_ordinal_words(val).title()
        return f"{name} the {ordinal_cap}"

    out = _TITLED_MONARCH_ROMAN_RE.sub(_repl_monarch_roman, out)
    out = _NAMED_MONARCH_ROMAN_RE.sub(_repl_monarch_roman, out)

    # 5. Comma-formatted cardinal numbers ("1,984 users" -> "one thousand nine hundred eighty-four users")
    out = _COMMA_NUMBER_RE.sub(lambda m: _decimal_to_words(m.group(1), m.group(2)), out)

    # 6. Remaining decimals ("3.14" -> "three point one four")
    out = _DECIMAL_NUMBER_RE.sub(lambda m: _decimal_to_words(m.group(1), m.group(2)), out)

    # 7. Four-digit years vs quantities ("In 1984" -> "In nineteen eighty-four", "2006" -> "two thousand six")
    def _repl_four_digit(m: re.Match[str]) -> str:
        num = int(m.group(1))
        next_word = m.group(2)
        if next_word is not None and next_word.lower() in _COUNT_NOUNS_AFTER_YEAR:
            return f"{_int_to_words(num)} {next_word}"
        spoken_year = _year_to_words(num)
        return f"{spoken_year} {next_word}" if next_word is not None else spoken_year

    out = _FOUR_DIGIT_RE.sub(_repl_four_digit, out)

    # 8. Remaining plain integers
    out = _PLAIN_INT_RE.sub(lambda m: _int_to_words(int(m.group(1))), out)

    # 9. Technical initialisms & acronyms
    out = _TECH_ACRONYM_RE.sub(lambda m: _TECH_ACRONYMS[m.group(1)], out)
    return out


class ProsodySigningKey:
    """HMAC-SHA256 signing key container with redacted `repr` and `str` representations."""

    __slots__ = ("_key_id", "_raw_bytes")

    def __init__(self, *, key_id: str, raw_bytes: bytes) -> None:
        clean_id = key_id.strip()
        if not clean_id:
            raise ProsodyValidationError("key_id must be non-empty.")
        if len(raw_bytes) < 16:
            raise ProsodyValidationError("Signing key material must be at least 16 bytes.")
        self._key_id = clean_id
        self._raw_bytes = bytes(raw_bytes)

    @classmethod
    def from_raw_bytes(cls, *, key_id: str, raw_key: bytes) -> ProsodySigningKey:
        return cls(key_id=key_id, raw_bytes=raw_key)

    @property
    def key_id(self) -> str:
        return self._key_id

    def sign_bytes(self, payload: bytes) -> str:
        return hmac.new(self._raw_bytes, payload, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return f"ProsodySigningKey(key_id={self._key_id!r}, material='***REDACTED***')"

    def __str__(self) -> str:
        return f"ProsodySigningKey(key_id={self._key_id}, material=***REDACTED***)"


class PronunciationLexiconEntry(BaseModel):
    """Single tenant custom brand or proper-noun pronunciation rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    surface_term: str = Field(min_length=1, max_length=120)
    case_sensitive: bool = True
    spoken_alias: str | None = Field(default=None, max_length=200)
    ipa_phoneme: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _validate_entry(self) -> PronunciationLexiconEntry:
        clean_surface = self.surface_term.strip()
        if not clean_surface:
            raise ProsodyValidationError("surface_term must be non-empty.")
        _ensure_no_xml_or_control_chars(clean_surface, "surface_term")

        has_alias = self.spoken_alias is not None and bool(self.spoken_alias.strip())
        has_ipa = self.ipa_phoneme is not None and bool(self.ipa_phoneme.strip())
        if not has_alias and not has_ipa:
            raise ProsodyValidationError("Lexicon entry requires either spoken_alias or ipa_phoneme.")

        if self.spoken_alias is not None:
            _ensure_no_xml_or_control_chars(self.spoken_alias, "spoken_alias")

        if self.ipa_phoneme is not None:
            _ensure_no_xml_or_control_chars(self.ipa_phoneme, "ipa_phoneme")
            for ch in self.ipa_phoneme:
                if ch in ('"', "'", "&") or not _is_allowed_ipa_char(ch):
                    raise ProsodyValidationError(
                        f"Disallowed non-IPA or unsafe character '{ch}' (U+{ord(ch):04X}) in ipa_phoneme."
                    )
        return self


class TenantPronunciationLexicon(BaseModel):
    """Tenant-scoped collection of custom pronunciation overrides."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, max_length=128)
    lexicon_id: str = Field(min_length=1, max_length=128)
    entries: tuple[PronunciationLexiconEntry, ...] = ()

    @model_validator(mode="after")
    def _reject_conflicting_duplicates(self) -> TenantPronunciationLexicon:
        exact_seen: set[str] = set()
        lower_insensitive_seen: set[str] = set()
        all_lowers: set[str] = set()

        for entry in self.entries:
            term = entry.surface_term.strip()
            low = term.lower()
            if not entry.case_sensitive:
                if low in all_lowers:
                    raise ProsodyValidationError(
                        f"Conflicting duplicate lexicon key for case-insensitive term '{term}'."
                    )
                lower_insensitive_seen.add(low)
            else:
                if term in exact_seen or low in lower_insensitive_seen:
                    raise ProsodyValidationError(f"Conflicting duplicate lexicon key for term '{term}'.")
                exact_seen.add(term)
            all_lowers.add(low)
        return self


class IpaSpanBinding(BaseModel):
    """Matched IPA phoneme span recorded during lexicon application."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    surface_term: str
    ipa_phoneme: str


class AppliedLexiconResult(BaseModel):
    """Spoken text after alias substitution plus structured IPA bindings for SSML."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spoken_text: str
    ipa_bindings: tuple[IpaSpanBinding, ...] = ()


def apply_pronunciation_lexicon(
    text: str,
    lexicon: TenantPronunciationLexicon,
) -> AppliedLexiconResult:
    """Apply tenant spoken aliases and collect IPA phoneme bindings safely."""
    _ensure_no_xml_or_control_chars(text, "input_text")
    out = text
    bindings: list[IpaSpanBinding] = []

    # Apply longest surface terms first to avoid partial prefix shadowing
    ordered = sorted(lexicon.entries, key=lambda e: len(e.surface_term), reverse=True)
    for entry in ordered:
        flags = 0 if entry.case_sensitive else re.IGNORECASE
        pattern = re.compile(rf"(?<!\w){re.escape(entry.surface_term.strip())}(?!\w)", flags)
        if entry.spoken_alias is not None and entry.spoken_alias.strip():
            out = pattern.sub(entry.spoken_alias.strip(), out)
        elif entry.ipa_phoneme is not None and entry.ipa_phoneme.strip():
            for match in pattern.finditer(out):
                bindings.append(
                    IpaSpanBinding(
                        surface_term=match.group(0),
                        ipa_phoneme=entry.ipa_phoneme.strip(),
                    )
                )

    return AppliedLexiconResult(
        spoken_text=out,
        ipa_bindings=tuple(bindings),
    )


class BreathGroupChunk(BaseModel):
    """Single physiological breath group (`<= 18` words, `<= 220` chars) with calibrated break."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    chunk_index: int = Field(ge=0)
    spoken_text: str = Field(min_length=1, max_length=MAX_BREATH_CHARS_DEFAULT)
    word_count: int = Field(ge=1, le=MAX_BREATH_WORDS_DEFAULT)
    pause_reason: PauseReason
    break_after_ms: int = Field(ge=0, le=MAX_SSML_BREAK_MS)


def _classify_delimiter_pause(delim: str) -> PauseReason:
    stripped = delim.strip()
    if stripped in ("...", "…"):
        return "cliffhanger_beat"
    if stripped in ("—", "--"):
        return "em_dash_reveal"
    if stripped in (",", ";", ":"):
        return "comma"
    return "sentence_stop"


def _subsplit_long_clause(
    clause_text: str,
    final_reason: PauseReason,
    *,
    max_words: int,
    max_chars: int,
) -> list[tuple[str, PauseReason]]:
    words = clause_text.split()
    if not words:
        return []

    pieces: list[tuple[str, PauseReason]] = []
    idx = 0
    total = len(words)

    while idx < total:
        # Greedily determine max words fitting both max_words and max_chars
        end = idx
        char_len = 0
        while end < total and (end - idx) < max_words:
            cand_w = words[end]
            next_len = len(cand_w) if end == idx else char_len + 1 + len(cand_w)
            if next_len > max_chars and end > idx:
                break
            char_len = next_len
            end += 1

        if end >= total:
            pieces.append((" ".join(words[idx:total]), final_reason))
            break

        # Prefer breaking right before a soft conjunction in the back half of the window
        best_split = end
        half_point = idx + max(2, (end - idx) // 2)
        for probe in range(end - 1, half_point - 1, -1):
            if words[probe].lower() in _SOFT_SPLIT_CONJUNCTIONS:
                best_split = probe
                break

        pieces.append((" ".join(words[idx:best_split]), "breath_subclause"))
        idx = best_split

    return pieces


def split_breath_groups(
    text: str,
    *,
    max_words: int = MAX_BREATH_WORDS_DEFAULT,
    max_chars: int = MAX_BREATH_CHARS_DEFAULT,
) -> list[BreathGroupChunk]:
    """Split narration text into natural breath-group chunks (`<= 18` words, `<= 220` chars)."""
    _ensure_no_xml_or_control_chars(text, "narration_text")
    if max_words < 2 or max_words > MAX_BREATH_WORDS_DEFAULT:
        raise ProsodyValidationError(f"max_words must lie in [2, {MAX_BREATH_WORDS_DEFAULT}].")
    if max_chars < 20 or max_chars > MAX_BREATH_CHARS_DEFAULT:
        raise ProsodyValidationError(f"max_chars must lie in [20, {MAX_BREATH_CHARS_DEFAULT}].")

    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        raise ProsodyValidationError("Narration text must contain at least one spoken word.")

    raw_clauses: list[tuple[str, PauseReason]] = []
    cursor = 0
    for match in _PUNCT_CLAUSE_RE.finditer(cleaned):
        segment = cleaned[cursor : match.start()].strip()
        reason = _classify_delimiter_pause(match.group(1))
        if segment:
            raw_clauses.append((segment, reason))
        cursor = match.end()

    tail = cleaned[cursor:].strip()
    if tail:
        raw_clauses.append((tail, "sentence_stop"))

    chunks: list[BreathGroupChunk] = []
    chunk_idx = 0
    for clause_str, pause_reason in raw_clauses:
        for sub_text, sub_reason in _subsplit_long_clause(
            clause_str,
            pause_reason,
            max_words=max_words,
            max_chars=max_chars,
        ):
            w_cnt = len(sub_text.split())
            if w_cnt == 0:
                continue
            if len(sub_text) > max_chars:
                raise ProsodyValidationError("Token length exceeds maximum breath-group character limit.")
            pause_ms = min(MAX_SSML_BREAK_MS, max(0, PAUSE_BREAK_MS[sub_reason]))
            chunks.append(
                BreathGroupChunk(
                    chunk_index=chunk_idx,
                    spoken_text=sub_text,
                    word_count=w_cnt,
                    pause_reason=sub_reason,
                    break_after_ms=pause_ms,
                )
            )
            chunk_idx += 1

    return chunks


class CompiledSsmlDocument(BaseModel):
    """Validated, XML-escaped W3C `<speak>` SSML document ready for TTS synthesis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ssml_xml: str
    rate: str
    pitch: str
    chunks: tuple[BreathGroupChunk, ...]


def _render_chunk_with_ipa(
    chunk_text: str,
    ipa_entries: list[PronunciationLexiconEntry],
) -> str:
    if not ipa_entries:
        return _escape_ssml(chunk_text)

    ordered = sorted(ipa_entries, key=lambda e: len(e.surface_term), reverse=True)
    # Locate non-overlapping IPA matches in chunk_text
    matches: list[tuple[int, int, str, str]] = []
    for entry in ordered:
        if entry.ipa_phoneme is None:
            continue
        flags = 0 if entry.case_sensitive else re.IGNORECASE
        pat = re.compile(rf"(?<!\w){re.escape(entry.surface_term.strip())}(?!\w)", flags)
        for m in pat.finditer(chunk_text):
            s_i, e_i = m.start(), m.end()
            if any(s_i < e_b and s_b < e_i for s_b, e_b, _, _ in matches):
                continue
            matches.append((s_i, e_i, m.group(0), entry.ipa_phoneme.strip()))

    if not matches:
        return _escape_ssml(chunk_text)

    matches.sort(key=lambda it: it[0])
    parts: list[str] = []
    pos = 0
    for s_i, e_i, surface, ipa_val in matches:
        if s_i > pos:
            parts.append(_escape_ssml(chunk_text[pos:s_i]))
        parts.append(f'<phoneme alphabet="ipa" ph="{_escape_ssml(ipa_val)}">{_escape_ssml(surface)}</phoneme>')
        pos = e_i
    if pos < len(chunk_text):
        parts.append(_escape_ssml(chunk_text[pos:]))
    return "".join(parts)


def compile_safe_ssml(
    text_or_chunks: str | list[BreathGroupChunk] | tuple[BreathGroupChunk, ...],
    *,
    rate: str = "100%",
    pitch: str = "+0st",
    lexicon: TenantPronunciationLexicon | None = None,
) -> CompiledSsmlDocument:
    """Compile breath-group chunks or text into strictly escaped W3C `<speak>` SSML."""
    clean_rate = rate.strip()
    clean_pitch = pitch.strip()
    if not _RATE_ATTR_RE.match(clean_rate):
        raise ProsodyValidationError(f"Invalid SSML prosody rate attribute: {rate!r}.")
    if not _PITCH_ATTR_RE.match(clean_pitch):
        raise ProsodyValidationError(f"Invalid SSML prosody pitch attribute: {pitch!r}.")

    ipa_entries: list[PronunciationLexiconEntry] = []
    if lexicon is not None:
        ipa_entries = [
            e for e in lexicon.entries if (e.spoken_alias is None or not e.spoken_alias.strip()) and e.ipa_phoneme
        ]

    if isinstance(text_or_chunks, str):
        _ensure_no_xml_or_control_chars(text_or_chunks, "ssml_input_text")
        working_text = text_or_chunks
        if lexicon is not None:
            working_text = apply_pronunciation_lexicon(working_text, lexicon).spoken_text
        chunks = tuple(split_breath_groups(working_text))
    else:
        for ch_item in text_or_chunks:
            _ensure_no_xml_or_control_chars(ch_item.spoken_text, "chunk.spoken_text")
        chunks = tuple(text_or_chunks)

    if not chunks:
        raise ProsodyValidationError("Cannot compile empty breath-group chunk list into SSML.")

    rendered_segments: list[str] = []
    for chunk in chunks:
        safe_body = _render_chunk_with_ipa(chunk.spoken_text, ipa_entries)
        clamped_ms = min(MAX_SSML_BREAK_MS, max(0, chunk.break_after_ms))
        rendered_segments.append(f'{safe_body}<break time="{clamped_ms}ms"/>')

    escaped_rate = _escape_ssml(clean_rate)
    escaped_pitch = _escape_ssml(clean_pitch)
    inner = " ".join(rendered_segments)
    ssml_xml = f'<speak><prosody rate="{escaped_rate}" pitch="{escaped_pitch}">{inner}</prosody></speak>'

    return CompiledSsmlDocument(
        ssml_xml=ssml_xml,
        rate=clean_rate,
        pitch=clean_pitch,
        chunks=chunks,
    )


class SpokenDurationEstimate(BaseModel):
    """Pre-synthesis spoken duration and scene budget overrun estimate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total_words: int = Field(ge=0)
    total_syllables: int = Field(ge=0)
    total_pause_ms: int = Field(ge=0)
    syllables_per_sec: float = Field(gt=0.0)
    estimated_spoken_duration_s: float = Field(ge=0.0)
    effective_wpm: float = Field(ge=0.0)
    target_scene_duration_s: float | None = None
    exceeds_scene_budget: bool = False
    overrun_seconds: float = 0.0


def _count_word_syllables(word: str) -> int:
    alpha = re.sub(r"[^a-z]", "", word.lower())
    if not alpha:
        return 0
    if len(alpha) <= 3:
        return 1
    groups = re.findall(r"[aeiouy]+", alpha)
    count = len(groups)
    if alpha.endswith("e") and not alpha.endswith("le") and count > 1:
        count -= 1
    return max(1, count)


def estimate_spoken_duration(
    chunks: list[BreathGroupChunk] | tuple[BreathGroupChunk, ...],
    *,
    syllables_per_sec: float = DEFAULT_SYLLABLES_PER_SEC,
    target_scene_duration_s: float | None = None,
) -> SpokenDurationEstimate:
    """Compute `speech_syllables / syllables_per_sec + sum(break_ms) / 1000` before TTS spend."""
    if syllables_per_sec <= 0.0:
        raise ProsodyValidationError("syllables_per_sec must be > 0.")
    if target_scene_duration_s is not None and target_scene_duration_s <= 0.0:
        raise ProsodyValidationError("target_scene_duration_s must be > 0 when specified.")

    total_words = 0
    total_syllables = 0
    total_pause_ms = 0

    for chunk in chunks:
        for token in chunk.spoken_text.split():
            syl = _count_word_syllables(token)
            if syl > 0:
                total_words += 1
                total_syllables += syl
        total_pause_ms += chunk.break_after_ms

    duration_s = (total_syllables / syllables_per_sec) + (total_pause_ms / 1000.0)
    wpm = (total_words / (duration_s / 60.0)) if duration_s > 0.0 else 0.0

    overrun_s = 0.0
    exceeds = False
    if target_scene_duration_s is not None and duration_s > target_scene_duration_s:
        exceeds = True
        overrun_s = round(duration_s - target_scene_duration_s, 4)

    return SpokenDurationEstimate(
        total_words=total_words,
        total_syllables=total_syllables,
        total_pause_ms=total_pause_ms,
        syllables_per_sec=syllables_per_sec,
        estimated_spoken_duration_s=round(duration_s, 6),
        effective_wpm=round(wpm, 2),
        target_scene_duration_s=target_scene_duration_s,
        exceeds_scene_budget=exceeds,
        overrun_seconds=overrun_s,
    )


class ProsodyPlanReceipt(BaseModel):
    """HMAC-SHA256 signed receipt binding normalized SSML and spoken duration estimate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    scene_id: str
    ssml_sha256: str = Field(min_length=64, max_length=64)
    estimated_spoken_duration_s: float = Field(ge=0.0)
    exceeds_scene_budget: bool
    issued_at_epoch_s: int = Field(ge=0)
    key_id: str
    signature_hex: str = Field(min_length=64, max_length=64)


class StoredProsodyPlan(BaseModel):
    """Persisted tenant prosody plan record returned by `ProsodyLexiconStore`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str
    tenant_id: str
    scene_id: str
    idempotency_key: str
    payload_sha256: str
    ssml_doc: CompiledSsmlDocument
    duration_estimate: SpokenDurationEstimate
    receipt: ProsodyPlanReceipt | None = None


def _receipt_canonical_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    scene_id: str,
    ssml_sha256: str,
    estimated_spoken_duration_s: float,
    exceeds_scene_budget: bool,
    issued_at_epoch_s: int,
    key_id: str,
) -> bytes:
    payload = {
        "estimated_spoken_duration_s": round(estimated_spoken_duration_s, 6),
        "exceeds_scene_budget": exceeds_scene_budget,
        "issued_at_epoch_s": issued_at_epoch_s,
        "key_id": key_id,
        "receipt_id": receipt_id,
        "scene_id": scene_id,
        "ssml_sha256": ssml_sha256,
        "tenant_id": tenant_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_prosody_plan_receipt(
    *,
    tenant_id: str,
    scene_id: str,
    ssml_doc: CompiledSsmlDocument,
    duration_estimate: SpokenDurationEstimate,
    issued_at_epoch_s: int,
    signing_key: ProsodySigningKey,
    receipt_id: str | None = None,
) -> ProsodyPlanReceipt:
    """Issue an HMAC-SHA256 `ProsodyPlanReceipt` over compiled SSML and spoken duration."""
    clean_tenant = tenant_id.strip()
    clean_scene = scene_id.strip()
    if not clean_tenant or not clean_scene:
        raise ProsodyValidationError("tenant_id and scene_id must be non-empty.")
    if issued_at_epoch_s < 0:
        raise ProsodyValidationError("issued_at_epoch_s must be >= 0.")

    rid = receipt_id or f"ppr_{uuid4().hex[:16]}"
    ssml_digest = hashlib.sha256(ssml_doc.ssml_xml.encode("utf-8")).hexdigest()
    sig_hex = signing_key.sign_bytes(
        _receipt_canonical_bytes(
            receipt_id=rid,
            tenant_id=clean_tenant,
            scene_id=clean_scene,
            ssml_sha256=ssml_digest,
            estimated_spoken_duration_s=duration_estimate.estimated_spoken_duration_s,
            exceeds_scene_budget=duration_estimate.exceeds_scene_budget,
            issued_at_epoch_s=issued_at_epoch_s,
            key_id=signing_key.key_id,
        )
    )
    return ProsodyPlanReceipt(
        receipt_id=rid,
        tenant_id=clean_tenant,
        scene_id=clean_scene,
        ssml_sha256=ssml_digest,
        estimated_spoken_duration_s=duration_estimate.estimated_spoken_duration_s,
        exceeds_scene_budget=duration_estimate.exceeds_scene_budget,
        issued_at_epoch_s=issued_at_epoch_s,
        key_id=signing_key.key_id,
        signature_hex=sig_hex,
    )


def verify_prosody_plan_receipt(
    receipt: ProsodyPlanReceipt,
    *,
    signing_key: ProsodySigningKey,
) -> bool:
    """Verify HMAC-SHA256 integrity of a `ProsodyPlanReceipt` or raise `422`."""
    if receipt.key_id != signing_key.key_id:
        raise ProsodyValidationError("ProsodyPlanReceipt key_id mismatch.")
    expected = signing_key.sign_bytes(
        _receipt_canonical_bytes(
            receipt_id=receipt.receipt_id,
            tenant_id=receipt.tenant_id,
            scene_id=receipt.scene_id,
            ssml_sha256=receipt.ssml_sha256,
            estimated_spoken_duration_s=receipt.estimated_spoken_duration_s,
            exceeds_scene_budget=receipt.exceeds_scene_budget,
            issued_at_epoch_s=receipt.issued_at_epoch_s,
            key_id=receipt.key_id,
        )
    )
    if not hmac.compare_digest(receipt.signature_hex, expected):
        raise ProsodyValidationError("ProsodyPlanReceipt HMAC verification failed.")
    return True


def _validate_safe_sqlite_path(db_path: Path) -> Path:
    raw = Path(db_path)
    if raw.is_symlink():
        raise ProsodyValidationError(f"Symlink SQLite database path is forbidden: {raw}")

    probe = raw if raw.is_absolute() else (Path.cwd() / raw)
    for candidate in (probe, *probe.parents):
        if candidate.exists() or candidate.is_symlink():
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode):
                raise ProsodyValidationError(f"Symlink directory component in SQLite path is forbidden: {candidate}")

    probe.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(probe), flags, 0o600)
    except OSError as exc:
        raise ProsodyValidationError(f"Unsafe or inaccessible SQLite path: {probe}") from exc
    os.close(fd)
    return probe


class ProsodyLexiconStore:
    """SQLite WAL store for tenant pronunciation lexicons and signed prosody plans."""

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
                    CREATE TABLE IF NOT EXISTS tenant_pronunciation_lexicons (
                        tenant_id TEXT NOT NULL,
                        lexicon_id TEXT NOT NULL,
                        lexicon_json TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, lexicon_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scene_prosody_plans (
                        plan_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        scene_id TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        payload_sha256 TEXT NOT NULL,
                        ssml_doc_json TEXT NOT NULL,
                        duration_json TEXT NOT NULL,
                        receipt_json TEXT,
                        UNIQUE (tenant_id, idempotency_key)
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, str | int]:
        """Inspect active SQLite connection pragmas (`WAL`, `busy_timeout=5000`, `foreign_keys=1`)."""
        with closing(self._connect()) as conn:
            j_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            b_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            f_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        return {
            "journal_mode": j_mode,
            "busy_timeout": b_timeout,
            "foreign_keys": f_keys,
        }

    def upsert_lexicon(self, lexicon: TenantPronunciationLexicon) -> TenantPronunciationLexicon:
        lex_json = json.dumps(lexicon.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO tenant_pronunciation_lexicons (tenant_id, lexicon_id, lexicon_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(tenant_id, lexicon_id) DO UPDATE SET lexicon_json = excluded.lexicon_json
                    """,
                    (lexicon.tenant_id, lexicon.lexicon_id, lex_json),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return lexicon

    def get_lexicon(self, tenant_id: str, lexicon_id: str) -> TenantPronunciationLexicon:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT lexicon_json
                FROM tenant_pronunciation_lexicons
                WHERE tenant_id = ? AND lexicon_id = ?
                """,
                (tenant_id.strip(), lexicon_id.strip()),
            ).fetchone()
        if row is None:
            raise ProsodyNotFoundError(f"Pronunciation lexicon '{lexicon_id}' not found for tenant '{tenant_id}'.")
        return TenantPronunciationLexicon.model_validate_json(str(row["lexicon_json"]))

    def save_prosody_plan(
        self,
        *,
        tenant_id: str,
        scene_id: str,
        idempotency_key: str,
        ssml_doc: CompiledSsmlDocument,
        duration_estimate: SpokenDurationEstimate,
        receipt: ProsodyPlanReceipt | None = None,
    ) -> StoredProsodyPlan:
        """Persist a compiled prosody plan idempotently under `BEGIN IMMEDIATE`."""
        clean_tenant = tenant_id.strip()
        clean_scene = scene_id.strip()
        clean_idem = idempotency_key.strip()
        if not clean_tenant or not clean_scene or not clean_idem:
            raise ProsodyValidationError("tenant_id, scene_id, and idempotency_key must be non-empty.")
        if receipt is not None and (receipt.tenant_id != clean_tenant or receipt.scene_id != clean_scene):
            raise ProsodyValidationError("ProsodyPlanReceipt tenant_id/scene_id mismatch.")

        ssml_json = json.dumps(ssml_doc.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        dur_json = json.dumps(
            duration_estimate.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        rec_json = (
            json.dumps(receipt.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            if receipt is not None
            else None
        )
        payload_digest = hashlib.sha256(
            json.dumps(
                {
                    "duration": dur_json,
                    "receipt": rec_json,
                    "scene_id": clean_scene,
                    "ssml": ssml_json,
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
                    SELECT plan_id, scene_id, payload_sha256, ssml_doc_json, duration_json, receipt_json
                    FROM scene_prosody_plans
                    WHERE tenant_id = ? AND idempotency_key = ?
                    """,
                    (clean_tenant, clean_idem),
                ).fetchone()
                if existing is not None:
                    if str(existing["payload_sha256"]) != payload_digest:
                        conn.execute("ROLLBACK")
                        raise ProsodyIdempotencyConflictError(
                            f"Idempotency key '{clean_idem}' already bound to a different prosody plan."
                        )
                    conn.execute("COMMIT")
                    return self._row_to_plan(
                        existing,
                        tenant_id=clean_tenant,
                        idempotency_key=clean_idem,
                    )

                plan_id = f"pplan_{uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO scene_prosody_plans (
                        plan_id, tenant_id, scene_id, idempotency_key,
                        payload_sha256, ssml_doc_json, duration_json, receipt_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        plan_id,
                        clean_tenant,
                        clean_scene,
                        clean_idem,
                        payload_digest,
                        ssml_json,
                        dur_json,
                        rec_json,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return StoredProsodyPlan(
            plan_id=plan_id,
            tenant_id=clean_tenant,
            scene_id=clean_scene,
            idempotency_key=clean_idem,
            payload_sha256=payload_digest,
            ssml_doc=ssml_doc,
            duration_estimate=duration_estimate,
            receipt=receipt,
        )

    def get_prosody_plan(self, tenant_id: str, plan_id: str) -> StoredProsodyPlan:
        """Fetch a persisted prosody plan enforcing strict `404` tenant isolation."""
        clean_tenant = tenant_id.strip()
        clean_pid = plan_id.strip()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT plan_id, scene_id, idempotency_key, payload_sha256,
                       ssml_doc_json, duration_json, receipt_json
                FROM scene_prosody_plans
                WHERE tenant_id = ? AND plan_id = ?
                """,
                (clean_tenant, clean_pid),
            ).fetchone()
        if row is None:
            raise ProsodyNotFoundError(f"Prosody plan '{clean_pid}' not found for tenant '{clean_tenant}'.")
        return self._row_to_plan(
            row,
            tenant_id=clean_tenant,
            idempotency_key=str(row["idempotency_key"]),
        )

    @staticmethod
    def _row_to_plan(
        row: sqlite3.Row,
        *,
        tenant_id: str,
        idempotency_key: str,
    ) -> StoredProsodyPlan:
        ssml_doc = CompiledSsmlDocument.model_validate_json(str(row["ssml_doc_json"]))
        dur_est = SpokenDurationEstimate.model_validate_json(str(row["duration_json"]))
        rec_raw = row["receipt_json"]
        rec = ProsodyPlanReceipt.model_validate_json(str(rec_raw)) if rec_raw else None
        return StoredProsodyPlan(
            plan_id=str(row["plan_id"]),
            tenant_id=tenant_id,
            scene_id=str(row["scene_id"]),
            idempotency_key=idempotency_key,
            payload_sha256=str(row["payload_sha256"]),
            ssml_doc=ssml_doc,
            duration_estimate=dur_est,
            receipt=rec,
        )
