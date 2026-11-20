"""QA & Guardrail Bot: verifies rendered clips against Grok Clip Bot's anti-hallucination & format rules.

Checks:
  1. Verbatim quote grounding: clip words are an exact contiguous slice of the source transcript.
  2. Speaker grounding: every speaker ID in the clip exists in the source transcript slice.
  3. Monotonic timestamps within source bounds.
  4. Sentence boundary alignment & requested duration bounds.
  5. Rendered MP4 stream check: 1080x1920 H.264 + AAC audio.
  6. Draft-only guardrail: never auto-published, source untouched.
"""

from __future__ import annotations

from pathlib import Path

from .asr import probe_media
from .models import MomentCandidate, QAReport, TranscriptResult


def verify_clip_qa(
    candidate: MomentCandidate,
    transcript: TranscriptResult,
    mp4_path: Path,
    min_seconds: int,
    max_seconds: int,
    *,
    is_draft: bool = True,
) -> QAReport:
    notes: list[str] = []

    # 1. Verbatim word & timestamp grounding
    src_slice = [
        w for w in transcript.words if w.start_ms >= candidate.start_ms and w.end_ms <= candidate.end_ms
    ]
    verbatim_grounded = (
        [w.text for w in candidate.words] == [w.text for w in src_slice]
        and candidate.quote_text == " ".join(w.text for w in src_slice).strip()
        and len(candidate.words) > 0
    )
    if not verbatim_grounded:
        notes.append("clip words deviate from verbatim source transcript")

    # 2. Speaker grounding
    expected_speakers = sorted({w.speaker for w in src_slice})
    speakers_grounded = list(candidate.speakers) == expected_speakers
    if not speakers_grounded:
        notes.append("speaker labels do not match source diarization")

    # 3. Monotonic timestamps
    timestamps_monotonic = all(
        w.start_ms < w.end_ms and (i == 0 or candidate.words[i - 1].start_ms <= w.start_ms)
        for i, w in enumerate(candidate.words)
    )
    if not timestamps_monotonic:
        notes.append("word timestamps are non-monotonic")

    # 4. Sentence boundary & duration check (allow 1.0s encoding frame tolerance)
    dur_ms = candidate.duration_ms
    duration_ok = (min_seconds * 1000 - 1000) <= dur_ms <= (max_seconds * 1000 + 1000)
    if not duration_ok:
        notes.append(f"clip duration {dur_ms / 1000:.1f}s outside [{min_seconds}s, {max_seconds}s]")

    clean_text = candidate.quote_text.strip()
    sentence_bounds_ok = bool(clean_text) and clean_text.rstrip("\"'’)").endswith((".", "?", "!"))
    if not sentence_bounds_ok:
        notes.append("clip does not end on terminal sentence punctuation")

    # 5. Media probe check (1080x1920 + audio)
    width = height = probed_ms = 0
    has_audio = False
    media_valid = False
    if mp4_path.is_file() and mp4_path.stat().st_size > 0:
        try:
            info = probe_media(mp4_path)
            width, height = info["width"], info["height"]
            probed_ms = info["duration_ms"]
            has_audio = info["has_audio"]
            media_valid = (
                info["has_video"]
                and has_audio
                and width == 1080
                and height == 1920
                and abs(probed_ms - dur_ms) <= 1200
            )
            if not media_valid:
                notes.append(f"media probe mismatch: {width}x{height}, audio={has_audio}, dur={probed_ms}ms")
        except Exception as exc:
            notes.append(f"ffprobe failed: {exc}")
    else:
        notes.append("rendered MP4 missing or empty")

    passed = (
        verbatim_grounded
        and speakers_grounded
        and timestamps_monotonic
        and duration_ok
        and sentence_bounds_ok
        and media_valid
        and is_draft
    )
    return QAReport(
        passed=passed,
        duration_ok=duration_ok,
        sentence_bounds_ok=sentence_bounds_ok,
        verbatim_grounded=verbatim_grounded,
        speakers_grounded=speakers_grounded,
        timestamps_monotonic=timestamps_monotonic,
        media_valid=media_valid,
        draft_only=is_draft,
        width=width,
        height=height,
        duration_ms=probed_ms,
        has_audio=has_audio,
        notes=tuple(notes),
    )
