"""Convert a Studio transcript.json to OpenMontage subtitle_gen input on stdout.

Use the finished caption job transcript or a project transcript exported with
edited=true at the matching edit revision. Each word gets its own cue. To
produce timed subtitles, pass the request to OpenMontage SubtitleGen.execute
with format set to srt or vtt. Its formatter rounds to milliseconds. The
RemotionCaptionBurn segments adapter truncates some word times (e.g. 1001 ms)
and its FFmpeg fallback groups words across pauses; use the generated SRT
directly in a subtitle player or FFmpeg subtitle filter for exact cue times.

Example:
    python scripts/export_openmontage_captions.py job/transcript.json > subtitle-input.json
"""

import argparse
import json
import sys
from itertools import groupby
from pathlib import Path


def subtitle_input(transcript: dict) -> dict:
    if not isinstance(transcript, dict) or not isinstance(transcript.get("words"), list):
        raise ValueError("expected a Studio transcript with a words array")

    if transcript.get("edited") is False:
        raise ValueError("export the project transcript with edited=true for the matching cut")
    rows = transcript["words"]
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("text"), str) or not row["text"].strip():
            raise ValueError(f"word {index} needs text")
        start, end = row.get("start_ms"), row.get("end_ms")
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            raise ValueError(f"word {index} needs integer start_ms and end_ms with 0 <= start_ms < end_ms")
        if index and start < rows[index - 1]["end_ms"]:
            raise ValueError(f"word {index} overlaps or precedes the previous word")

    segments = []
    for speaker, turn in groupby(rows, key=lambda row: row.get("speaker")):
        words = [{"word": row["text"], "start": row["start_ms"] / 1000, "end": row["end_ms"] / 1000} for row in turn]
        segments.append(
            {
                **({"speaker": speaker} if speaker is not None else {}),
                "text": " ".join(word["word"] for word in words),
                "start": words[0]["start"],
                "end": max(word["end"] for word in words),
                "words": words,
            }
        )
    # SubtitleGen flattens all segments before grouping. One word per cue keeps
    # pauses silent and prevents a cue from spanning two speakers.
    return {"segments": segments, "format": "json", "max_words_per_cue": 1}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transcript", type=Path, help="Studio transcript JSON with output-timeline word timings")
    args = parser.parse_args()
    try:
        request = subtitle_input(json.loads(args.transcript.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    json.dump(request, sys.stdout, ensure_ascii=False, indent=2)
    print()


if __name__ == "__main__":
    main()
