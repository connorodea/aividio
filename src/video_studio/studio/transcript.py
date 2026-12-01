"""A transcript with word timings, and its text formats: txt, srt, vtt and json.

Words keep the numbering they have in the source transcript (`index`). Every edit names words by that number, so edits
never shift each other. An edited transcript is the same words in the order and at the times the cut gives them.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from video_studio.edit_ops import Edl, Word

SENTENCE_END = (".", "?", "!", "…")
MAX_CUE_CHARS, MAX_CUE_MS, CUE_GAP_MS = 42, 6000, 900
PARAGRAPH_GAP_MS, PARAGRAPH_CHARS = 1500, 450
FORMATS = {
    "txt": "text/plain; charset=utf-8",
    "srt": "application/x-subrip",
    "vtt": "text/vtt; charset=utf-8",
    "json": "application/json",
}


@dataclass(frozen=True)
class Transcript:
    words: tuple[Word, ...]
    language: str | None = None
    model: str | None = None
    speaker_labels: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        if self.speaker_labels is not None and (
            len(self.speaker_labels) != len(self.words)
            or any(type(label) is not int or label < 0 for label in self.speaker_labels)
        ):
            raise ValueError("speaker labels must contain one nonnegative integer per word")

    @property
    def duration_ms(self) -> int:
        return self.words[-1].end_ms if self.words else 0

    def to_json(self) -> dict:
        return {
            "language": self.language,
            "model": self.model,
            **({"speaker_labels": list(self.speaker_labels)} if self.speaker_labels is not None else {}),
            "words": [[w.text, w.start_ms, w.end_ms] for w in self.words],
        }

    @classmethod
    def from_json(cls, data: dict) -> Transcript:
        return cls(
            tuple(Word(str(t), int(a), int(b)) for t, a, b in data.get("words", [])),
            data.get("language"),
            data.get("model"),
            tuple(data["speaker_labels"]) if data.get("speaker_labels") is not None else None,
        )


def edited_words(edl: Edl, words: Sequence[Word]) -> list[tuple[int, Word]]:
    """(source number, word) for each word the cut keeps, in play order and retimed to the output.

    A word belongs to the segment holding its midpoint, so a word cut in half goes with the larger part."""
    from bisect import bisect_left

    mids = [(w.start_ms + w.end_ms) // 2 for w in words]  # words are in time order, so mids are too
    kept: list[tuple[int, Word]] = []
    for seg in edl.segments:
        for i in range(bisect_left(mids, seg.src_start_ms), bisect_left(mids, seg.src_end_ms)):
            w = words[i]
            start = seg.out_start_ms + max(w.start_ms, seg.src_start_ms) - seg.src_start_ms
            end = seg.out_start_ms + min(w.end_ms, seg.src_end_ms) - seg.src_start_ms
            if kept and start < kept[-1][1].end_ms:
                start = kept[-1][1].end_ms
            kept.append((i, Word(w.text, start, max(start + 1, end))))
    return kept


def edited_indices(edl: Edl, words: Sequence[Word]) -> list[int]:
    """Source word numbers in the order the cut plays them."""
    return [i for i, _ in edited_words(edl, words)]


def _stamp(ms: int, sep: str) -> str:
    h, rest = divmod(max(ms, 0), 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, milli = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{milli:03d}"


def cues(words: Sequence[Word]) -> list[tuple[int, int, str]]:
    """Subtitle cues (start_ms, end_ms, text): a line breaks at a sentence end, a pause, or a length limit."""
    out: list[tuple[int, int, str]] = []
    line: list[Word] = []

    def flush() -> None:
        if line:
            out.append((line[0].start_ms, max(line[-1].end_ms, line[0].start_ms + 1), " ".join(w.text for w in line)))
            line.clear()

    for w in words:
        if line:
            chars = sum(len(x.text) + 1 for x in line) + len(w.text)
            if (
                w.start_ms - line[-1].end_ms >= CUE_GAP_MS
                or w.end_ms - line[0].start_ms > MAX_CUE_MS
                or chars > MAX_CUE_CHARS
            ):
                flush()
        line.append(w)
        if w.text.endswith(SENTENCE_END) and sum(len(x.text) + 1 for x in line) > 20:
            flush()
    flush()
    return out


def srt_from_cues(caption_cues: Sequence[tuple[int, int, str]]) -> str:
    blocks = [f"{n}\n{_stamp(a, ',')} --> {_stamp(b, ',')}\n{text}\n" for n, (a, b, text) in enumerate(caption_cues, 1)]
    return "\n".join(blocks)


def to_srt(words: Sequence[Word]) -> str:
    return srt_from_cues(cues(words))


def to_vtt(words: Sequence[Word]) -> str:
    blocks = [f"{_stamp(a, '.')} --> {_stamp(b, '.')}\n{text}\n" for a, b, text in cues(words)]
    return "WEBVTT\n\n" + "\n".join(blocks)


def paragraphs(words: Sequence[Word]) -> Iterator[list[Word]]:
    """Group words at Studio's natural paragraph breaks without discarding their timestamps."""
    current: list[Word] = []
    chars = 0
    for word in words:
        if current:
            previous = current[-1]
            pause = word.start_ms - previous.end_ms >= PARAGRAPH_GAP_MS
            long_sentence = chars >= PARAGRAPH_CHARS and previous.text.endswith(SENTENCE_END)
            if pause or long_sentence:
                yield current
                current, chars = [], 0
        current.append(word)
        chars += len(word.text) + 1
    if current:
        yield current


def to_txt(words: Sequence[Word]) -> str:
    text = "\n\n".join(" ".join(w.text for w in paragraph) for paragraph in paragraphs(words))
    return text + ("\n" if words else "")


def render(transcript: Transcript, fmt: str, edl: Edl | None = None) -> tuple[str, str]:
    """The transcript, or with `edl` the edited transcript, as (text, content type) in `fmt`."""
    import json

    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; choose one of {', '.join(FORMATS)}")
    if edl is None:
        numbered = list(enumerate(transcript.words))
    else:
        numbered = edited_words(edl, transcript.words)
    words = [w for _, w in numbered]
    if fmt == "txt":
        body = to_txt(words)
    elif fmt == "srt":
        body = to_srt(words)
    elif fmt == "vtt":
        body = to_vtt(words)
    else:
        body = json.dumps(
            {
                "language": transcript.language,
                "edited": edl is not None,
                "duration_ms": words[-1].end_ms if words else 0,
                "words": [
                    {"index": i, "text": w.text, "start_ms": w.start_ms, "end_ms": w.end_ms} for i, w in numbered
                ],
                "cues": [{"start_ms": a, "end_ms": b, "text": t} for a, b, t in cues(words)],
            },
            indent=2,
            ensure_ascii=False,
        )
    return body, FORMATS[fmt]
