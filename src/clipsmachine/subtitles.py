"""Build SRT caption files for a clip from word-level timestamps."""

from __future__ import annotations

import math

from .transcribe import Segment


def _fmt(ts: float) -> str:
    # Work in whole milliseconds so 1.9996 s becomes 00:00:02,000, never ",1000".
    total = max(0, round(ts * 1000))
    h, rest = divmod(total, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, ms = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def normalize_cues(cues, lo: float = 0.0, hi: float | None = None):
    """Make cues valid at SRT (millisecond) precision.

    Clamps every cue to [lo, hi], removes overlaps by starting each cue no
    earlier than the previous one ends, and drops empty or zero-length cues.
    Whisper timestamps can overlap slightly and round to equal milliseconds.
    """
    # Round the window inward so no cue can land a millisecond outside it.
    lo_ms = max(0, math.ceil(lo * 1000 - 1e-6))
    hi_ms = None if hi is None else math.floor(hi * 1000 + 1e-6)
    out, prev_end = [], lo_ms
    for start, end, text in sorted(cues, key=lambda c: (c[0], c[1])):
        text = (text or "").strip()
        start_ms = max(round(start * 1000), lo_ms, prev_end)
        end_ms = round(end * 1000)
        if hi_ms is not None:
            end_ms = min(end_ms, hi_ms)
        if not text or end_ms <= start_ms:
            continue
        out.append((start_ms / 1000, end_ms / 1000, text))
        prev_end = end_ms
    return out


def _cues_from_words(segments, clip_start, clip_end, max_words, max_gap):
    """Group words into short caption cues, timed relative to the clip start."""
    words = [w for seg in segments for w in seg.words if w.end > clip_start and w.start < clip_end]
    cues: list[tuple[float, float, str]] = []
    bucket: list = []

    def flush():
        if not bucket:
            return
        start = max(0.0, bucket[0].start - clip_start)
        end = min(clip_end - clip_start, bucket[-1].end - clip_start)
        text = " ".join(w.text.strip() for w in bucket).strip()
        if text and end > start:
            cues.append((start, end, text))

    for w in words:
        if bucket and (len(bucket) >= max_words or w.start - bucket[-1].end > max_gap):
            flush()
            bucket = []
        bucket.append(w)
    flush()
    return cues


def _cues_from_segments(segments, clip_start, clip_end):
    """Fallback when there are no word timestamps: one cue per segment."""
    cues = []
    for seg in segments:
        if seg.end <= clip_start or seg.start >= clip_end:
            continue
        start = max(0.0, seg.start - clip_start)
        end = min(clip_end - clip_start, seg.end - clip_start)
        text = seg.text.strip()
        if text and end > start:
            cues.append((start, end, text))
    return cues


def clip_cues(
    segments: list[Segment],
    clip_start: float,
    clip_end: float,
    max_words: int = 7,
    max_gap: float = 0.8,
) -> list[tuple[float, float, str]]:
    """Return caption cues (rel_start, rel_end, text) for [clip_start, clip_end).

    Prefers word-level timing; falls back to one cue per segment when the clip's
    own segments carry no words. Cues are normalized to valid SRT timing.
    """
    cues = _cues_from_words(segments, clip_start, clip_end, max_words, max_gap)
    if not cues:
        cues = _cues_from_segments(segments, clip_start, clip_end)
    return normalize_cues(cues, 0.0, clip_end - clip_start)


def clip_word_groups(
    segments: list[Segment],
    clip_start: float,
    clip_end: float,
    max_words: int = 5,
    max_gap: float = 0.8,
) -> list[list[tuple[float, float, str]]]:
    """Group words for animated captions.

    Returns a list of groups; each group is a list of (rel_start, rel_end, text)
    words, timed relative to the clip start. One group ≈ one on-screen phrase;
    the renderer highlights each word in turn. Empty if there are no word
    timestamps (caller should fall back to simple cues).
    """
    words = [
        (max(0.0, w.start - clip_start), min(clip_end - clip_start, w.end - clip_start), w.text.strip())
        for seg in segments
        for w in seg.words
        if w.end > clip_start and w.start < clip_end and w.text.strip()
    ]
    groups: list[list[tuple[float, float, str]]] = []
    bucket: list[tuple[float, float, str]] = []
    for w in words:
        if bucket and (len(bucket) >= max_words or w[0] - bucket[-1][1] > max_gap):
            groups.append(bucket)
            bucket = []
        bucket.append(w)
    if bucket:
        groups.append(bucket)
    return groups


def write_srt(cues, srt_path: str) -> int:
    """Write cues to an SRT file (kept as a reusable artifact). Returns count."""
    with open(srt_path, "w", encoding="utf-8") as fh:
        for i, (start, end, text) in enumerate(cues, 1):
            fh.write(f"{i}\n{_fmt(start)} --> {_fmt(end)}\n{text}\n\n")
    return len(cues)
