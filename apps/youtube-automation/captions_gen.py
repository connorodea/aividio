#!/usr/bin/env python3
"""
captions_gen — produce a subtitle track aligned to the narration.

Reads a script JSON (per-chapter narration text) plus the matching
voiceover timing JSON (per-chapter start_s / duration_s) and emits a
valid .srt and .vtt sidecar covering the full narration, so every video
ships with captions.

Sources (``--source``):
  • segment  (default) — no API, no network. For each chapter we take its
                         narration text and its time window
                         [start_s, start_s + duration_s], split the text
                         into readable cues, and distribute timestamps across
                         the window proportionally to each cue's length.
                         Works fully offline.
  • stt                — word-level path: runs Deepgram /listen on the
                         narration mp3 (``--audio``) to get per-word
                         timestamps, then packs words into cues for tighter
                         lip-to-text sync than the proportional segment path.
                         Needs DEEPGRAM_API_KEY; ``--timing`` is not used.
  • whisperx           — word-level, fully local (no API key, no cloud): runs
                         WhisperX (faster-whisper + wav2vec2 forced alignment)
                         on the narration mp3. Equivalent sync quality to
                         Deepgram but free and offline; ``--timing`` is unused.

Chapters are paired between script and timing by ``index`` (the timing is
authoritative for start/duration; the script is authoritative for narration
text). The CTA chapter uses index "cta". Timing chapters with no matching
script narration are skipped gracefully.

Input:  scripts/<slug>/<base>.json
        voiceovers/<slug>/<base>.timing.json
Output: captions/<slug>/<base>.srt  +  captions/<slug>/<base>.vtt

Usage:
    ./captions_gen.py scripts/jung-wisdom/<base>.json \\
        --timing voiceovers/jung-wisdom/<base>.timing.json \\
        --config channels/jung-wisdom/config.yml
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent

# Upper bounds for a single subtitle cue (no lower bounds are enforced).
MAX_CHARS_PER_LINE = 42
MAX_LINES = 2
MAX_CUE_S = 7.0   # no cue lingers longer than this


# ---------------------------------------------------------------------------
# Cue splitting (pure text)
# ---------------------------------------------------------------------------


def split_sentences(text: str) -> list[str]:
    """Split narration into sentences, normalising whitespace.

    Paragraph breaks (\\n) are treated as sentence boundaries too.
    """
    flat = re.sub(r"\s+", " ", text.replace("\n", " ")).strip()
    if not flat:
        return []
    # Split after .!? plus an optional closing quote/paren, keeping the
    # terminator attached to its sentence. Python's re needs a fixed-width
    # lookbehind, so we match the boundary explicitly and split on it.
    parts = re.split(r'(?<=[.!?])(?=\s)|(?<=[.!?][")\'\]])(?=\s)', flat)
    return [p.strip() for p in parts if p.strip()]


def _pack_words(words: list[str], max_chars: int) -> list[str]:
    """Greedily pack words into chunks no longer than max_chars."""
    chunks: list[str] = []
    buf = ""
    for w in words:
        if not buf:
            buf = w
        elif len(buf) + 1 + len(w) <= max_chars:
            buf = f"{buf} {w}"
        else:
            chunks.append(buf)
            buf = w
    if buf:
        chunks.append(buf)
    return chunks


def split_into_cues(text: str, max_chars_per_line: int = MAX_CHARS_PER_LINE,
                    max_lines: int = MAX_LINES) -> list[str]:
    """Break narration text into readable cue strings.

    The text is packed into lines no wider than ``max_chars_per_line`` and
    grouped into cues of at most ``max_lines`` lines, so that wrapping a cue
    with :func:`wrap_cue` at the same width reproduces those lines and every
    rendered line stays within budget. Sentence boundaries start a fresh line
    where possible, keeping cues from straddling unrelated sentences. The
    concatenation of all cues preserves every word in order; a single word
    longer than the line budget is kept intact so no text is lost.
    """
    lines: list[str] = []
    for sentence in split_sentences(text):
        # Each sentence becomes one or more word-packed lines; a new sentence
        # always starts on a new line (so cues read as coherent units).
        lines.extend(_pack_words(sentence.split(), max_chars_per_line))

    cues: list[str] = []
    for i in range(0, len(lines), max_lines):
        cues.append(" ".join(lines[i:i + max_lines]))
    return cues


def wrap_cue(text: str, max_chars: int = MAX_CHARS_PER_LINE,
             max_lines: int = MAX_LINES) -> str:
    """Wrap a cue string onto at most ``max_lines`` lines.

    Lines are balanced by greedy word packing. If the text cannot fit in
    ``max_lines`` lines, the overflow is appended to the last line rather than
    dropped (callers keep cues within budget, so this is a safety net).
    """
    lines = _pack_words(text.split(), max_chars)
    if len(lines) > max_lines:
        head = lines[: max_lines - 1]
        tail = " ".join(lines[max_lines - 1:])
        lines = head + [tail]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Timestamp distribution (pure)
# ---------------------------------------------------------------------------


def distribute_cues(cues: list[str], start_s: float, duration_s: float,
                    max_cue_s: float = MAX_CUE_S) -> list[tuple[float, float, str]]:
    """Place cues inside [start_s, start_s + duration_s].

    Time is allocated proportionally to each cue's character length, so longer
    cues stay on screen longer. The result is a list of
    ``(start, end, text)`` tuples that are:
      • monotonic and non-overlapping (cue[i].end == cue[i+1].start),
      • contained within the chapter window,
      • never longer than ``max_cue_s`` (the window's tail is left blank if the
        proportional share would exceed the cap).
    """
    if not cues or duration_s <= 0:
        return []

    weights = [max(len(c), 1) for c in cues]
    total_w = sum(weights)

    out: list[tuple[float, float, str]] = []
    cursor = start_s
    window_end = start_s + duration_s
    for cue, w in zip(cues, weights, strict=True):
        share = duration_s * (w / total_w)
        end = cursor + min(share, max_cue_s)
        # Never run past the chapter window (float guard).
        end = min(end, window_end)
        out.append((cursor, end, cue))
        cursor = end
    return out


def build_cues(script: dict, timing: dict) -> list[tuple[float, float, str]]:
    """Pair script chapters to timing chapters by index and lay out all cues.

    Timing is authoritative for start/duration; script for narration text.
    The CTA (``index == "cta"``) narration lives under ``script["cta"]``.
    Timing chapters with no matching narration are skipped. The returned list
    spans the whole narration with globally monotonic, non-overlapping cues.
    """
    narration_by_index: dict = {}
    for ch in script.get("chapters", []):
        narration_by_index[ch["index"]] = ch.get("narration", "")
    cta = script.get("cta", {})
    if cta.get("narration"):
        narration_by_index["cta"] = cta["narration"]

    all_cues: list[tuple[float, float, str]] = []
    # Timing drives the ordering; sort by start so output is always monotonic
    # even if the file is out of order.
    chapters = sorted(timing.get("chapters", []), key=lambda c: c.get("start_s", 0.0))
    for ch in chapters:
        narration = narration_by_index.get(ch["index"], "")
        if not (narration or "").strip():
            continue
        cues = split_into_cues(narration)
        placed = distribute_cues(cues, ch["start_s"], ch["duration_s"])
        all_cues.extend(placed)
    return all_cues


# ---------------------------------------------------------------------------
# Word-level (Deepgram STT) — tighter sync than the proportional segment path
# ---------------------------------------------------------------------------


def cues_from_words(words: list[dict], max_chars_per_line: int = MAX_CHARS_PER_LINE,
                    max_lines: int = MAX_LINES, max_cue_s: float = MAX_CUE_S
                    ) -> list[tuple[float, float, str]]:
    """Group word-timestamp dicts (``{text, start, end}``) into word-synced cues.

    A new cue starts when adding the next word would overflow the line budget
    (``max_chars_per_line * max_lines``) or exceed ``max_cue_s``; a sentence-ending
    word closes the current cue. Each cue is stamped by its first word's start and
    last word's end, so cues are inherently monotonic and non-overlapping.
    """
    budget = max_chars_per_line * max_lines
    cues: list[tuple[float, float, str]] = []
    cur: list[dict] = []

    def text_of(ws: list[dict]) -> str:
        return " ".join((w.get("text") or "").strip() for w in ws if (w.get("text") or "").strip())

    def flush() -> None:
        if cur:
            cues.append((float(cur[0]["start"]), float(cur[-1]["end"]), text_of(cur)))
            cur.clear()

    for w in words:
        wt = (w.get("text") or "").strip()
        if not wt:
            continue
        if cur:
            candidate_len = len(text_of(cur)) + 1 + len(wt)
            dur = float(w["end"]) - float(cur[0]["start"])
            if candidate_len > budget or dur > max_cue_s:
                flush()
        cur.append(w)
        if wt[-1] in ".!?":
            flush()
    flush()
    return cues


def transcribe_deepgram(audio_path: Path, model: str = "nova-2") -> list[dict]:
    """Transcribe a narration file via Deepgram /listen → ``[{text, start, end}]``."""
    api_key = os.environ.get("DEEPGRAM_API_KEY")
    if not api_key:
        raise SystemExit("DEEPGRAM_API_KEY not set in .env (needed for --source stt)")
    url = (f"https://api.deepgram.com/v1/listen?model={model}"
           "&smart_format=true&punctuate=true")
    req = urllib.request.Request(
        url, method="POST", data=Path(audio_path).read_bytes(),
        headers={"Authorization": f"Token {api_key}", "Content-Type": "audio/mpeg"},
    )
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    words = (data.get("results", {}).get("channels", [{}])[0]
             .get("alternatives", [{}])[0].get("words", []))
    return [
        {"text": w.get("punctuated_word") or w.get("word", ""),
         "start": float(w["start"]), "end": float(w["end"])}
        for w in words
    ]


def transcribe_whisperx(audio_path: Path, model: str = "base.en",
                        device: str = "cpu", compute_type: str = "int8") -> list[dict]:
    """Transcribe via WhisperX → word-level ``[{text, start, end}]`` (local, no API).

    WhisperX chains faster-whisper (transcription) with a wav2vec2 forced
    aligner to produce per-word timestamps — no API key, no cloud; only the
    first run downloads the models. Lazy-imported so every other stage keeps
    working without the heavy optional dependency installed.
    """
    try:
        import whisperx  # noqa: PLC0415 — heavy optional dep
    except ImportError as exc:
        raise SystemExit(
            "whisperx is not installed. Install it with:\n"
            "  pip install whisperx\n"
            "(pulls torch + faster-whisper + ctranslate2 on first run)"
        ) from exc

    audio = str(audio_path)
    model_obj = whisperx.load_model(model, device, compute_type=compute_type)
    result = model_obj.transcribe(audio, batch_size=8)
    align_model, metadata = whisperx.load_align_model(
        language_code=result.get("language", "en"), device=device
    )
    aligned = whisperx.align(result.get("segments", []), align_model, metadata, audio, device)
    segments = aligned.get("segments", []) if isinstance(aligned, dict) else aligned

    words: list[dict] = []
    for seg in segments:
        for w in seg.get("words", []):
            text = (w.get("text") or w.get("word") or "").strip()
            if not text:
                continue
            words.append({"text": text, "start": float(w["start"]), "end": float(w["end"])})
    return words


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _hms(seconds: float) -> tuple[int, int, int, int]:
    if seconds < 0:
        seconds = 0.0
    millis_total = int(round(seconds * 1000))
    ms = millis_total % 1000
    secs_total = millis_total // 1000
    s = secs_total % 60
    m = (secs_total // 60) % 60
    h = secs_total // 3600
    return h, m, s, ms


def format_srt_ts(seconds: float) -> str:
    """Seconds -> 'HH:MM:SS,mmm' (SRT uses a comma before millis)."""
    h, m, s, ms = _hms(seconds)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_vtt_ts(seconds: float) -> str:
    """Seconds -> 'HH:MM:SS.mmm' (VTT uses a dot before millis)."""
    h, m, s, ms = _hms(seconds)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def render_srt(cues: list[tuple[float, float, str]]) -> str:
    """Render placed cues as an SRT document."""
    blocks: list[str] = []
    for i, (start, end, text) in enumerate(cues, start=1):
        blocks.append(
            f"{i}\n"
            f"{format_srt_ts(start)} --> {format_srt_ts(end)}\n"
            f"{wrap_cue(text)}\n"
        )
    return "\n".join(blocks)


def render_vtt(cues: list[tuple[float, float, str]]) -> str:
    """Render placed cues as a WebVTT document."""
    body: list[str] = ["WEBVTT", ""]
    for i, (start, end, text) in enumerate(cues, start=1):
        body.append(str(i))
        body.append(f"{format_vtt_ts(start)} --> {format_vtt_ts(end)}")
        body.append(wrap_cue(text))
        body.append("")
    return "\n".join(body)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("script_json", type=Path)
    ap.add_argument("--timing", type=Path, default=None,
                    help="per-chapter timing JSON (required for --source segment)")
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("captions"))
    ap.add_argument("--audio", type=Path, default=None,
                    help="narration mp3 (required for --source stt or whisperx)")
    ap.add_argument(
        "--source",
        choices=["segment", "stt", "whisperx"],
        default="segment",
        help="segment = offline, proportional timestamps (default); "
             "stt = word-level via Deepgram /listen on --audio; "
             "whisperx = word-level, local (WhisperX forced alignment)",
    )
    ap.add_argument("--whisperx-model", type=str, default="base.en",
                    help="WhisperX model (only used with --source whisperx)")
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    slug = channel["channel"]["slug"]
    base = args.script_json.stem
    out_dir = args.out / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.source == "stt":
        if not args.audio:
            raise SystemExit("--source stt requires --audio <narration.mp3>")
        cues = cues_from_words(transcribe_deepgram(args.audio))
        if not cues:
            raise SystemExit("Deepgram returned no words — nothing to caption")
    elif args.source == "whisperx":
        if not args.audio:
            raise SystemExit("--source whisperx requires --audio <narration.mp3>")
        cues = cues_from_words(transcribe_whisperx(args.audio, model=args.whisperx_model))
        if not cues:
            raise SystemExit("WhisperX returned no words — nothing to caption")
    else:
        if not args.timing:
            raise SystemExit("--source segment requires --timing <timing.json>")
        script = json.loads(args.script_json.read_text())
        timing = json.loads(args.timing.read_text())
        cues = build_cues(script, timing)
        if not cues:
            raise SystemExit("no narration matched timing chapters — nothing to caption")

    srt_path = out_dir / f"{base}.srt"
    vtt_path = out_dir / f"{base}.vtt"
    srt_path.write_text(render_srt(cues))
    vtt_path.write_text(render_vtt(cues))

    print(f"[captions_gen] source={args.source}  cues={len(cues)}")
    print(f"SRT → {srt_path}")
    print(f"VTT → {vtt_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
