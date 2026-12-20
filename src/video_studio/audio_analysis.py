"""Audio-first analysis-only export: silence gaps, energy, topics, and visual queries per segment (G56).

Uses pure-stdlib PCM RMS analysis (plus `ffmpeg` decode for non-WAV files) so no optional pydub
dependency is required. Combines silence-gap inspection with word-level transcript segmentation
to produce reviewable JSON artifacts (`transcript.json`, `visual_plan.json`, `analysis_summary.json`).
"""

from __future__ import annotations

import array
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import wave
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from video_studio.align import Word
from video_studio.path_guard import PathGuardError, require_regular_file
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import _ffmpeg
from video_studio.voiceover import STOPWORDS, search_term

DEFAULT_SILENCE_THRESHOLD_DB = -40.0
DEFAULT_MIN_SILENCE_S = 0.5
DEFAULT_MIN_SEGMENT_S = 10.0
DEFAULT_PAUSE_THRESHOLD_S = 0.3
DEFAULT_MAX_SEGMENT_S = 60.0
_WINDOW_MS = 20
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SilenceGap:
    start_seconds: float
    end_seconds: float

    @property
    def duration_seconds(self) -> float:
        return round(max(0.0, self.end_seconds - self.start_seconds), 3)

    def to_dict(self) -> dict[str, float]:
        return {
            "start_seconds": round(self.start_seconds, 3),
            "end_seconds": round(self.end_seconds, 3),
            "duration_seconds": self.duration_seconds,
        }


@dataclass
class AudioSegmentPlan:
    segment_index: int
    start_seconds: float
    end_seconds: float
    text: str = ""
    topic: str = ""
    energy_level: str = "medium"  # "low" | "medium" | "high"
    words_per_second: float = 0.0
    rms_dbfs: float | None = None
    key_terms: list[str] = field(default_factory=list)

    @property
    def duration_seconds(self) -> float:
        return round(max(0.0, self.end_seconds - self.start_seconds), 3)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_index": self.segment_index,
            "start_seconds": round(self.start_seconds, 3),
            "end_seconds": round(self.end_seconds, 3),
            "duration_seconds": self.duration_seconds,
            "text": self.text,
            "topic": self.topic,
            "energy_level": self.energy_level,
            "words_per_second": round(self.words_per_second, 3),
            "rms_dbfs": round(self.rms_dbfs, 2) if self.rms_dbfs is not None else None,
            "key_terms": list(self.key_terms),
        }


@dataclass(frozen=True)
class SegmentVisualPlan:
    section_number: int
    heading: str
    start_seconds: float
    end_seconds: float
    duration_seconds: float
    visual_type: str  # "stock_video" | "stock_image" | "ai_image"
    search_query: str
    ai_image_prompt: str
    mood: str
    energy_level: str
    text_overlay: str
    transition_to_next: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AudioAnalysisExport:
    audio_path: Path
    total_duration_seconds: float
    speech_ratio: float
    word_count: int
    full_transcript: str
    words: list[dict[str, Any]]
    silence_gaps: list[SilenceGap]
    segments: list[AudioSegmentPlan]
    visual_plan: list[SegmentVisualPlan]
    overall_topic: str
    suggested_title: str
    exported_files: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "audio_path": str(self.audio_path),
            "total_duration_seconds": round(self.total_duration_seconds, 3),
            "speech_ratio": round(self.speech_ratio, 4),
            "word_count": self.word_count,
            "full_transcript": self.full_transcript,
            "words": list(self.words),
            "silence_gaps": [g.to_dict() for g in self.silence_gaps],
            "segments": [s.to_dict() for s in self.segments],
            "visual_plan": [v.to_dict() for v in self.visual_plan],
            "overall_topic": self.overall_topic,
            "suggested_title": self.suggested_title,
            "exported_files": dict(self.exported_files),
        }


