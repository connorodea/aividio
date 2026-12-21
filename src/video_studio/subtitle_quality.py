# Adapted from Huanshere/VideoLingo (Apache-2.0):
#   core/_3_1_split_nlp.py, core/_3_2_split_meaning.py, core/_5_split_sub.py, core/prompts.py
"""Subtitle quality: sentence segmentation (spaCy optional extra), LLM meaning-split,
Netflix-style subtitle validator + report, and balanced reflow.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher

from video_studio.captions import Cue
from video_studio.text_shaping import CJK_LANGUAGES, UNSPACED_LANGUAGES, contains_cjk

log = logging.getLogger(__name__)

# Small spaCy models mapped by ISO 639-1 code (installed optionally via the `localize` extra).
SPACY_SMALL_MODELS: dict[str, str] = {
    "da": "da_core_news_sm",
    "de": "de_core_news_sm",
    "el": "el_core_news_sm",
    "en": "en_core_web_sm",
    "es": "es_core_news_sm",
    "fi": "fi_core_news_sm",
    "fr": "fr_core_news_sm",
    "it": "it_core_news_sm",
    "ja": "ja_core_news_sm",
    "ko": "ko_core_news_sm",
    "nl": "nl_core_news_sm",
    "no": "nb_core_news_sm",
    "pl": "pl_core_news_sm",
    "pt": "pt_core_news_sm",
    "ro": "ro_core_news_sm",
    "ru": "ru_core_news_sm",
    "sv": "sv_core_news_sm",
    "uk": "uk_core_news_sm",
    "zh": "zh_core_web_sm",
}

_BR_TAG = re.compile(r"\[\s*/?\s*br\s*/?\s*\]|<\s*/?\s*br\s*/?\s*>", re.IGNORECASE)
_BREAK_MARKS = ",;:，、；：。！？!?"
_ABBREV = frozenset({"dr.", "mr.", "mrs.", "ms.", "prof.", "sr.", "jr.", "st.", "vs.", "etc.", "e.g.", "i.e.", "u.s."})
_SPACY_CACHE: dict[str, object | None] = {}

# Type alias for an injected JSON LLM call: (system_prompt, user_prompt, validator) -> dict
JsonChatFn = Callable[[str, str, Callable[[dict], str | None] | None], dict]


@dataclass(frozen=True)
class NetflixLimits:
    """Netflix-style timed-text quality limits."""

    max_chars_per_line: int = 42
    max_lines: int = 2
    min_duration_ms: int = 833
    max_duration_ms: int = 7000
    max_cps: float = 20.0
    min_gap_ms: int = 83
    forbid_orphan_words: bool = True

    @classmethod
    def for_language(cls, language: str | None = None, **overrides) -> NetflixLimits:
        lang = (language or "en").lower()
        if lang in CJK_LANGUAGES:
            base = cls(max_chars_per_line=16, max_lines=2, min_duration_ms=833, max_duration_ms=7000, max_cps=12.0)
        else:
            base = cls()
        clean = {k: v for k, v in overrides.items() if v is not None}
        return cls(**{**asdict(base), **clean})


@dataclass(frozen=True)
class SubtitleViolation:
    cue_index: int
    code: str
    severity: str  # "error" | "warning"
    message: str
    value: float | int | None = None
    limit: float | int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SubtitleValidationReport:
    ok: bool
    language: str
    total_cues: int
    violation_count: int
    error_count: int
    warning_count: int
    limits: dict
    stats: dict
    violations: list[SubtitleViolation] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "language": self.language,
            "total_cues": self.total_cues,
            "violation_count": self.violation_count,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "limits": self.limits,
            "stats": self.stats,
            "violations": [v.to_dict() for v in self.violations],
        }


# ---------- sentence segmentation ----------


def _load_spacy_nlp(language: str) -> object | None:
    """Lazily load the small spaCy model for `language`, or blank sentencizer if spaCy is installed."""
    lang = (language or "en").lower()
    if lang in _SPACY_CACHE:
        return _SPACY_CACHE[lang]
    try:
        import spacy
    except ImportError:
        _SPACY_CACHE[lang] = None
        return None
    model_name = SPACY_SMALL_MODELS.get(lang)
    if model_name:
        try:
            nlp = spacy.load(model_name, disable=["ner", "lemmatizer"])
            if (
                "parser" not in nlp.pipe_names
                and "senter" not in nlp.pipe_names
                and "sentencizer" not in nlp.pipe_names
            ):
                nlp.add_pipe("sentencizer")
            _SPACY_CACHE[lang] = nlp
            return nlp
        except OSError:
            pass
    try:
        nlp = spacy.blank(lang)
    except Exception:
        nlp = spacy.blank("xx")
    nlp.add_pipe("sentencizer")
    _SPACY_CACHE[lang] = nlp
    return nlp


def _regex_segment_sentences(text: str) -> list[str]:
    """Multilingual sentence segmentation fallback (Latin, Cyrillic, CJK, Arabic/Hebrew)."""
    clean = " ".join(text.split())
    if not clean:
        return []
    # Split after CJK / Arabic sentence marks immediately, or Latin . ! ? … followed by space.
    raw_parts = re.split(r"(?<=[。！？؟۔])|(?<=[.!?…])\s+", clean)
    merged: list[str] = []
    for part in raw_parts:
        seg = part.strip()
        if not seg:
            continue
        if merged:
            prev_last = merged[-1].split()[-1].lower() if merged[-1].split() else ""
            if prev_last in _ABBREV or re.search(r"\d\.$", merged[-1]):
                merged[-1] = f"{merged[-1]} {seg}"
                continue
        merged.append(seg)
    return merged


def segment_sentences(text: str, language: str = "en", *, use_spacy: bool = True) -> list[str]:
    """Segment `text` into natural sentences using spaCy (when available) or multilingual rules."""
    clean = " ".join(text.split())
    if not clean:
        return []
    if use_spacy:
        nlp = _load_spacy_nlp(language)
        if nlp is not None:
            doc = nlp(clean)
            sents = [s.text.strip() for s in doc.sents if s.text.strip()]
            if sents:
                return sents
    return _regex_segment_sentences(clean)


def segment_words_to_cues(
    words: Sequence[object],
    language: str = "en",
    *,
    pause_gap_ms: int = 900,
    use_spacy: bool = True,
) -> list[Cue]:
    """Group word-level timings (objects with .text, .start_ms, .end_ms) into sentence-level Cues."""
    if not words:
        return []
    # First break on long pauses so unrelated clauses never glue together.
    runs: list[list[object]] = [[words[0]]]
    for w in words[1:]:
        if w.start_ms - runs[-1][-1].end_ms >= pause_gap_ms:
            runs.append([w])
        else:
            runs[-1].append(w)

    joiner = "" if language.lower() in UNSPACED_LANGUAGES else " "
    cues: list[Cue] = []
    for run in runs:
        run_text = joiner.join(w.text.strip() for w in run if w.text.strip())
        sentences = segment_sentences(run_text, language=language, use_spacy=use_spacy)
        if not sentences:
            continue
        cursor = 0
        for sent in sentences:
            target = re.sub(r"\s+", "", sent).lower()
            acc = ""
            picked: list[object] = []
            while cursor < len(run) and len(acc) < len(target):
                w = run[cursor]
                picked.append(w)
                acc += re.sub(r"\s+", "", w.text).lower()
                cursor += 1
            if not picked:
                continue
            start_ms = int(picked[0].start_ms)
            end_ms = max(start_ms + 1, int(picked[-1].end_ms))
            word_tuples = tuple((w.text, int(w.start_ms), int(w.end_ms)) for w in picked)
            cues.append(Cue(text=sent, start_ms=start_ms, duration_ms=end_ms - start_ms, words=word_tuples))
    return cues


# ---------- LLM meaning-split + mechanical fallback ----------


def _split_prompt(sentence: str, num_parts: int, max_chars: int, language: str) -> tuple[str, str]:
    system = (
        f"You are a professional Netflix subtitle splitter for {language}. "
        f"Split the given sentence into {num_parts} semantically coherent parts, each at most {max_chars} characters. "
        "Keep parts roughly balanced, avoid single-word orphan lines, and split at natural punctuation or clause "
        "boundaries. Place [br] tags at split positions without changing or omitting words. "
        'Return strict JSON only: {"analysis": str, "split1": str, "split2": str, "choice": "1"|"2"}.'
    )
    user = sentence
    return system, user


def pick_split(response_data: dict) -> str | None:
    """Return the model's chosen [br]-marked split, or the alternative if the chosen one is invalid."""
    choice = re.search(r"[12]", str(response_data.get("choice", "")))
    order = [choice.group()] if choice else []
    for number in order + [n for n in ("1", "2") if n not in order]:
        split = _BR_TAG.sub("[br]", str(response_data.get(f"split{number}", "")))
        parts = [p.strip() for p in split.split("[br]")]
        if len(parts) > 1 and all(parts):
            return "[br]".join(parts)
    return None


