"""Edit media by editing its transcript.

An edit is a list of operations on the words of the *source* transcript. They are numbered once, when the media is
transcribed, and keep their numbers however many edits come first, so operations never shift each other and an agent
can plan several at once. Each operation changes the cut: a list of source ranges (spans) in the order they play.
Deleting words removes the span of time they cover, to the middle of the silence on each side, so a cut never lands in
the middle of a sound. Moving words cuts their span out and puts it back before another word. Filler and silence
removal find their ranges the same way and subtract them. The result is an `Edl`, the same cut the caption pipeline
renders, so one renderer serves both.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.edit_ops import Edl, Removal, Segment, Word, is_filler
from video_studio.studio.transcript import edited_indices

Span = tuple[int, int]
MIN_SPAN_MS = 1


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DeleteWords(_Op):
    """Cut words `from_word` to `to_word` (both included)."""

    op: Literal["delete_words"]
    from_word: int = Field(ge=0)
    to_word: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> DeleteWords:
        if self.to_word < self.from_word:
            raise ValueError("to_word must not be before from_word")
        return self


class KeepWords(_Op):
    """Keep words `from_word` to `to_word` (both included) and cut everything else."""

    op: Literal["keep_words"]
    from_word: int = Field(ge=0)
    to_word: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> KeepWords:
        if self.to_word < self.from_word:
            raise ValueError("to_word must not be before from_word")
        return self


class DeleteRange(_Op):
    """Cut a range of the source media, in milliseconds from its start."""

    op: Literal["delete_range"]
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> DeleteRange:
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be after start_ms")
        return self


class KeepRange(_Op):
    """Keep a range of the source media, in milliseconds from its start, and cut everything else."""

    op: Literal["keep_range"]
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> KeepRange:
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be after start_ms")
        return self


class MoveWords(_Op):
    """Play words `from_word` to `to_word` before word `before_word`, or last when `before_word` is left out."""

    op: Literal["move_words"]
    from_word: int = Field(ge=0)
    to_word: int = Field(ge=0)
    before_word: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> MoveWords:
        if self.to_word < self.from_word:
            raise ValueError("to_word must not be before from_word")
        return self


class RemoveFillers(_Op):
    """Cut filler words (um, uh, er, hmm ...) and any extra words named in `words`."""

    op: Literal["remove_fillers"]
    words: list[str] = Field(default_factory=list, max_length=50)


class RemoveSilences(_Op):
    """Shorten every pause of at least `min_silence_ms` between words to `keep_ms`."""

    op: Literal["remove_silences"]
    min_silence_ms: int = Field(default=700, ge=200, le=10_000)
    keep_ms: int = Field(default=250, ge=0, le=2000)

    @model_validator(mode="after")
    def _shorter(self) -> RemoveSilences:
        if self.keep_ms >= self.min_silence_ms:
            raise ValueError("keep_ms must be less than min_silence_ms")
        return self


class Reset(_Op):
    """Put the whole source back, as it was before any edit."""

    op: Literal["reset"]


EditOp = Annotated[
    DeleteWords | KeepWords | DeleteRange | KeepRange | MoveWords | RemoveFillers | RemoveSilences | Reset,
    Field(discriminator="op"),
]


OPS = (
    "delete_words",
    "keep_words",
    "delete_range",
    "keep_range",
    "move_words",
    "remove_fillers",
    "remove_silences",
    "reset",
)


class TextEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ops: list[EditOp] = Field(min_length=1, max_length=200)
    label: str | None = Field(default=None, max_length=200)


def whole(duration_ms: int) -> Edl:
    return to_edl([(0, duration_ms)], duration_ms)


def spans_of(edl: Edl) -> list[Span]:
    return [(s.src_start_ms, s.src_end_ms) for s in edl.segments]


def to_edl(spans: Sequence[Span], duration_ms: int, reason: str = "edit") -> Edl:
    """The cut as an Edl: segments in play order, and the source time no segment covers as removals."""
    merged: list[Span] = []
    for a, b in spans:
        if b - a < MIN_SPAN_MS:
            continue
        if merged and merged[-1][1] == a:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    segments: list[Segment] = []
    out = 0
    for a, b in merged:
        segments.append(Segment(a, b, out))
        out += b - a
    covered = sorted(merged)
    removals: list[Removal] = []
    cursor = 0
    for a, b in covered:
        if a > cursor:
            removals.append(Removal(cursor, a, reason))
        cursor = max(cursor, b)
    if cursor < duration_ms:
        removals.append(Removal(cursor, duration_ms, reason))
    return Edl(duration_ms, tuple(segments), tuple(removals))


def _remove(spans: Sequence[Span], a: int, b: int) -> list[Span]:
    out: list[Span] = []
    for s, e in spans:
        if e <= a or s >= b:
            out.append((s, e))
            continue
        if s < a:
            out.append((s, a))
        if e > b:
            out.append((b, e))
    return out


def _keep_only(spans: Sequence[Span], a: int, b: int) -> list[Span]:
    return [(max(s, a), min(e, b)) for s, e in spans if min(e, b) - max(s, a) >= MIN_SPAN_MS]


def _move(spans: Sequence[Span], a: int, b: int, before_ms: int | None) -> list[Span]:
    taken = [(max(s, a), min(e, b)) for s, e in spans if min(e, b) - max(s, a) >= MIN_SPAN_MS]
    rest = _remove(spans, a, b)
    if before_ms is None:
        return rest + taken
    if a <= before_ms < b:
        raise ValueError("before_word is inside the words being moved")
    out: list[Span] = []
    placed = False
    for s, e in rest:
        if not placed and s <= before_ms < e:
            out.extend([(s, before_ms), *taken, (before_ms, e)])
            placed = True
        else:
            out.append((s, e))
    if not placed:
        raise ValueError("before_word is not in the current cut")
    return out


def _check_words(words: Sequence[Word], *indexes: int) -> None:
    for i in indexes:
        if i >= len(words):
            raise ValueError(f"word {i} does not exist: the transcript has {len(words)} words (0 to {len(words) - 1})")


def _region(words: Sequence[Word], first: int, last: int, duration_ms: int) -> Span:
    """The time covered by words first..last, widened to the middle of the silence on each side."""
    start = 0 if first == 0 else min(words[first].start_ms, (words[first - 1].end_ms + words[first].start_ms) // 2)
    end = (
        duration_ms
        if last == len(words) - 1
        else max(words[last].end_ms, (words[last].end_ms + words[last + 1].start_ms) // 2)
    )
    return start, min(end, duration_ms)


def _kept_mask(words: Sequence[Word], spans: Sequence[Span]) -> list[bool]:
    return [any(s <= (w.start_ms + w.end_ms) // 2 < e for s, e in spans) for w in words]


def apply_ops(ops: Sequence[_Op], words: Sequence[Word], current: Edl | None, duration_ms: int) -> Edl:
    """The cut after `ops`, applied in order to `current` (the whole source when None).

    Raises ValueError, naming the operation, for a word that does not exist or an edit that would cut everything."""
    spans = spans_of(current) if current is not None else [(0, duration_ms)]
    for n, op in enumerate(ops, 1):
        try:
            spans = _apply_one(op, words, spans, duration_ms)
        except ValueError as exc:
            raise ValueError(f"operation {n} ({op.op}): {exc}") from exc
        if not spans:
            raise ValueError(f"operation {n} ({op.op}) would cut everything; nothing would be left to play")
    return to_edl(spans, duration_ms)


def _apply_one(op: _Op, words: Sequence[Word], spans: list[Span], duration_ms: int) -> list[Span]:
    if isinstance(op, Reset):
        return [(0, duration_ms)]
    if isinstance(op, DeleteRange):
        return _remove(spans, op.start_ms, min(op.end_ms, duration_ms))
    if isinstance(op, KeepRange):
        return _keep_only(spans, op.start_ms, min(op.end_ms, duration_ms))
    if isinstance(op, DeleteWords | KeepWords):
        _check_words(words, op.from_word, op.to_word)
        a, b = _region(words, op.from_word, op.to_word, duration_ms)
        return _remove(spans, a, b) if isinstance(op, DeleteWords) else _keep_only(spans, a, b)
    if isinstance(op, MoveWords):
        _check_words(words, op.from_word, op.to_word, *([op.before_word] if op.before_word is not None else []))
        a, b = _region(words, op.from_word, op.to_word, duration_ms)
        before = None
        if op.before_word is not None:
            before = _region(words, op.before_word, op.before_word, duration_ms)[0]
            word = words[op.before_word]
            midpoint = (word.start_ms + word.end_ms) // 2
            target = next(((s, e) for s, e in spans if s <= midpoint < e), None)
            if target is None:
                raise ValueError("before_word is not in the current cut")
            before = max(before, target[0])
        return _move(spans, a, b, before)
    if isinstance(op, RemoveFillers):
        extra = {w.strip().lower().strip(".,!?") for w in op.words}
        for i, w in enumerate(words):
            if is_filler(w) or w.text.strip().lower().strip(".,!?") in extra:
                a, b = _region(words, i, i, duration_ms)
                spans = _remove(spans, a, b)
        return spans
    if isinstance(op, RemoveSilences):
        kept = _kept_mask(words, spans)
        half = op.keep_ms // 2
        for i in range(len(words) - 1):
            gap = words[i + 1].start_ms - words[i].end_ms
            if kept[i] and kept[i + 1] and gap >= op.min_silence_ms:
                spans = _remove(spans, words[i].end_ms + half, words[i + 1].start_ms - half)
        return spans
    raise ValueError(f"unknown operation {op!r}")


def _runs(indexes: Sequence[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    for i in indexes:
        if runs and runs[-1][1] == i - 1:
            runs[-1] = (runs[-1][0], i)
        else:
            runs.append((i, i))
    return runs


def _excerpt(words: Sequence[Word], first: int, last: int, limit: int = 160) -> str:
    text = " ".join(w.text for w in words[first : last + 1])
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe(words: Sequence[Word], before: Edl, after: Edl) -> dict:
    """What a change did, for the person or agent who asked for it: the words cut or put back (as runs, with their
    text and source times), whether the order changed, and the new length. Everything here is computed from the two
    cuts, not from the operations, so it is true whatever produced them."""
    was, now = edited_indices(before, words), edited_indices(after, words)
    was_present, now_present = set(was), set(now)
    gone = sorted(was_present - now_present)
    back = sorted(now_present - was_present)
    common_was = [i for i in was if i in now_present]
    common_now = [i for i in now if i in was_present]
    return {
        "duration_ms_before": before.duration_ms,
        "duration_ms_after": after.duration_ms,
        "changed_ms": after.duration_ms - before.duration_ms,
        "words_before": len(was),
        "words_after": len(now),
        "removed": [
            {
                "from_word": a,
                "to_word": b,
                "start_ms": words[a].start_ms,
                "end_ms": words[b].end_ms,
                "text": _excerpt(words, a, b),
            }
            for a, b in _runs(gone)
        ],
        "restored": [
            {
                "from_word": a,
                "to_word": b,
                "start_ms": words[a].start_ms,
                "end_ms": words[b].end_ms,
                "text": _excerpt(words, a, b),
            }
            for a, b in _runs(back)
        ],
        "order_changed": common_was != common_now,
        "order": [{"from_word": a, "to_word": b} for a, b in _runs(now)] if common_was != common_now else None,
        "segments_before": len(before.segments),
        "segments_after": len(after.segments),
    }


def slice_edl(edl: Edl, start_ms: int, end_ms: int) -> Edl:
    """The part of a cut that plays between two output times, as a cut of the same source."""
    spans: list[Span] = []
    for s in edl.segments:
        lo, hi = max(start_ms, s.out_start_ms), min(end_ms, s.out_start_ms + s.duration_ms)
        if hi - lo >= MIN_SPAN_MS:
            shift = s.src_start_ms - s.out_start_ms
            spans.append((lo + shift, hi + shift))
    return to_edl(spans, edl.source_duration_ms)


def remap_after_splice(edl: Edl, start_ms: int, end_ms: int, new_length_ms: int, new_duration_ms: int) -> Edl:
    """A cut of the old media as a cut of the media after [start_ms, end_ms) was replaced by `new_length_ms` of new
    sound. What the cut played of the old phrase plays the new phrase once; the rest after it moves by the change."""
    delta = new_length_ms - (end_ms - start_ms)
    spans: list[Span] = []
    phrase_placed = False
    for s, e in spans_of(edl):
        if s < start_ms:
            spans.append((s, min(e, start_ms)))
        if e > start_ms and s < end_ms and not phrase_placed:
            spans.append((start_ms, start_ms + new_length_ms))
            phrase_placed = True
        if e > end_ms:
            spans.append((max(s, end_ms) + delta, e + delta))
    return to_edl(spans, new_duration_ms)