def _ensure_pcm_wav(audio_path: Path, scratch_dir: Path, *, allowed_root: Path | None = None) -> Path:
    try:
        path = require_regular_file(audio_path, allowed_root=allowed_root, label="audio file")
    except PathGuardError as exc:
        raise FileNotFoundError(str(exc)) from exc
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                if wf.getsampwidth() == 2 and wf.getnchannels() == 1:
                    return path
        except wave.Error:
            pass
    out = scratch_dir / "analysis.wav"
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        "-i",
        str(path),
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(out),
    ]
    try:
        proc = run_bounded(cmd, timeout=120)
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
        raise RuntimeError(f"failed decoding audio for analysis: {exc}") from exc
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size <= 44:
        raise RuntimeError(f"ffmpeg could not decode {path.name}")
    return out


def _read_mono_pcm(wav_path: Path) -> tuple[int, array.array]:
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
            raise ValueError("expected 16-bit mono PCM WAV")
        rate = wf.getframerate()
        samples = array.array("h")
        samples.frombytes(wf.readframes(wf.getnframes()))
    return rate, samples


def _window_rms_dbfs(samples: array.array, start_idx: int, end_idx: int) -> float:
    count = end_idx - start_idx
    if count <= 0:
        return -120.0
    sq = 0.0
    for i in range(start_idx, end_idx):
        v = samples[i]
        sq += float(v) * float(v)
    rms = math.sqrt(sq / count)
    if rms <= 0.0:
        return -120.0
    return 20.0 * math.log10(rms / 32768.0)


def detect_silence_gaps(
    audio_path: Path,
    *,
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    min_silence_duration_s: float = DEFAULT_MIN_SILENCE_S,
    min_segment_duration_s: float = DEFAULT_MIN_SEGMENT_S,
    allowed_root: Path | None = None,
) -> tuple[list[AudioSegmentPlan], list[SilenceGap], float, float]:
    """Detect silence gaps and speech segments directly from PCM amplitude in dBFS."""
    with tempfile.TemporaryDirectory(prefix="vs-audio-analyze-") as scratch:
        wav_path = _ensure_pcm_wav(Path(audio_path), Path(scratch), allowed_root=allowed_root)
        rate, samples = _read_mono_pcm(wav_path)

    total_duration_s = len(samples) / float(rate) if rate > 0 else 0.0
    if not samples or total_duration_s <= 0.0:
        return [], [], 0.0, 0.0

    step = max(1, int(round(rate * (_WINDOW_MS / 1000.0))))
    window_silent: list[bool] = []
    for idx in range(0, len(samples), step):
        db = _window_rms_dbfs(samples, idx, min(len(samples), idx + step))
        window_silent.append(db < silence_threshold_db)

    # Extract contiguous silent spans meeting `min_silence_duration_s`.
    silence_gaps: list[SilenceGap] = []
    in_silence = False
    gap_start_win = 0
    for w_idx, is_sil in enumerate(window_silent):
        if is_sil and not in_silence:
            in_silence = True
            gap_start_win = w_idx
        elif not is_sil and in_silence:
            in_silence = False
            g_start = (gap_start_win * step) / float(rate)
            g_end = min(total_duration_s, (w_idx * step) / float(rate))
            if g_end - g_start >= min_silence_duration_s:
                silence_gaps.append(SilenceGap(g_start, g_end))
    if in_silence:
        g_start = (gap_start_win * step) / float(rate)
        if total_duration_s - g_start >= min_silence_duration_s:
            silence_gaps.append(SilenceGap(g_start, total_duration_s))

    # Build speech spans as complement of detected silence gaps.
    raw_speech: list[tuple[float, float]] = []
    cursor = 0.0
    for gap in silence_gaps:
        if gap.start_seconds > cursor:
            raw_speech.append((cursor, gap.start_seconds))
        cursor = max(cursor, gap.end_seconds)
    if cursor < total_duration_s:
        raw_speech.append((cursor, total_duration_s))

    if not raw_speech:
        seg = AudioSegmentPlan(
            segment_index=1,
            start_seconds=0.0,
            end_seconds=total_duration_s,
            topic="",
            energy_level="low",
            rms_dbfs=_window_rms_dbfs(samples, 0, len(samples)),
        )
        return [seg], silence_gaps, total_duration_s, 0.0

    # Merge very short adjacent speech spans into neighbors.
    merged: list[tuple[float, float]] = [raw_speech[0]]
    for start_s, end_s in raw_speech[1:]:
        prev_start, prev_end = merged[-1]
        if (prev_end - prev_start) < min_segment_duration_s or (start_s - prev_end) < min_silence_duration_s:
            merged[-1] = (prev_start, end_s)
        else:
            merged.append((start_s, end_s))
    if len(merged) > 1 and (merged[-1][1] - merged[-1][0]) < min_segment_duration_s:
        last_start, last_end = merged.pop()
        prev_start, _ = merged[-1]
        merged[-1] = (prev_start, last_end)

    speech_duration = sum(e - s for s, e in raw_speech)
    speech_ratio = max(0.0, min(1.0, speech_duration / total_duration_s))

    segments: list[AudioSegmentPlan] = []
    for idx, (s, e) in enumerate(merged, 1):
        i0 = max(0, min(len(samples), int(round(s * rate))))
        i1 = max(i0 + 1, min(len(samples), int(round(e * rate))))
        rms_db = _window_rms_dbfs(samples, i0, i1)
        energy = "high" if rms_db > -18.0 else ("low" if rms_db < -30.0 else "medium")
        segments.append(
            AudioSegmentPlan(
                segment_index=idx,
                start_seconds=s,
                end_seconds=e,
                topic=f"section_{idx}",
                energy_level=energy,
                rms_dbfs=rms_db,
            )
        )
    return segments, silence_gaps, total_duration_s, speech_ratio


