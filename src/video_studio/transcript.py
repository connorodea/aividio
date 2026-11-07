"""Transcript of the finished video: output-timeline words, each with a speaker number, grouped into turns."""

from collections.abc import Sequence

from video_studio.edit_ops import Word


def build_transcript(language: str | None, words: Sequence[Word], labels: Sequence[int] | None = None) -> dict:
    """`words` are on the output timeline; `labels` holds one speaker number per word (0 when unknown).

    A turn is a run of consecutive words from one speaker."""
    speaker_of = list(labels) if labels is not None else [0] * len(words)
    if len(speaker_of) != len(words):
        raise ValueError("labels must hold one speaker number per word")
    entries = [
        {"text": w.text, "start_ms": w.start_ms, "end_ms": w.end_ms, "speaker": s}
        for w, s in zip(words, speaker_of, strict=True)
    ]
    turns: list[dict] = []
    for e in entries:
        if turns and turns[-1]["speaker"] == e["speaker"]:
            turns[-1]["end_ms"] = e["end_ms"]
            turns[-1]["text"] += " " + e["text"]
        else:
            turns.append({"speaker": e["speaker"], "start_ms": e["start_ms"], "end_ms": e["end_ms"], "text": e["text"]})
    return {
        "language": language,
        "speakers": len({e["speaker"] for e in entries}),
        "words": entries,
        "turns": turns,
    }
