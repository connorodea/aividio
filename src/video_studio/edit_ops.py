"""Edit decisions for uploaded talking-head video: what to cut, how output time maps to source time, where to zoom.

Pure and deterministic. Inputs are word timings (from Whisper) and silent ranges (from ffmpeg silencedetect);
the output is an edit decision list (EDL): the source ranges to keep, in order. Audio and video are cut with the
same EDL, so they stay in sync by construction.
"""

from __future__ import annotations

import heapq
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher

# Disfluencies Whisper writes out when prompted to keep them. Ambiguous words ("like", "so", "well") are not here:
# cutting them by word alone would remove meaning as often as it removes filler.
FILLERS = frozenset({"um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "ahh", "hmm", "hm", "mm", "mmm", "eh"})


@dataclass(frozen=True)
class Word:
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class Segment:
    """One kept source range [src_start_ms, src_end_ms) placed at out_start_ms in the output."""

    src_start_ms: int
    src_end_ms: int
    out_start_ms: int

    @property
    def duration_ms(self) -> int:
        return self.src_end_ms - self.src_start_ms


@dataclass(frozen=True)
class CutOptions:
    remove_silences: bool = True
    min_silence_ms: int = 400  # a pause at least this long is shortened
    keep_pad_ms: int = 120  # breathing room kept on each side of speech at a cut
    remove_fillers: bool = True
    remove_retakes: bool = True
    min_segment_ms: int = 200  # kept ranges shorter than this (with no speech in them) are dropped


# Pause paces: (shortest pause cut in ms, breathing room kept at each cut in ms, silencedetect minimum in s).
# The pad shrinks with the pace so a short pause still has something left to cut.
PACES = {"natural": (600, 120, 0.2), "fast": (200, 80, 0.2), "extra_fast": (100, 30, 0.1)}


def pace_options(pace: str, **overrides) -> CutOptions:
    if pace not in PACES:
        raise ValueError(f"unknown silence pace; choose one of {', '.join(PACES)}")
    min_ms, pad_ms, _ = PACES[pace]
    return CutOptions(min_silence_ms=min_ms, keep_pad_ms=pad_ms, **overrides)


def detect_min_s(pace: str | None) -> float:
    return PACES[pace][2] if pace else 0.2


@dataclass(frozen=True)
class Removal:
    start_ms: int
    end_ms: int
    reason: str  # "silence" | "filler" | "retake" | "lead" | "tail" | "length" (past the plan's video cap)


@dataclass(frozen=True)
class Edl:
    source_duration_ms: int
    segments: tuple[Segment, ...]
    removals: tuple[Removal, ...]

    @property
    def duration_ms(self) -> int:
        return sum(s.duration_ms for s in self.segments)

    @property
    def removed_ms(self) -> int:
        return self.source_duration_ms - self.duration_ms

    def to_json(self) -> dict:
        return {
            "source_duration_ms": self.source_duration_ms,
            "duration_ms": self.duration_ms,
            "removed_ms": self.removed_ms,
            "segments": [asdict(s) for s in self.segments],
            "removals": [asdict(r) for r in self.removals],
        }

    @classmethod
    def from_json(cls, data: dict) -> Edl:
        return cls(
            data["source_duration_ms"],
            tuple(Segment(**s) for s in data["segments"]),
            tuple(Removal(**r) for r in data["removals"]),
        )


_SILENCE_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*(-?[\d.]+)")


def parse_silencedetect(stderr: str, duration_ms: int) -> list[tuple[int, int]]:
    """Silent ranges in ms from ffmpeg `silencedetect` log output.

    A trailing silence_start with no end runs to the end of the media. Ranges are clamped to [0, duration_ms].
    """
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for line in stderr.splitlines():
        if m := _SILENCE_START.search(line):
            start = max(0, round(float(m.group(1)) * 1000))
        elif (m := _SILENCE_END.search(line)) and start is not None:
            end = min(duration_ms, round(float(m.group(1)) * 1000))
            if end > start:
                ranges.append((start, end))
            start = None
    if start is not None and start < duration_ms:
        ranges.append((start, duration_ms))
    return ranges


def _norm(text: str) -> str:
    return re.sub(r"[^\w']", "", text.lower())


def is_filler(word: Word) -> bool:
    return _norm(word.text) in FILLERS


def _same_word(a: str, b: str) -> bool:
    """Equal, or spelled so alike (ASR drift: "gona"/"gonna") that it is the same spoken word. Short words must match
    exactly: "we"/"he" are different words."""
    return a == b or (min(len(a), len(b)) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.8)


def find_retakes(words: Sequence[Word], min_run: int = 3, max_lookahead: int = 12) -> list[tuple[int, int]]:
    """Index ranges [i, j) of abandoned takes: the speaker starts a phrase, stops, and says it again.

    A retake is detected when the `min_run` normalised words starting at i reappear starting at j (word for
    word, allowing ASR spelling drift), with i < j <= i + max_lookahead. Words i..j-1 (the first, abandoned
    attempt) are removed; the second attempt stays. Scans left to right and never overlaps two retakes.
    """
    norm = [_norm(w.text) for w in words]
    found: list[tuple[int, int]] = []
    i = 0
    while i + min_run <= len(words):
        run = norm[i : i + min_run]
        if all(run):
            hit = next(
                (
                    j
                    for j in range(i + 1, min(i + max_lookahead, len(words) - min_run) + 1)
                    if all(_same_word(x, y) for x, y in zip(norm[j : j + min_run], run, strict=True))
                ),
                None,
            )
            if hit is not None:
                found.append((i, hit))
                i = hit
                continue
        i += 1
    return found


def _merge(ranges: Iterable[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for start, end, reason in sorted(ranges):
        if end <= start:
            continue
        if out and start <= out[-1][1]:
            prev = out[-1]
            out[-1] = (prev[0], max(prev[1], end), prev[2])
        else:
            out.append((start, end, reason))
    return out


def _subtract(ranges: list[tuple[int, int, str]], protect: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    """Remove every protected interval from every range (protected = speech that must be kept)."""
    out: list[tuple[int, int, str]] = []
    for start, end, reason in ranges:
        pieces = [(start, end)]
        for p0, p1 in protect:
            nxt = []
            for a, b in pieces:
                if p1 <= a or p0 >= b:
                    nxt.append((a, b))
                    continue
                if a < p0:
                    nxt.append((a, p0))
                if p1 < b:
                    nxt.append((p1, b))
            pieces = nxt
        out.extend((a, b, reason) for a, b in pieces if b > a)
    return out


def build_edl(
    words: Sequence[Word],
    silences: Sequence[tuple[int, int]],
    duration_ms: int,
    options: CutOptions | None = None,
    *,
    filler_spans: Sequence[tuple[int, int]] | None = None,
) -> Edl:
    """Decide which source ranges to keep.

    Removed: silent ranges (from audio) and gaps between words at least `min_silence_ms` long (a transcript-side
    backstop when background noise defeats silence detection), each shrunk by `keep_pad_ms` on both sides; filler
    words; abandoned takes; dead air before the first and after the last word. Kept words are never cut into.
    """
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    options = options or CutOptions()
    indexed_words = sorted(enumerate(words), key=lambda pair: (pair[1].start_ms, pair[1].end_ms, pair[0]))
    words = [w for _, w in indexed_words]
    orig_to_sorted = {orig_i: pos for pos, (orig_i, _) in enumerate(indexed_words)}
    drop: set[int] = set()
    cuts: list[tuple[int, int, str]] = []
    if options.remove_fillers:
        if filler_spans is not None:
            for a_i, b_i in filler_spans:
                mapped = [orig_to_sorted[k] for k in range(a_i, b_i) if k in orig_to_sorted]
                if not mapped:
                    continue
                drop.update(mapped)
                cuts.append((words[min(mapped)].start_ms, words[max(mapped)].end_ms, "filler"))
        else:
            for i, w in enumerate(words):
                if is_filler(w):
                    drop.add(i)
                    cuts.append((w.start_ms, w.end_ms, "filler"))
    if options.remove_retakes:
        for i, j in find_retakes(words):
            drop.update(range(i, j))
            cuts.append((words[i].start_ms, words[j].start_ms, "retake"))
    kept = [w for i, w in enumerate(words) if i not in drop]
    pad = options.keep_pad_ms
    if options.remove_silences:
        gaps = list(silences)
        if kept:
            gaps.append((0, kept[0].start_ms))
            gaps.extend((a.end_ms, b.start_ms) for a, b in zip(kept, kept[1:], strict=False))
            gaps.append((kept[-1].end_ms, duration_ms))
        for start, end in gaps:
            lead, tail = start <= 0, end >= duration_ms
            a = start if lead else start + pad
            b = end if tail else end - pad
            if end - start >= options.min_silence_ms and b > a:
                cuts.append((a, b, "lead" if lead else "tail" if tail else "silence"))
    protect = [(w.start_ms, w.end_ms) for w in kept]
    removals = _merge(_subtract(_merge(cuts), protect))
    keep: list[tuple[int, int]] = []
    cursor = 0
    for start, end, _ in removals:
        if start > cursor:
            keep.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < duration_ms:
        keep.append((cursor, duration_ms))

    def has_speech(a: int, b: int) -> bool:
        return any(w.start_ms < b and w.end_ms > a for w in kept)

    keep = [(a, b) for a, b in keep if b - a >= options.min_segment_ms or has_speech(a, b)]
    if not keep:  # nothing survived (e.g. a silent clip): keep the whole source rather than emit nothing
        keep = [(0, duration_ms)]
    segments: list[Segment] = []
    out = 0
    for a, b in keep:
        segments.append(Segment(a, b, out))
        out += b - a
    return Edl(duration_ms, tuple(segments), tuple(Removal(a, b, r) for a, b, r in removals))


def limit_edl(edl: Edl, max_ms: int) -> Edl:
    """Keep at most `max_ms` of output: segments past the limit are dropped and the last one is shortened.
    The cut-off source range is recorded as a "length" removal."""
    if edl.duration_ms <= max_ms:
        return edl
    segments: list[Segment] = []
    left = max_ms
    for s in edl.segments:
        if left <= 0:
            break
        take = min(s.duration_ms, left)
        segments.append(Segment(s.src_start_ms, s.src_start_ms + take, s.out_start_ms))
        left -= take
    cut_from = segments[-1].src_end_ms if segments else 0
    removals = [r for r in edl.removals if r.end_ms <= cut_from]
    removals.append(Removal(cut_from, edl.source_duration_ms, "length"))
    return Edl(edl.source_duration_ms, tuple(segments), tuple(removals))


def _complement(duration_ms: int, kept: Sequence[tuple[int, int]], old: Sequence[Removal]) -> tuple[Removal, ...]:
    """Describe uncovered source time, retaining old removal reasons where they apply."""
    if duration_ms <= 0:
        return ()
    merged: list[list[int]] = []
    for a, b in sorted((max(0, a), min(duration_ms, b)) for a, b in kept if min(duration_ms, b) > max(0, a)):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    removals = sorted(
        (max(0, r.start_ms), min(duration_ms, r.end_ms), i, r.reason)
        for i, r in enumerate(old)
        if min(duration_ms, r.end_ms) > max(0, r.start_ms)
    )
    coords = {0, duration_ms}
    for a, b in merged:
        coords.update((a, b))
    for a, b, _, _ in removals:
        coords.update((a, b))
    out: list[Removal] = []
    active: list[tuple[int, int, str]] = []
    j = k = 0
    edges = sorted(coords)
    for a, b in zip(edges, edges[1:], strict=False):
        while j < len(removals) and removals[j][0] <= a:
            _, end, index, reason = removals[j]
            heapq.heappush(active, (index, end, reason))
            j += 1
        while active and active[0][1] <= a:
            heapq.heappop(active)
        while k < len(merged) and merged[k][1] <= a:
            k += 1
        if k < len(merged) and merged[k][0] <= a:
            continue
        reason = active[0][2] if active else "snap"
        if out and out[-1].end_ms == a and out[-1].reason == reason:
            out[-1] = Removal(out[-1].start_ms, b, reason)
        else:
            out.append(Removal(a, b, reason))
    return tuple(out)


def snap_edl(edl: Edl, fps: float) -> Edl:
    """Move every cut onto the source frame grid so the video and audio of each segment have the same length."""
    if fps <= 0:
        return edl
    frame = 1000 / fps

    def snap(ms: int) -> int:
        if ms >= edl.source_duration_ms:  # the end of the file is a valid cut point as it is
            return edl.source_duration_ms
        # Integer milliseconds must not round a start past its selected video frame.
        return min(edl.source_duration_ms, math.floor(round(ms / frame) * frame))

    segments: list[Segment] = []
    out = 0
    previous = None
    for s in edl.segments:
        a, b = snap(s.src_start_ms), snap(s.src_end_ms)
        if segments and previous is not None and previous.src_end_ms <= s.src_start_ms and a < segments[-1].src_end_ms:
            a = segments[-1].src_end_ms
        # Integer milliseconds can represent one frame as floor(frame), such as 33 ms at 30 fps.
        if b - a < max(1, int(frame)):
            continue
        segments.append(Segment(a, b, out))
        out += b - a
        previous = s
    final = tuple(segments) or edl.segments
    return Edl(
        edl.source_duration_ms,
        final,
        _complement(edl.source_duration_ms, [(s.src_start_ms, s.src_end_ms) for s in final], edl.removals),
    )


def to_output_ms(edl: Edl, src_ms: int) -> int | None:
    """Output time for a source instant, or None when that instant was cut."""
    for s in edl.segments:
        if s.src_start_ms <= src_ms < s.src_end_ms:
            return s.out_start_ms + src_ms - s.src_start_ms
    return None


def remap_words_indexed(edl: Edl, words: Sequence[Word]) -> list[tuple[int, Word]]:
    """`remap_words` that also returns each surviving word's index in `words`, to carry per-word labels along."""
    out: list[tuple[int, Word]] = []
    for i, w in enumerate(words):
        mid = (w.start_ms + w.end_ms) // 2
        seg = next((s for s in edl.segments if s.src_start_ms <= mid < s.src_end_ms), None)
        if seg is None:
            continue
        start = seg.out_start_ms + max(w.start_ms, seg.src_start_ms) - seg.src_start_ms
        end = seg.out_start_ms + min(w.end_ms, seg.src_end_ms) - seg.src_start_ms
        if out and start < out[-1][1].end_ms:
            start = out[-1][1].end_ms
        out.append((i, Word(w.text, start, max(start + 1, end))))
    return out


def remap_words(edl: Edl, words: Sequence[Word]) -> list[Word]:
    """Words that survive the cut, re-timed to the output. A word is kept when its midpoint is kept."""
    return [w for _, w in remap_words_indexed(edl, words)]


# ---------- auto-zoom ----------

EMPHASIS_WORDS = frozenset(
    {
        "never", "always", "best", "worst", "secret", "biggest", "only", "every", "everything", "nothing",
        "huge", "massive", "important", "key", "stop", "must", "free", "first", "last", "really", "actually",
        "incredible", "amazing", "crazy", "insane", "literally", "exactly", "mistake", "truth", "problem",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Zoom:
    """Hold `scale` over [start_ms, end_ms) of the output; `ease_ms` ramps in from the previous level."""

    start_ms: int
    end_ms: int
    scale: float
    ease_ms: int = 0
    from_scale: float = 1.0
    style: str = "smooth"


# Punch-in styles: how long the ramp takes (None = the whole punch) and the ffmpeg curve over progress `{p}` in 0..1.
ZOOM_STYLES: dict[str, tuple[int | None, str]] = {
    "smooth": (140, "({p}*{p}*(3-2*{p}))"),
    "linear": (140, "{p}"),
    "expo": (220, "((1-pow(2,-10*{p}))/(1-pow(2,-10)))"),
    "crash": (40, "{p}"),
    "pulse": (None, "sin(PI*{p})"),  # rises and falls back inside the punch
    "drift": (None, "{p}"),  # creeps in slowly over the whole punch
}


def _emphasis(word: Word) -> float:
    text = word.text.strip()
    core = _norm(text)
    score = 0.0
    if core in EMPHASIS_WORDS:
        score += 2.0
    if re.search(r"\d", text):
        score += 2.0
    if text.endswith("!"):
        score += 1.5
    if len(core) >= 9:
        score += 1.0
    if text.isupper() and len(core) > 1:
        score += 1.0
    return score


def plan_zooms(
    edl: Edl,
    words: Sequence[Word],
    jump_scale: float = 1.08,
    punch_scale: float = 1.16,
    punch_ms: int = 1300,
    min_spacing_ms: int = 3500,
    ease_ms: int | None = None,
    style: str = "smooth",
) -> list[Zoom]:
    """Deterministic zoom track for the output timeline.

    Every jump cut alternates the framing between 1.0 and `jump_scale`, which hides the cut the way an editor would.
    On top of that, the strongest emphasis words (numbers, superlatives, exclamations) get a short eased punch-in to
    `punch_scale`, at most one per `min_spacing_ms`. `words` are output-timed (see remap_words).
    `style` picks the punch curve from ZOOM_STYLES; `ease_ms` overrides its ramp length.
    """
    if style not in ZOOM_STYLES:
        raise ValueError(f"unknown zoom style {style!r}; choose one of {', '.join(ZOOM_STYLES)}")
    style_ease = ZOOM_STYLES[style][0]
    ramp = ease_ms if ease_ms is not None else (punch_ms if style_ease is None else style_ease)
    base: list[Zoom] = []
    for i, s in enumerate(edl.segments):
        base.append(Zoom(s.out_start_ms, s.out_start_ms + s.duration_ms, 1.0 if i % 2 == 0 else jump_scale))
    candidates = sorted(
        ((score, w) for w in words if (score := _emphasis(w)) >= 2.0), key=lambda t: (-t[0], t[1].start_ms)
    )
    punches: list[Zoom] = []
    total = edl.duration_ms
    for _, w in candidates:
        start = w.start_ms
        if start < 1500 or start + 400 > total:  # leave the hook and the ending alone
            continue
        if any(abs(start - p.start_ms) < min_spacing_ms for p in punches):
            continue
        level = next((z.scale for z in base if z.start_ms <= start < z.end_ms), 1.0)
        punches.append(Zoom(start, min(total, start + punch_ms), punch_scale, ramp, level, style))
    punches.sort(key=lambda z: z.start_ms)
    # Punches override the base track where they overlap it.
    out: list[Zoom] = []
    for z in base:
        cursor = z.start_ms
        for p in punches:
            if p.end_ms <= cursor or p.start_ms >= z.end_ms:
                continue
            if p.start_ms > cursor:
                out.append(Zoom(cursor, p.start_ms, z.scale))
            cursor = max(cursor, min(p.end_ms, z.end_ms))
        if cursor < z.end_ms:
            out.append(Zoom(cursor, z.end_ms, z.scale))
    out.extend(punches)
    out.sort(key=lambda z: z.start_ms)
    return [z for z in out if z.end_ms > z.start_ms]


def zoom_expression(zooms: Sequence[Zoom]) -> str:
    """An ffmpeg expression in `it` (seconds) giving the zoom factor for zoompan; 1 outside every zoom."""
    terms = []
    for z in zooms:
        if abs(z.scale - 1.0) < 1e-6:
            continue
        a, b = z.start_ms / 1000, z.end_ms / 1000
        amount = f"{z.scale - 1:.4f}"
        if z.ease_ms > 0:
            ramp = f"min(1,(it-{a:.3f})/{z.ease_ms / 1000:.3f})"
            curve = ZOOM_STYLES.get(z.style, ZOOM_STYLES["smooth"])[1].format(p=ramp)
            amount = f"({z.from_scale - 1:.4f}+{z.scale - z.from_scale:.4f}*{curve})"
        terms.append(f"between(it,{a:.3f},{b - 0.0005:.4f})*{amount}")
    return "1" if not terms else "1+" + "+".join(terms)
