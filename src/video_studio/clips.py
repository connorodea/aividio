"""Clip discovery: find the best short clips in a long video from its transcript.

Pure, deterministic module operating on transcript segments (SRT or ASR output).
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

_SENTENCE_FINAL = (".", "?", "!")
_TIMESTAMP_RE = re.compile(
    r"^(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})$"
)
_HOOK_WORDS = frozenset(
    {"why", "how", "secret", "mistake", "never", "stop"}
)


@dataclass(frozen=True)
class Segment:
    """A transcript segment with millisecond timestamps."""

    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class Clip:
    """A scored candidate clip of the source video."""

    start_ms: int
    end_ms: int
    score: float
    text: str
    reasons: tuple[str, ...]


def _srt_ms(h: str, m: str, s: str, ms: str) -> int:
    return int(h) * 3_600_000 + int(m) * 60_000 + int(s) * 1000 + int(ms.ljust(3, "0"))


def parse_srt(text: str) -> list[Segment]:
    """Parse SRT-formatted text into Segments.

    Tolerates CRLF line endings, a leading BOM, and a missing trailing blank
    line. Raises ValueError (with the 1-based cue index) on malformed timestamps.
    """
    text = text.lstrip("\ufeff")
    segments: list[Segment] = []
    blocks = re.split(r"\r?\n\s*\r?\n", text)
    for block in blocks:
        block = block.strip("\r\n")
        if not block.strip():
            continue
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        idx = len(segments) + 1
        if len(lines) < 2:
            raise ValueError(f"cue {idx}: missing timestamp line")
        match = _TIMESTAMP_RE.match(lines[1].strip())
        if match is None:
            # allow a missing numeric index (use timestamp line as first)
            alt = _TIMESTAMP_RE.match(lines[0].strip())
            if alt is not None:
                match = alt
                lines = [""] + lines
            else:
                raise ValueError(f"cue {idx}: malformed timestamp line")
        start_ms = _srt_ms(*match.group(1, 2, 3, 4))
        end_ms = _srt_ms(*match.group(5, 6, 7, 8))
        body = " ".join(ln.strip() for ln in lines[2:])
        segments.append(Segment(start_ms, end_ms, body))
    return segments


def _first_sentence(text: str) -> str:
    match = re.search(r"[.!?]", text)
    return text[: match.end()] if match else text


def _hook_strength(sentence: str) -> tuple[float, list[str]]:
    reasons: list[str] = []
    score = 0.0
    if sentence.rstrip().endswith("?"):
        score += 1.0
        reasons.append("hook:question")
    numbers = re.findall(r"\b\d+(?:\.\d+)?\b", sentence)
    if numbers:
        score += 1.0
        reasons.append(f"hook:number({numbers[0]})")
    words = re.findall(r"[A-Za-z']+", sentence.lower())
    hits = [w for w in words if w in _HOOK_WORDS]
    if hits:
        score += 0.5 * len(hits)
        reasons.append("hook:word(" + ",".join(hits) + ")")
    return score, reasons


def _speech_density_score(words_per_sec: float) -> float:
    # 2.5 wps is ideal; linear falloff, capped so negative density can't win.
    return max(0.0, 2.0 - 0.8 * abs(words_per_sec - 2.5))


def find_clips(
    segments: Iterable[Segment],
    min_s: int = 20,
    max_s: int = 60,
    count: int = 5,
) -> list[Clip]:
    """Return the top `count` non-overlapping clips by score, then by start."""
    segments = sorted(segments, key=lambda s: s.start_ms)
    min_ms, max_ms = min_s * 1000, max_s * 1000
    scored: list[tuple[float, int, int, tuple[str, ...], str]] = []
    for i, first in enumerate(segments):
        for j in range(i, len(segments)):
            last = segments[j]
            dur = last.end_ms - first.start_ms
            if dur < min_ms:
                continue
            if dur > max_ms:
                break
            window_text = " ".join(s.text.strip() for s in segments[i : j + 1]).strip()
            words = re.findall(r"[A-Za-z']+", window_text)
            wps = len(words) / (dur / 1000.0) if dur else 0.0
            reasons: list[str] = []
            score = 0.0
            hook, hook_reasons = _hook_strength(_first_sentence(window_text))
            score += 2.0 * hook
            reasons.extend(hook_reasons or ["hook:none"])
            density = _speech_density_score(wps)
            score += 1.5 * density
            reasons.append(f"density:{wps:.2f}wps({density:.2f})")
            if window_text.rstrip().endswith(_SENTENCE_FINAL):
                score += 1.0
                reasons.append("completeness:sentence-final")
            else:
                reasons.append("completeness:cut")
            if i == 0:
                opening = first.text.lstrip()
                if opening[:1].islower():
                    score -= 0.75
                    reasons.append("start:mid-sentence(-0.75)")
                else:
                    score += 0.5
                    reasons.append("start:beginning")
            else:
                prev = segments[i - 1].text.rstrip()
                if prev.endswith(_SENTENCE_FINAL):
                    score += 0.5
                    reasons.append("start:sentence-boundary")
                else:
                    score -= 0.75
                    reasons.append("start:mid-sentence(-0.75)")
            scored.append((score, first.start_ms, last.end_ms, tuple(reasons), window_text))
    scored.sort(key=lambda t: (-t[0], t[1]))
    chosen: list[tuple[float, int, int, tuple[str, ...], str]] = []
    for cand in scored:
        if len(chosen) == count:
            break
        if any(
            not (cand[2] <= c[1] or cand[1] >= c[2]) for c in chosen
        ):
            continue
        chosen.append(cand)
    chosen.sort(key=lambda t: t[1])
    return [
        Clip(start_ms=s, end_ms=e, score=sc, text=tx, reasons=r)
        for sc, s, e, r, tx in chosen
    ]
