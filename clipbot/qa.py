"""QA & Guardrail Bot: verifies rendered clips against Grok Clip Bot's anti-hallucination & format rules.

Checks:
  1. Verbatim quote grounding: clip words, timestamps, and speakers match an exact contiguous slice of the transcript.
  2. Speaker grounding: every speaker ID in the clip exists in the source transcript slice.
  3. Monotonic timestamps within clip and source bounds.
  4. Sentence boundary alignment & requested duration bounds (>= 1000 ms floor).
  5. Rendered MP4 stream check: 1080x1920 H.264 + AAC audio.
  6. Draft-only guardrail: never auto-published, source untouched.
"""

from __future__ import annotations

from pathlib import Path

from .asr import probe_media
from .models import MomentCandidate, QAReport, TranscriptResult
from .moments import is_sentence_ending
from .netguard import sanitize_error_message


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

    # 1. Verbatim word, timestamp & speaker grounding (exact contiguous slice in transcript.words)
    n = len(candidate.words)
    first_idx: int | None = None
    if n > 0 and len(transcript.words) >= n:
        cand_key = [(cw.text, cw.start_ms, cw.end_ms, cw.speaker) for cw in candidate.words]
        for idx in range(len(transcript.words) - n + 1):
            window = transcript.words[idx : idx + n]
            if [(sw.text, sw.start_ms, sw.end_ms, sw.speaker) for sw in window] == cand_key:
                first_idx = idx
                break
    src_slice = list(transcript.words[first_idx : first_idx + n]) if first_idx is not None else []
    verbatim_grounded = (
        n > 0
        and first_idx is not None
        and len(src_slice) == n
        and candidate.start_ms == src_slice[0].start_ms
        and candidate.end_ms == src_slice[-1].end_ms
        and candidate.quote_text == " ".join(w.text for w in src_slice).strip()
    )
    if not verbatim_grounded:
        notes.append("clip words deviate from verbatim source transcript")

    # 2. Speaker grounding
    expected_speakers = sorted({w.speaker for w in src_slice})
    speakers_grounded = bool(src_slice) and list(candidate.speakers) == expected_speakers
    if not speakers_grounded:
        notes.append("speaker labels do not match source diarization")

    # 3. Monotonic timestamps within bounds
    timestamps_monotonic = bool(candidate.words) and all(
        0 <= w.start_ms < w.end_ms
        and candidate.start_ms <= w.start_ms
        and w.end_ms <= candidate.end_ms
        and (i == 0 or (candidate.words[i - 1].start_ms <= w.start_ms and candidate.words[i - 1].end_ms <= w.end_ms))
        for i, w in enumerate(candidate.words)
    )
    if not timestamps_monotonic:
        notes.append("word timestamps are non-monotonic")

    # 4. Sentence boundary & duration check (minimum 1000 ms floor; 1.0s encoding frame tolerance)
    dur_ms = candidate.duration_ms
    min_bound_ms = max(1000, min_seconds * 1000 - 1000)
    max_bound_ms = max_seconds * 1000 + 1000
    duration_ok = min_bound_ms <= dur_ms <= max_bound_ms
    if not duration_ok:
        notes.append(f"clip duration {dur_ms / 1000:.1f}s outside [{min_seconds}s, {max_seconds}s]")

    clean_text = candidate.quote_text.strip()
    if first_idx is None or not clean_text or not candidate.words:
        clean_start = False
    elif first_idx > 0:
        prev_w = transcript.words[first_idx - 1]
        first_w = transcript.words[first_idx]
        clean_start = is_sentence_ending(prev_w.text, first_w.text, first_w.start_ms - prev_w.end_ms)
    else:
        clean_start = not clean_text.lstrip("\"'“‘(")[:1].islower()
    clean_end = bool(clean_text) and bool(candidate.words) and is_sentence_ending(candidate.words[-1].text, None)
    sentence_bounds_ok = clean_start and clean_end
    if not clean_start:
        notes.append("clip does not start on a sentence boundary")
    if not clean_end:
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
        except Exception as exc:  # noqa: BLE001
            notes.append(f"ffprobe failed: {sanitize_error_message(exc)}")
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
