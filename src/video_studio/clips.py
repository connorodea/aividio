"""Clip discovery: find the best short clips in a long video from its transcript.

Pure, deterministic module operating on transcript segments (SRT or ASR output).
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field

_SENTENCE_FINAL = (".", "?", "!")
_TIMESTAMP_RE = re.compile(r"^(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})$")
_HOOK_WORDS = frozenset({"why", "how", "secret", "mistake", "never", "stop"})
_EMOTION_WORDS = frozenset(
    "love hate fear scared terrified afraid angry furious sad heartbroken painful worst best amazing incredible "
    "shocking shocked insane crazy unbelievable hurt cry cried proud happy joy excited disaster nightmare "
    "heartbreaking brilliant awful terrible beautiful regret panic".split()
)
_ADDRESS_WORDS = frozenset({"you", "your", "you're", "yours"})
_CONTRAST_WORDS = frozenset({"but", "however", "actually", "instead", "until", "except", "yet"})
MIN_CLIP_S, MAX_CLIP_S = 15, 300
_TITLE_MAX = 60


def check_bounds(min_s: int, max_s: int) -> None:
    """Clip lengths a caller may ask for: 15 to 300 seconds, minimum not above maximum."""
    if not MIN_CLIP_S <= min_s <= MAX_CLIP_S or not MIN_CLIP_S <= max_s <= MAX_CLIP_S:
        raise ValueError(f"clip length must be {MIN_CLIP_S} to {MAX_CLIP_S} seconds")
    if min_s > max_s:
        raise ValueError("the minimum clip length is above the maximum")


@dataclass(frozen=True)
class Segment:
    """A transcript segment with millisecond timestamps."""

    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class Virality:
    """0-100 estimate of how well a clip will travel, computed from its transcript alone."""

    total: int
    shareability: int
    hook_strength: int
    story_quality: int
    emotional_impact: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class Clip:
    """A scored candidate clip of the source video."""

    start_ms: int
    end_ms: int
    score: float
    text: str
    reasons: tuple[str, ...]
    title: str = ""
    virality: Virality = field(default_factory=lambda: Virality(0, 0, 0, 0, 0))

    def as_dict(self) -> dict:
        return {**asdict(self), "reasons": list(self.reasons)}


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


def _pct(x: float) -> int:
    return max(0, min(100, round(x * 100)))


def _sentences(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]


def make_title(text: str) -> str:
    """The clip's first sentence, cut at a word boundary to 60 characters, without trailing filler punctuation."""
    first = _first_sentence(" ".join(text.split())).strip()
    if len(first) > _TITLE_MAX:
        first = first[:_TITLE_MAX].rsplit(" ", 1)[0]
    first = first.rstrip(" ,;:-")
    if first.endswith("."):
        first = first[:-1]
    return first[:1].upper() + first[1:]


def score_virality(window_text: str, wps: float, *, starts_clean: bool) -> Virality:
    """Four 0-100 parts and a weighted total. Pure text heuristics: no model call, same input gives same output."""
    words = re.findall(r"[A-Za-z']+", window_text.lower())
    n = max(len(words), 1)
    sentences = _sentences(window_text)
    hook, _ = _hook_strength(_first_sentence(window_text))
    hook_strength = _pct(hook / 2.5)
    done = window_text.rstrip().endswith(_SENTENCE_FINAL)
    story = 0.45 * done + 0.25 * starts_clean + 0.30 * min(_speech_density_score(wps) / 2.0, 1.0)
    emotion_hits = sum(w in _EMOTION_WORDS for w in words) + window_text.count("!")
    emotional_impact = _pct(emotion_hits / (n / 25))
    avg_len = n / max(len(sentences), 1)
    numbers = len(re.findall(r"\b\d+(?:\.\d+)?\b", window_text))
    shareable = (
        0.3 * min(sum(w in _ADDRESS_WORDS for w in words) / (n / 25), 1.0)
        + 0.25 * min(numbers, 2) / 2
        + 0.2 * min(sum(w in _CONTRAST_WORDS for w in words), 2) / 2
        + 0.25 * (1.0 if avg_len <= 14 else max(0.0, 1 - (avg_len - 14) / 20))
    )
    parts = (_pct(shareable), hook_strength, _pct(story), emotional_impact)
    total = round(0.25 * parts[0] + 0.35 * parts[1] + 0.25 * parts[2] + 0.15 * parts[3])
    return Virality(total, *parts)