def _extract_key_terms(text: str, limit: int = 5) -> list[str]:
    words = [w.lower() for w in re.findall(r"[^\W\d_]{4,}", text) if w.lower() not in STOPWORDS]
    counts: dict[str, int] = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    ranked = sorted(counts.keys(), key=lambda w: (-counts[w], -len(w), w))
    return ranked[:limit]


def _estimate_pacing_energy(word_count: int, duration_s: float) -> tuple[float, str]:
    if duration_s <= 0.0 or word_count <= 0:
        return 0.0, "medium"
    wps = word_count / duration_s
    if word_count < 2:
        return wps, "medium"
    if wps > 3.2:
        return wps, "high"
    if wps < 1.9:
        return wps, "low"
    return wps, "medium"


def _normalize_words(words: Sequence[Word | dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in words:
        if isinstance(item, Word):
            normalized.append(
                {
                    "word": item.text,
                    "start": round(item.start_ms / 1000.0, 3),
                    "end": round(item.end_ms / 1000.0, 3),
                }
            )
        else:
            text = str(item.get("word") or item.get("text") or "").strip()
            if not text:
                continue
            start = float(item["start"]) if "start" in item else float(item.get("start_ms", 0)) / 1000.0
            end = float(item["end"]) if "end" in item else float(item.get("end_ms", start * 1000.0)) / 1000.0
            normalized.append({"word": text, "start": round(start, 3), "end": round(max(start + 0.001, end), 3)})
    return normalized


def segment_by_transcript(
    words: Sequence[Word | dict[str, Any]],
    *,
    pause_threshold_s: float = DEFAULT_PAUSE_THRESHOLD_S,
    min_segment_s: float = 5.0,
    max_segment_s: float = DEFAULT_MAX_SEGMENT_S,
    target_count: int | None = None,
) -> list[AudioSegmentPlan]:
    """Group word-level timestamps into topical segments using natural pauses and pacing energy."""
    norm = _normalize_words(words)
    if not norm:
        return []

    pause_indices = [i for i in range(1, len(norm)) if (norm[i]["start"] - norm[i - 1]["end"]) >= pause_threshold_s]

    groups: list[list[dict[str, Any]]] = []
    start_idx = 0
    for idx in pause_indices:
        chunk = norm[start_idx:idx]
        if not chunk:
            continue
        dur = chunk[-1]["end"] - chunk[0]["start"]
        if dur >= min_segment_s or idx == pause_indices[-1]:
            groups.append(chunk)
            start_idx = idx
    tail = norm[start_idx:]
    if tail:
        groups.append(tail)

    # Split overly long segments at word boundaries.
    bounded: list[list[dict[str, Any]]] = []
    for grp in groups:
        if (grp[-1]["end"] - grp[0]["start"]) <= max_segment_s:
            bounded.append(grp)
            continue
        sub_start = 0
        t0 = grp[0]["start"]
        for i, w in enumerate(grp):
            if (w["end"] - t0) >= max_segment_s and i > sub_start:
                bounded.append(grp[sub_start:i])
                sub_start = i
                t0 = w["start"]
        if sub_start < len(grp):
            bounded.append(grp[sub_start:])

    # Merge shortest segments if target_count was specified.
    if target_count is not None and target_count > 0:
        while len(bounded) > target_count and len(bounded) > 1:
            shortest = min(range(len(bounded)), key=lambda i: bounded[i][-1]["end"] - bounded[i][0]["start"])
            if shortest == 0:
                merge_at = 0
            elif shortest == len(bounded) - 1:
                merge_at = shortest - 1
            else:
                left_dur = bounded[shortest - 1][-1]["end"] - bounded[shortest - 1][0]["start"]
                right_dur = bounded[shortest + 1][-1]["end"] - bounded[shortest + 1][0]["start"]
                merge_at = shortest - 1 if left_dur <= right_dur else shortest
            bounded[merge_at : merge_at + 2] = [bounded[merge_at] + bounded[merge_at + 1]]

    segments: list[AudioSegmentPlan] = []
    for idx, grp in enumerate(bounded, 1):
        text = " ".join(w["word"] for w in grp)
        start_s = grp[0]["start"]
        end_s = grp[-1]["end"]
        wps, energy = _estimate_pacing_energy(len(grp), end_s - start_s)
        terms = _extract_key_terms(text)
        cleaned_text = " ".join(text.split())
        fallback_topic = cleaned_text if len(cleaned_text) <= 48 else " ".join(cleaned_text.split()[:6])
        topic = " ".join(terms[:3]).title() if terms else fallback_topic
        segments.append(
            AudioSegmentPlan(
                segment_index=idx,
                start_seconds=start_s,
                end_seconds=end_s,
                text=text,
                topic=topic,
                energy_level=energy,
                words_per_second=wps,
                key_terms=terms,
            )
        )
    return segments


def plan_segment_visuals(
    segments: Sequence[AudioSegmentPlan],
    *,
    llm_visual_planner: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
) -> list[SegmentVisualPlan]:
    """Create a per-segment visual plan with stock queries, AI prompts, moods, and transitions."""
    if not segments:
        return []

    visual_cycle = ("stock_video", "stock_image", "ai_image")
    mood_by_energy = {"high": "dynamic energetic", "medium": "clear informative", "low": "calm contemplative"}
    default_plans: list[SegmentVisualPlan] = []
    for idx, seg in enumerate(segments):
        vtype = visual_cycle[idx % len(visual_cycle)]
        cleaned_text = " ".join(seg.text.split())
        raw_topic = " ".join((seg.topic or "").split())
        if re.fullmatch(r"(?:section[_ ]+\d+|full[_ ]+audio)", raw_topic, flags=re.IGNORECASE):
            raw_topic = ""
        heading = raw_topic or (cleaned_text if len(cleaned_text) <= 48 else " ".join(cleaned_text.split()[:6]))
        query = search_term(cleaned_text, heading) if (cleaned_text or heading) else ""
        mood = mood_by_energy.get(seg.energy_level, "clear informative")
        ai_prompt = (
            f"Cinematic editorial illustration of {query}, {mood} lighting, clean composition"
            if (vtype == "ai_image" and query)
            else ""
        )
        has_number = bool(re.search(r"\b\d+(?:\.\d+)?%?\b", seg.text))
        if has_number and cleaned_text:
            # Preserve the project's actual words (never substitute synthetic "Section N" labels).
            overlay = cleaned_text if len(cleaned_text) <= 48 else " ".join(cleaned_text.split()[:6])
        else:
            overlay = ""
        transition = "cut" if seg.energy_level == "high" else "crossfade"
        default_plans.append(
            SegmentVisualPlan(
                section_number=seg.segment_index,
                heading=heading,
                start_seconds=seg.start_seconds,
                end_seconds=seg.end_seconds,
                duration_seconds=seg.duration_seconds,
                visual_type=vtype,
                search_query=query,
                ai_image_prompt=ai_prompt,
                mood=mood,
                energy_level=seg.energy_level,
                text_overlay=overlay,
                transition_to_next=transition,
            )
        )

    if llm_visual_planner is None:
        return default_plans

    raw_plan = llm_visual_planner([s.to_dict() for s in segments])
    valid_section_nums = {seg.segment_index for seg in segments}
    planned_by_section: dict[int, dict[str, Any]] = {}
    for item in raw_plan:
        if not isinstance(item, dict):
            continue
        raw_sec = item.get("section_number")
        if isinstance(raw_sec, bool):
            continue
        try:
            sec_num = int(raw_sec)
        except (TypeError, ValueError):
            continue
        if sec_num in valid_section_nums and sec_num not in planned_by_section:
            planned_by_section[sec_num] = item

    merged: list[SegmentVisualPlan] = []
    for seg, default in zip(segments, default_plans, strict=True):
        item = planned_by_section.get(seg.segment_index)
        if item is None:
            merged.append(default)
            continue
        merged.append(
            SegmentVisualPlan(
                section_number=seg.segment_index,
                heading=str(item.get("heading") or default.heading),
                start_seconds=seg.start_seconds,
                end_seconds=seg.end_seconds,
                duration_seconds=seg.duration_seconds,
                visual_type=str(item.get("visual_type") or "stock_video"),
                search_query=str(item.get("search_query") or default.search_query),
                ai_image_prompt=str(item.get("ai_image_prompt") or ""),
                mood=str(item.get("mood") or seg.energy_level),
                energy_level=seg.energy_level,
                text_overlay=str(item.get("text_overlay") or ""),
                transition_to_next=str(item.get("transition_to_next") or "crossfade"),
            )
        )
    return merged


def _atomic_write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".json", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def analyze_audio_export(
    audio_path: Path,
    *,
    words: Sequence[Word | dict[str, Any]] | None = None,
    transcribe: Callable[[Path], Sequence[Word | dict[str, Any]]] | None = None,
    output_dir: Path | None = None,
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    min_silence_duration_s: float = DEFAULT_MIN_SILENCE_S,
    min_segment_duration_s: float = DEFAULT_MIN_SEGMENT_S,
    llm_visual_planner: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    settings: Any = None,
    allowed_root: Path | None = None,
    allow_no_transcript: bool = False,
) -> AudioAnalysisExport:
    """Run analysis-only inspection of an audio recording and optionally export JSON artifacts.

    When neither `words` nor `transcribe` is passed, uses Studio's `voiceover.whisper_transcribe`
    and `caption_pipeline.detect_silences` to transcribe and analyze the audio file directly.
    """
    src = require_regular_file(audio_path, allowed_root=allowed_root, label="audio file")
    silence_segments, silence_gaps, total_duration_s, speech_ratio = detect_silence_gaps(
        src,
        silence_threshold_db=silence_threshold_db,
        min_silence_duration_s=min_silence_duration_s,
        min_segment_duration_s=min_segment_duration_s,
        allowed_root=allowed_root,
    )
    if not silence_gaps and total_duration_s > 0.0:
        from video_studio.caption_pipeline import detect_silences as ffmpeg_detect_silences

        try:
            ff_silences = ffmpeg_detect_silences(
                src,
                int(round(total_duration_s * 1000)),
                timeout=60,
                noise_db=int(round(silence_threshold_db)),
                min_s=min_silence_duration_s,
            )
            silence_gaps = [
                SilenceGap(start_seconds=a / 1000.0, end_seconds=b / 1000.0) for a, b in ff_silences if b > a
            ]
        except (RuntimeError, OSError, ValueError) as exc:
            log.debug("ffmpeg silence fallback unavailable for %s: %s", src, exc)

    resolved_words: list[dict[str, Any]] = []
    if words is not None:
        resolved_words = _normalize_words(words)
    elif transcribe is not None:
        resolved_words = _normalize_words(transcribe(src))
    else:
        from video_studio.config import get_settings
        from video_studio.providers.base import ProviderError
        from video_studio.voiceover import whisper_transcribe

        cfg = settings if settings is not None else get_settings()
        try:
            asr_fn = whisper_transcribe(cfg, max(1000, int(round(total_duration_s * 1000))))
            resolved_words = _normalize_words(asr_fn(src))
        except ProviderError:
            if not allow_no_transcript:
                raise

    full_transcript = " ".join(w["word"] for w in resolved_words)
    if resolved_words:
        segments = segment_by_transcript(resolved_words)
    else:
        segments = silence_segments

    visual_plan = plan_segment_visuals(segments, llm_visual_planner=llm_visual_planner)
    top_terms = _extract_key_terms(full_transcript, limit=4)
    overall_topic = (
        " ".join(top_terms[:3]).title() if top_terms else src.stem.replace("_", " ").replace("-", " ").title()
    )
    suggested_title = f"{overall_topic} Explained" if overall_topic else src.stem

    exported_files: dict[str, str] = {}
    if output_dir is not None:
        out_root = Path(output_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        transcript_path = _atomic_write_json(
            out_root / "transcript.json",
            {
                "audio_path": str(src),
                "total_duration_seconds": round(total_duration_s, 3),
                "speech_ratio": round(speech_ratio, 4),
                "word_count": len(resolved_words),
                "full_transcript": full_transcript,
                "words": resolved_words,
                "silence_gaps": [g.to_dict() for g in silence_gaps],
                "segments": [s.to_dict() for s in segments],
                "overall_topic": overall_topic,
                "suggested_title": suggested_title,
            },
        )
        visual_plan_path = _atomic_write_json(
            out_root / "visual_plan.json",
            {"visual_plan": [v.to_dict() for v in visual_plan]},
        )
        summary_path = _atomic_write_json(
            out_root / "analysis_summary.json",
            {
                "audio_path": str(src),
                "total_duration_seconds": round(total_duration_s, 3),
                "speech_ratio": round(speech_ratio, 4),
                "silence_gap_count": len(silence_gaps),
                "segment_count": len(segments),
                "visual_plan_count": len(visual_plan),
                "word_count": len(resolved_words),
                "overall_topic": overall_topic,
                "suggested_title": suggested_title,
                "transcript_path": str(transcript_path),
                "visual_plan_path": str(visual_plan_path),
            },
        )
        exported_files = {
            "transcript": str(transcript_path),
            "visual_plan": str(visual_plan_path),
            "summary": str(summary_path),
        }

    return AudioAnalysisExport(
        audio_path=src,
        total_duration_seconds=total_duration_s,
        speech_ratio=speech_ratio,
        word_count=len(resolved_words),
        full_transcript=full_transcript,
        words=resolved_words,
        silence_gaps=silence_gaps,
        segments=segments,
        visual_plan=visual_plan,
        overall_topic=overall_topic,
        suggested_title=suggested_title,
        exported_files=exported_files,
    )
