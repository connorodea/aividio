"""Caption cue planning and SRT output."""

import re
from dataclasses import dataclass

MAX_WORDS = 4
MIN_CUE_MS = 300


@dataclass(frozen=True)
class Cue:
    text: str
    start_ms: int
    duration_ms: int
    # (word, start_ms, end_ms) per word when speech recognition timed them; None means estimate from the cue.
    words: tuple[tuple[str, int, int], ...] | None = None


def chunk_words(sentence: str, max_words: int = MAX_WORDS) -> list[str]:
    words = sentence.split()
    if not words:
        return []
    n = -(-len(words) // max_words)
    size = -(-len(words) // n)  # balanced chunks, never a 1-word tail when avoidable
    return [" ".join(words[i : i + size]) for i in range(0, len(words), size)]


def _weight(text: str) -> int:
    return max(1, len(re.sub(r"[^\w]", "", text)))


def cues_for_sentence(sentence: str, start_ms: int, duration_ms: int, max_words: int = MAX_WORDS) -> list[Cue]:
    """Split one spoken sentence into cues; time is shared by character weight.

    Cues are contiguous and exactly cover [start_ms, start_ms + duration_ms).
    """
    chunks = chunk_words(sentence, max_words)
    if not chunks:
        return []
    weights = [_weight(c) for c in chunks]
    total = sum(weights)
    cues: list[Cue] = []
    cursor = start_ms
    acc = 0
    for chunk, w in zip(chunks, weights, strict=True):
        acc += w
        end = start_ms + round(duration_ms * acc / total)
        cues.append(Cue(chunk, cursor, max(1, end - cursor)))
        cursor = end
    return cues


def merge_short(cues: list[Cue], min_ms: int = MIN_CUE_MS) -> list[Cue]:
    out: list[Cue] = []
    for cue in cues:
        if out and cue.duration_ms < min_ms and out[-1].start_ms + out[-1].duration_ms == cue.start_ms:
            prev = out.pop()
            cue = Cue(f"{prev.text} {cue.text}", prev.start_ms, prev.duration_ms + cue.duration_ms)
        out.append(cue)
    return out


def srt_timestamp(ms: int) -> str:
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(cues: list[Cue]) -> str:
    blocks = [
        f"{i}\n{srt_timestamp(c.start_ms)} --> {srt_timestamp(c.start_ms + c.duration_ms)}\n{c.text}\n"
        for i, c in enumerate(cues, start=1)
    ]
    return "\n".join(blocks)


def vtt_timestamp(ms: int) -> str:
    return srt_timestamp(ms).replace(",", ".")


def _vtt_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_vtt(cues: list[Cue]) -> str:
    blocks = [
        f"{vtt_timestamp(c.start_ms)} --> {vtt_timestamp(c.start_ms + c.duration_ms)}\n{_vtt_text(c.text)}\n"
        for c in cues
    ]
    return "WEBVTT\n\n" + "\n".join(blocks)