SCENE_SNAP_MS = 1000  # an edge within this distance of a scene cut moves onto the cut


def _nearest_cut(ms: int, cuts: Sequence[int]) -> int | None:
    """The scene cut closest to `ms` if it is within SCENE_SNAP_MS, else None. `cuts` must be sorted."""
    k = bisect_left(cuts, ms)
    best: int | None = None
    for idx in (k - 1, k):
        if 0 <= idx < len(cuts) and (best is None or abs(cuts[idx] - ms) < abs(best - ms)):
            best = cuts[idx]
    if best is None or abs(best - ms) > SCENE_SNAP_MS:
        return None
    return best


def find_clips(
    segments: Iterable[Segment],
    min_s: int = 20,
    max_s: int = 60,
    count: int = 5,
    *,
    scene_cuts_ms: Sequence[int] | None = None,
) -> list[Clip]:
    """Return the top `count` non-overlapping clips by score, then by start.

    With `scene_cuts_ms` (sorted boundaries from video_studio.scenes), a clip edge within SCENE_SNAP_MS of a cut
    moves onto that cut, so the clip starts and ends on a visual cut. A snap is kept only if the clip still
    fits min_s..max_s; otherwise that candidate keeps its speech boundaries.
    """
    segments = sorted(segments, key=lambda s: s.start_ms)
    min_ms, max_ms = min_s * 1000, max_s * 1000
    cuts = sorted(set(scene_cuts_ms)) if scene_cuts_ms else []
    scored: list[tuple[float, int, int, tuple[str, ...], str, int, float]] = []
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
            start_ms, end_ms = first.start_ms, last.end_ms
            if cuts:
                snap_s = _nearest_cut(start_ms, cuts)
                snap_e = _nearest_cut(end_ms, cuts)
                new_s = snap_s if snap_s is not None else start_ms
                new_e = snap_e if snap_e is not None else end_ms
                if (new_s, new_e) != (start_ms, end_ms) and min_ms <= new_e - new_s <= max_ms:
                    if snap_s is not None and new_s != start_ms:
                        score += 0.5
                        reasons.append("scene:start-snapped(+0.5)")
                    if snap_e is not None and new_e != end_ms:
                        score += 0.5
                        reasons.append("scene:end-snapped(+0.5)")
                    start_ms, end_ms = new_s, new_e
            scored.append((score, start_ms, end_ms, tuple(reasons), window_text, i, wps))
    scored.sort(key=lambda t: (-t[0], t[1]))
    chosen: list[tuple[float, int, int, tuple[str, ...], str, int, float]] = []
    for cand in scored:
        if len(chosen) == count:
            break
        if any(not (cand[2] <= c[1] or cand[1] >= c[2]) for c in chosen):
            continue
        chosen.append(cand)
    chosen.sort(key=lambda t: t[1])
    out: list[Clip] = []
    for sc, s, e, r, tx, i, wps in chosen:
        clean = (
            i == 0
            and not segments[0].text.lstrip()[:1].islower()
            or (i > 0 and segments[i - 1].text.rstrip().endswith(_SENTENCE_FINAL))
        )
        out.append(
            Clip(
                start_ms=s,
                end_ms=e,
                score=sc,
                text=tx,
                reasons=r,
                title=make_title(tx),
                virality=score_virality(tx, wps, starts_clean=clean),
            )
        )
    return out