def find_split_positions(original: str, marked: str) -> list[int]:
    """Map [br] positions from `marked` back onto character offsets in `original`."""
    parts = [p.strip() for p in marked.split("[br]") if p.strip()]
    positions: list[int] = []
    start = 0
    for i in range(len(parts) - 1):
        target = parts[i]
        best_sim = -1.0
        best_pos: int | None = None
        lo = max(start + 1, start + len(target) - max(6, len(target) // 2))
        hi = min(len(original) - 1, start + len(target) + max(6, len(target) // 2))
        for j in range(lo, hi + 1):
            sim = SequenceMatcher(None, original[start:j].strip(), target).ratio()
            if sim > best_sim:
                best_sim = sim
                best_pos = j
        if best_pos is not None and best_pos > start:
            positions.append(best_pos)
            start = best_pos
    return positions


def mechanical_split(sentence: str, num_parts: int, *, language: str = "en") -> list[str]:
    """Split a long sentence into roughly equal parts at punctuation or word boundaries without an LLM."""
    text = " ".join(sentence.split())
    if not text or num_parts <= 1:
        return [text] if text else []
    unspaced = language.lower() in UNSPACED_LANGUAGES or (contains_cjk(text) and " " not in text)
    lines: list[str] = []
    rest = text
    for parts_left in range(num_parts, 1, -1):
        target = len(rest) // parts_left
        window = max(2, len(rest) // (parts_left * 3))
        lo = max(1, target - window)
        hi = min(len(rest) - 1, target + window)
        nearby = range(lo, hi + 1)
        punct_cuts = [i for i in nearby if rest[i - 1] in _BREAK_MARKS]
        space_cuts = [i for i in nearby if rest[i].isspace()]
        cuts = punct_cuts or space_cuts
        if not cuts and not unspaced:
            # Widen search to any space in the string so we never split inside a Latin word.
            all_spaces = [i for i in range(1, len(rest) - 1) if rest[i].isspace()]
            if not all_spaces:
                break
            cut = min(all_spaces, key=lambda i: abs(i - target))
        elif cuts:
            cut = min(cuts, key=lambda i: abs(i - target))
        else:
            cut = target
        left, right = rest[:cut].strip(), rest[cut:].strip()
        if not left or not right:
            break
        lines.append(left)
        rest = right
    if rest:
        lines.append(rest)
    return lines


def split_long_sentence(
    sentence: str,
    max_chars: int,
    *,
    language: str = "en",
    chat_json: JsonChatFn | None = None,
) -> list[str]:
    """Split a single sentence exceeding `max_chars` using LLM meaning-split, falling back to mechanical_split."""
    clean = " ".join(sentence.split())
    if len(clean) <= max_chars:
        return [clean] if clean else []
    num_parts = max(2, math.ceil(len(clean) / max_chars))
    if chat_json is not None:
        system, user = _split_prompt(clean, num_parts, max_chars, language)
        try:
            resp = chat_json(
                system,
                user,
                validator=lambda data: (
                    None if pick_split(data) is not None else "response must contain split1/split2 with [br]"
                ),
            )
            chosen = pick_split(resp)
            if chosen:
                positions = find_split_positions(clean, chosen)
                if positions:
                    out: list[str] = []
                    prev = 0
                    for pos in positions:
                        piece = clean[prev:pos].strip()
                        if piece:
                            out.append(piece)
                        prev = pos
                    tail = clean[prev:].strip()
                    if tail:
                        out.append(tail)
                    if len(out) >= 2:
                        return out
        except Exception:
            log.warning("LLM meaning-split failed; using mechanical split", exc_info=True)
    return mechanical_split(clean, num_parts, language=language)


def wrap_balanced_two_lines(text: str, max_chars_per_line: int, *, language: str = "en") -> str:
    """Wrap text into 1 or 2 balanced lines <= `max_chars_per_line`, avoiding single-word orphans."""
    flat = " ".join(text.split())
    if len(flat) <= max_chars_per_line:
        return flat
    unspaced = language.lower() in UNSPACED_LANGUAGES or (contains_cjk(flat) and " " not in flat)
    if unspaced:
        mid = len(flat) // 2
        best = mid
        for offset in range(0, min(6, mid)):
            for cand in (mid - offset, mid + offset):
                if 1 <= cand < len(flat) and flat[cand - 1] in _BREAK_MARKS:
                    best = cand
                    break
            else:
                continue
            break
        left, right = flat[:best].strip(), flat[best:].strip()
        if left and right:
            return f"{left}\n{right}"
        return flat

    words = flat.split()
    if len(words) < 2:
        return flat
    best_split: tuple[str, str] | None = None
    best_score = float("inf")
    for k in range(1, len(words)):
        l1 = " ".join(words[:k])
        l2 = " ".join(words[k:])
        # Penalize overflow heavily, orphan single short word on line 2, and imbalance.
        overflow = max(0, len(l1) - max_chars_per_line) + max(0, len(l2) - max_chars_per_line)
        orphan_penalty = 50.0 if (len(words[k:]) == 1 and len(words) >= 3) else 0.0
        punct_bonus = -4.0 if l1[-1:] in ",.;:!?—" else 0.0
        balance = abs(len(l1) - len(l2))
        score = overflow * 100.0 + orphan_penalty + balance + punct_bonus
        if score < best_score:
            best_score = score
            best_split = (l1, l2)
    if best_split is None:
        return flat
    return f"{best_split[0]}\n{best_split[1]}"


def _redistribute_cue(cue: Cue, parts: Sequence[str]) -> list[Cue]:
    """Allocate `cue`'s time across `parts` proportional to non-whitespace character length."""
    weights = [max(1, len(re.sub(r"\s+", "", p))) for p in parts]
    total = sum(weights)
    out: list[Cue] = []
    cursor = cue.start_ms
    acc = 0
    for idx, (part, w) in enumerate(zip(parts, weights, strict=True)):
        acc += w
        end = (
            cue.start_ms + cue.duration_ms
            if idx == len(parts) - 1
            else cue.start_ms + round(cue.duration_ms * acc / total)
        )
        dur = max(1, end - cursor)
        out.append(Cue(text=part, start_ms=cursor, duration_ms=dur))
        cursor = end
    return out


# ---------- Netflix validator ----------


def _is_orphan_line(lines: list[str], *, language: str = "en") -> bool:
    """True when a multi-line cue strands a single short word alone on the last line unnecessarily."""
    if len(lines) < 2:
        return False
    last_line = lines[-1].strip()
    prev_line = lines[-2].strip()
    if not last_line or not prev_line:
        return False
    if language.lower() in UNSPACED_LANGUAGES or (contains_cjk(last_line) and " " not in last_line):
        return len(last_line) <= 1 and len(prev_line) >= 4
    last_words = last_line.split()
    prev_words = prev_line.split()
    return len(last_words) == 1 and len(prev_words) >= 3 and len(last_words[0]) <= 5


def validate_subtitles(
    cues: Sequence[Cue],
    *,
    language: str = "en",
    limits: NetflixLimits | None = None,
) -> SubtitleValidationReport:
    """Validate subtitle cues against Netflix-style timed-text limits and produce a structured report."""
    lim = limits or NetflixLimits.for_language(language)
    violations: list[SubtitleViolation] = []
    max_line_chars = 0
    max_lines_seen = 0
    min_dur: int | None = None
    max_dur: int | None = None
    cps_values: list[float] = []

    prev_end_ms: int | None = None
    for idx, cue in enumerate(cues):
        text = cue.text.strip()
        if not text:
            violations.append(SubtitleViolation(idx, "EMPTY_CUE", "error", "cue text is empty", value=0, limit=1))
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        max_lines_seen = max(max_lines_seen, len(lines))
        if len(lines) > lim.max_lines:
            violations.append(
                SubtitleViolation(
                    idx,
                    "MAX_LINES_EXCEEDED",
                    "error",
                    f"cue has {len(lines)} lines (limit {lim.max_lines})",
                    value=len(lines),
                    limit=lim.max_lines,
                )
            )
        for line_no, line in enumerate(lines, start=1):
            length = len(line)
            max_line_chars = max(max_line_chars, length)
            if length > lim.max_chars_per_line:
                violations.append(
                    SubtitleViolation(
                        idx,
                        "LINE_TOO_LONG",
                        "error",
                        f"line {line_no} is {length} chars (limit {lim.max_chars_per_line})",
                        value=length,
                        limit=lim.max_chars_per_line,
                    )
                )
        if lim.forbid_orphan_words and _is_orphan_line(lines, language=language):
            violations.append(
                SubtitleViolation(
                    idx,
                    "ORPHAN_WORD",
                    "error",
                    f"orphan word stranded on final line: {lines[-1]!r}",
                    value=len(lines[-1]),
                    limit=None,
                )
            )

        dur = int(cue.duration_ms)
        min_dur = dur if min_dur is None else min(min_dur, dur)
        max_dur = dur if max_dur is None else max(max_dur, dur)
        if dur < lim.min_duration_ms:
            violations.append(
                SubtitleViolation(
                    idx,
                    "MIN_DURATION_VIOLATION",
                    "error",
                    f"duration {dur} ms is below minimum {lim.min_duration_ms} ms",
                    value=dur,
                    limit=lim.min_duration_ms,
                )
            )
        if dur > lim.max_duration_ms:
            violations.append(
                SubtitleViolation(
                    idx,
                    "MAX_DURATION_VIOLATION",
                    "error",
                    f"duration {dur} ms exceeds maximum {lim.max_duration_ms} ms",
                    value=dur,
                    limit=lim.max_duration_ms,
                )
            )

        char_count = sum(len(line) for line in lines)
        cps = round(char_count / max(dur / 1000.0, 0.001), 2)
        cps_values.append(cps)
        if cps > lim.max_cps:
            violations.append(
                SubtitleViolation(
                    idx,
                    "READING_SPEED_EXCEEDED",
                    "error",
                    f"reading speed {cps:.1f} CPS exceeds limit {lim.max_cps:.1f} CPS",
                    value=cps,
                    limit=lim.max_cps,
                )
            )

        if prev_end_ms is not None:
            gap = cue.start_ms - prev_end_ms
            if gap < 0:
                violations.append(
                    SubtitleViolation(
                        idx,
                        "OVERLAPPING_CUES",
                        "error",
                        f"cue starts at {cue.start_ms} ms before previous cue ends at {prev_end_ms} ms",
                        value=gap,
                        limit=0,
                    )
                )
            elif 0 <= gap < lim.min_gap_ms:
                violations.append(
                    SubtitleViolation(
                        idx,
                        "MIN_GAP_WARNING",
                        "warning",
                        f"gap {gap} ms is below recommended {lim.min_gap_ms} ms",
                        value=gap,
                        limit=lim.min_gap_ms,
                    )
                )
        prev_end_ms = cue.start_ms + dur

    error_count = sum(1 for v in violations if v.severity == "error")
    warning_count = sum(1 for v in violations if v.severity == "warning")
    stats = {
        "max_line_chars": max_line_chars,
        "max_lines_seen": max_lines_seen,
        "min_duration_ms": min_dur or 0,
        "max_duration_ms": max_dur or 0,
        "max_cps": max(cps_values) if cps_values else 0.0,
        "avg_cps": round(sum(cps_values) / len(cps_values), 2) if cps_values else 0.0,
    }
    return SubtitleValidationReport(
        ok=error_count == 0,
        language=language,
        total_cues=len(cues),
        violation_count=len(violations),
        error_count=error_count,
        warning_count=warning_count,
        limits=asdict(lim),
        stats=stats,
        violations=violations,
    )


def optimize_subtitles(
    cues: Sequence[Cue],
    *,
    language: str = "en",
    limits: NetflixLimits | None = None,
    chat_json: JsonChatFn | None = None,
) -> tuple[list[Cue], SubtitleValidationReport]:
    """Split overly long cues (via LLM meaning-split if `chat_json` is given, else mechanically),
    wrap to balanced 2-line Netflix blocks without orphan words, fix overlaps, and validate."""
    lim = limits or NetflixLimits.for_language(language)
    max_block_chars = lim.max_chars_per_line * lim.max_lines
    expanded: list[Cue] = []
    for cue in cues:
        flat = " ".join(cue.text.split())
        if not flat:
            continue
        if len(flat) > max_block_chars or cue.duration_ms > lim.max_duration_ms:
            by_chars = math.ceil(len(flat) / max_block_chars)
            by_dur = math.ceil(cue.duration_ms / lim.max_duration_ms)
            num_parts = max(2, by_chars, by_dur)
            target_len = max(8, math.ceil(len(flat) / num_parts))
            parts = split_long_sentence(flat, target_len, language=language, chat_json=chat_json)
            expanded.extend(_redistribute_cue(cue, parts))
        else:
            expanded.append(Cue(text=flat, start_ms=cue.start_ms, duration_ms=cue.duration_ms, words=cue.words))

    # Wrap each cue into balanced 1-2 lines and eliminate overlaps.
    polished: list[Cue] = []
    for cue in expanded:
        wrapped = wrap_balanced_two_lines(cue.text, lim.max_chars_per_line, language=language)
        start = cue.start_ms
        dur = max(1, cue.duration_ms)
        if polished:
            prev = polished[-1]
            prev_end = prev.start_ms + prev.duration_ms
            if start < prev_end:
                # Trim previous cue end if possible, else shift start.
                if prev.start_ms + lim.min_duration_ms <= start:
                    polished[-1] = Cue(
                        text=prev.text,
                        start_ms=prev.start_ms,
                        duration_ms=max(1, start - prev.start_ms),
                        words=prev.words,
                    )
                else:
                    delta = prev_end - start
                    start = prev_end
                    dur = max(1, dur - delta)
        polished.append(Cue(text=wrapped, start_ms=start, duration_ms=dur, words=cue.words))

    report = validate_subtitles(polished, language=language, limits=lim)
    return polished, report
