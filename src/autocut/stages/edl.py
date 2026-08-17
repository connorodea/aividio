from __future__ import annotations

import json
import re
from pathlib import Path

SPECIAL_TOKEN = re.compile(r"^\[_|^\[\[\d+\]\]$")

# tokens that are pure punctuation with no speech: keep for caption text but
# they carry their own timing; fillers are matched on the stripped word text.
PUNCT = set(".,!?;:-—\"'()[]{}")


def load_words(path: Path | str) -> list[dict]:
    """Parse whisper-cli `-ojf` output into a flat list of word dicts.

    Each dict: {"word": str, "start": float (s), "end": float (s)}.
    Skips special control tokens like [_BEG_] and [_TT_130].
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    words: list[dict] = []
    for seg in data.get("transcription", []):
        for tok in seg.get("tokens", []):
            text = tok.get("text", "")
            if SPECIAL_TOKEN.match(text) or text == "":
                continue
            offs = tok.get("offsets", {})
            start_ms = offs.get("from", 0)
            end_ms = offs.get("to", start_ms)
            words.append({
                "word": text,
                "start": start_ms / 1000.0,
                "end": end_ms / 1000.0,
            })
    return words


def is_filler(word: str, filler_words: list[str]) -> bool:
    w = word.strip().strip(".,!?;:").lower()
    return any(f == w or w.startswith(f + "'") for f in filler_words)


def compute_keep_segments(
    words_json: str | Path,
    filler_words: list[str],
    silence_threshold: float,
    max_silence: float,
    min_keep_s: float = 0.5,
) -> list[tuple[float, float]]:
    """Return (start, end) keep-segments in seconds.

    Drops filler words, then groups the remaining speech into segments.
    Gaps longer than `max_silence` start a new segment; shorter gaps are
    bridged. Each kept word gets `silence_threshold` padding on both sides.
    Segments shorter than `min_keep_s` are discarded.
    """
    words = [
        w for w in load_words(words_json)
        if not is_filler(w.get("word", ""), filler_words)
    ]
    if not words:
        return []

    segs: list[tuple[float, float]] = []
    cur_start = words[0]["start"] - silence_threshold
    cur_end = words[0]["end"] + silence_threshold
    for w in words[1:]:
        gap = w["start"] - cur_end
        if gap > max_silence:
            if cur_end - cur_start >= min_keep_s:
                segs.append((cur_start, cur_end))
            cur_start = w["start"] - silence_threshold
            cur_end = w["end"] + silence_threshold
        else:
            cur_end = w["end"] + silence_threshold
    if cur_end - cur_start >= min_keep_s:
        segs.append((cur_start, cur_end))
    # never start before the source begins
    segs = [(max(s, 0.0), e) for s, e in segs]
    return segs
