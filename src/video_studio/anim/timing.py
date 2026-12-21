"""Timing and lip-sync stage of the character explainer pipeline (VS-14-005).

Measures every voice WAV file on disk, extracts word timestamps via ``video_studio.align`` (``WhisperAligner``, with a
measured PCM-envelope fallback when Whisper is unavailable offline), maps word times to mouth shapes in the Rhubarb
alphabet (``A``–``H``, ``X``) without invoking Rhubarb Lip Sync, and rewrites every start and duration frame in
``episode.draft.json`` so no model-written frame survives into ``timing.json`` or ``episode.timed.json``.

Why ``origin/feat/unify-animationunlimited`` was not reused (inspected at commit ``2e72268``):
``docs/animation/ANIMATION.md`` explicitly puts lip sync out of scope ("Not done (on purpose): Frame-by-frame
redrawing, lip sync, character rigging..."), and ``src/video_studio/animation/spec/timing.py`` computes only
floating-point beat/card seconds from WAV length + pause with word-count fallback — it contains no word timestamps,
no integer frame arithmetic, and no viseme/mouth-shape generation.

Rhubarb Lip Sync is NOT used here (no licence-audit entry in ``docs/P0_LICENSE_AUDIT.md``); word-time mouth shapes are
generated deterministically from the measured word spans instead.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Literal, Protocol

from video_studio.align import (
    WhisperAligner,
    Word,
    _audible_bounds_ms,
    _load_wav_16k,
    match_reference,
    reference_words,
)
from video_studio.anim.contracts import (
    FORMAT,
    Episode,
    Format,
    MouthShape,
    TimedWord,
    Timing,
    TimingLine,
    VisemeCue,
    VoiceLine,
    VoiceManifest,
    episode_problems,
)
from video_studio.anim.plan import EPISODE_FPS, LINE_GAP_S, LONG_FORMAT_OVER_S, SILENT_SHOT_S
from video_studio.anim.rig import sha256_file
from video_studio.anim.shot import shot_frame_limit
from video_studio.audio import wav_duration_ms
from video_studio.providers.base import ProviderError

TIMING_CODE_VERSION = "anim-timing-1"
MIN_EPISODE_FRAMES = 30
AlignerMode = Literal["auto", "whisper", "envelope"]

_ALPHA_RUN = re.compile(r"[a-z]+")

# Word-time letter/digraph to Rhubarb mouth shape mapping (no Rhubarb binary used):
#   A = closed lips (P, B, M)
#   B = slightly open / clenched teeth (most consonants, Y)
#   C = open (E, I)
#   D = wide open (A)
#   E = rounded (O)
#   F = puckered (U, W, Q, OO, OU, OW)
#   G = teeth on lower lip (F, V)
#   H = tongue behind upper teeth (L)
#   X = rest / silence
_DIGRAPHS: dict[str, MouthShape] = {
    "oo": "F",
    "ou": "F",
    "ow": "F",
    "ee": "B",
    "ea": "C",
    "ai": "D",
    "ay": "D",
    "oa": "E",
    "aw": "E",
    "au": "E",
    "ph": "G",
    "th": "B",
    "sh": "B",
    "ch": "B",
    "wh": "F",
}
_LETTERS: dict[str, MouthShape] = {
    "p": "A",
    "b": "A",
    "m": "A",
    "f": "G",
    "v": "G",
    "l": "H",
    "u": "F",
    "w": "F",
    "q": "F",
    "o": "E",
    "a": "D",
    "e": "C",
    "i": "C",
}


class TimingError(ProviderError):
    """The timing stage could not measure audio or build a valid timed episode."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


class WordAligner(Protocol):
    """Same surface as ``video_studio.align.WhisperAligner.words``."""

    def words(
        self,
        wav_path: str | Path,
        language: str | None = "en",
        initial_prompt: str | None = None,
    ) -> list[Word]: ...


class EnvelopeAligner:
    """Offline word-time aligner backed by measured PCM energy from ``video_studio.align``.

    Line-level measured, word-level estimated: reads the actual 16-bit PCM samples of the WAV file via
    ``_load_wav_16k``, measures the line duration and audible span via ``_audible_bounds_ms``, and estimates word
    boundaries proportionally by character weight across the measured audible span with zero model downloads.
    """

    def words(
        self,
        wav_path: str | Path,
        language: str | None = "en",
        initial_prompt: str | None = None,
    ) -> list[Word]:
        path = Path(wav_path)
        duration_ms = max(1, wav_duration_ms(path))
        tokens = reference_words(initial_prompt or "")
        if not tokens:
            return []
        audio = _load_wav_16k(path)
        bounds = _audible_bounds_ms(audio)
        if bounds is None:
            start_ms, end_ms = 0, duration_ms
        else:
            start_ms = max(0, min(bounds[0], duration_ms - 1))
            end_ms = max(start_ms + 1, min(bounds[1], duration_ms))
        return _distribute_words_in_span(tokens, start_ms, end_ms)


def _distribute_words_in_span(tokens: list[str], start_ms: int, end_ms: int) -> list[Word]:
    """Place ``tokens`` proportionally by character weight inside ``[start_ms, end_ms]``."""
    span = max(1, end_ms - start_ms)
    weights = [max(1, len(re.sub(r"[^A-Za-z0-9]", "", t))) for t in tokens]
    total_w = sum(weights)
    out: list[Word] = []
    acc = 0
    for i, (tok, weight) in enumerate(zip(tokens, weights, strict=True)):
        w_start = start_ms + (acc * span) // total_w
        acc += weight
        w_end = end_ms if i == len(tokens) - 1 else start_ms + (acc * span) // total_w
        if out and w_start < out[-1].end_ms:
            w_start = out[-1].end_ms
        if w_start >= end_ms:
            w_start = max(start_ms, end_ms - 1)
        w_end = max(w_start + 1, min(end_ms, w_end))
        out.append(Word(tok, w_start, w_end))
    return out


def _whisper_available(model_size: str) -> bool:
    try:
        from faster_whisper.utils import download_model

        # Use the same cache resolution as WhisperModel, including HF_HOME/HF_HUB_CACHE.
        # A model directory alone can be a partial download and is not readiness proof.
        model = Path(download_model(model_size, local_files_only=True))
        return all(
            (model / name).is_file() and (model / name).stat().st_size > 0
            for name in ("model.bin", "config.json", "tokenizer.json")
        )
    except Exception:
        return False


def _local_whisper_factory(model_size: str, device: str, compute_type: str):
    import faster_whisper

    return faster_whisper.WhisperModel(model_size, device=device, compute_type=compute_type, local_files_only=True)


def resolve_aligner_name(mode: AlignerMode = "auto", *, model_size: str = "tiny.en") -> Literal["whisper", "envelope"]:
    """Return the concrete aligner backend (``whisper`` or ``envelope``) selected for ``mode``."""
    if mode == "envelope":
        return "envelope"
    if mode == "whisper":
        return "whisper"
    return "whisper" if _whisper_available(model_size) else "envelope"


def build_aligner(mode: AlignerMode = "auto", *, model_size: str = "tiny.en") -> WordAligner:
    """Return the word aligner for ``mode`` (``auto``, ``whisper``, or ``envelope``)."""
    if mode == "envelope":
        return EnvelopeAligner()
    if mode == "whisper":
        try:
            import faster_whisper  # noqa: F401
        except ImportError as exc:
            raise TimingError(
                "faster-whisper is not installed; install the 'asr' extra (`uv sync --extra asr`) "
                "or run with --aligner envelope"
            ) from exc
        if _whisper_available(model_size):
            return WhisperAligner(model_size=model_size, model_factory=_local_whisper_factory)
        return WhisperAligner(model_size=model_size)
    if _whisper_available(model_size):
        return WhisperAligner(model_size=model_size, model_factory=_local_whisper_factory)
    return EnvelopeAligner()


def word_mouth_shapes(word: str) -> list[MouthShape]:
    """Turn one spoken word into a compact sequence of Rhubarb mouth shapes (no consecutive repeats)."""
    cleaned = "".join(_ALPHA_RUN.findall(word.lower()))
    if not cleaned:
        return ["B"]
    shapes: list[MouthShape] = []
    i = 0
    while i < len(cleaned):
        pair = cleaned[i : i + 2]
        if pair in _DIGRAPHS:
            shape: MouthShape = _DIGRAPHS[pair]
            i += 2
        else:
            shape = _LETTERS.get(cleaned[i], "B")
            i += 1
        if not shapes or shapes[-1] != shape:
            shapes.append(shape)
    return shapes or ["B"]


def words_to_visemes(
    words: list[TimedWord],
    line_start_frame: int,
    line_duration_frames: int,
    fps: int,
) -> list[VisemeCue]:
    """Map measured word times (ms relative to line start) to episode-frame mouth cues inside the line window."""
    line_end = line_start_frame + line_duration_frames
    if not words:
        return [VisemeCue(frame=line_start_frame, shape="X")]

    raw_cues: list[tuple[int, MouthShape]] = []
    prev_end_frame = line_start_frame

    for w in words:
        w_start_f = line_start_frame + (w.start_ms * fps) // 1000
        w_end_f = line_start_frame + math.ceil(w.end_ms * fps / 1000)
        w_start_f = max(line_start_frame, min(line_end - 1, w_start_f))
        w_end_f = max(w_start_f + 1, min(line_end, w_end_f))

        # Rest shape before first word or across silent pauses between words.
        if not raw_cues and w_start_f > line_start_frame:
            raw_cues.append((line_start_frame, "X"))
        elif raw_cues and w_start_f - prev_end_frame >= 2:
            raw_cues.append((prev_end_frame, "X"))

        shapes = word_mouth_shapes(w.word)
        span = w_end_f - w_start_f
        # Emit at most one shape per frame inside [w_start_f, w_end_f).
        if len(shapes) > span:
            # Sample evenly across the shapes so start, middle and end shapes are represented.
            chosen = [shapes[(k * len(shapes)) // span] for k in range(span)]
            for offset, shape in enumerate(chosen):
                raw_cues.append((w_start_f + offset, shape))
        else:
            for idx, shape in enumerate(shapes):
                frame = w_start_f + (idx * span) // len(shapes)
                raw_cues.append((frame, shape))
        prev_end_frame = w_end_f

    if prev_end_frame < line_end:
        raw_cues.append((prev_end_frame, "X"))

    # Deduplicate same-frame cues (keep last for that frame) and collapse consecutive identical shapes.
    by_frame: dict[int, MouthShape] = {}
    for frame, shape in sorted(raw_cues, key=lambda item: item[0]):
        if line_start_frame <= frame < line_end:
            by_frame[frame] = shape

    cues: list[VisemeCue] = []
    for frame in sorted(by_frame):
        shape = by_frame[frame]
        if not cues or cues[-1].shape != shape:
            cues.append(VisemeCue(frame=frame, shape=shape))
    return cues or [VisemeCue(frame=line_start_frame, shape="X")]


def _resolve_wav_path(job_dir: Path, wav_rel: str) -> Path:
    direct = job_dir / wav_rel
    if direct.is_file():
        return direct
    in_voice = job_dir / "voice" / wav_rel
    if in_voice.is_file():
        return in_voice
    raise TimingError(f"voice WAV {wav_rel!r} is missing under {job_dir}; run `video-studio anim voice` first")


def _align_line_words(
    wav_path: Path,
    line_text: str,
    measured_ms: int,
    language: str,
    aligner: WordAligner,
) -> list[TimedWord]:
    lang_code = language.split("-")[0].lower() if language else "en"
    raw = aligner.words(wav_path, language=lang_code, initial_prompt=line_text)
    if not raw:
        raw = EnvelopeAligner().words(wav_path, language=lang_code, initial_prompt=line_text)
    if not raw:
        return []

    ref = reference_words(line_text)
    matched = match_reference(ref, [w.text for w in raw]) if ref else {}

    out: list[TimedWord] = []
    for idx, word in enumerate(raw):
        start_ms = max(0, min(measured_ms - 1, int(word.start_ms)))
        if out and start_ms < out[-1].end_ms:
            start_ms = min(measured_ms - 1, out[-1].end_ms)
        end_ms = max(start_ms + 1, min(measured_ms, int(word.end_ms)))
        if start_ms >= measured_ms:
            break
        text = matched.get(idx, word.text)
        out.append(TimedWord(word=text, start_ms=start_ms, end_ms=end_ms))
    return out


def _retime_actions(
    draft_shot: dict,
    new_shot_start: int,
    new_shot_dur: int,
    new_line_spans: dict[str, tuple[int, int]],
    draft_line_spans: dict[str, tuple[int, int]],
    line_speakers: dict[str, str],
    fps: int,
) -> list[dict]:
    """Recompute every action's ``start_frame`` and ``duration_frames`` purely from measured shot/line spans.

    No frame number from the draft shot survives.
    """
    draft_span_to_line = {span: lid for lid, span in draft_line_spans.items()}
    speaker_lines: dict[str, list[str]] = {}
    for lid, spk in line_speakers.items():
        speaker_lines.setdefault(spk, []).append(lid)

    blink_len = min(new_shot_dur, max(2, round(0.33 * fps)))
    blink_start = new_shot_start + (new_shot_dur - blink_len) // 2

    retimed: list[dict] = []
    for action in draft_shot["actions"]:
        prim = action["primitive"]
        actor = action["actor_id"]
        params = dict(action.get("params") or {})
        draft_span = (action["start_frame"], action["duration_frames"])

        if "line_id" in params and params["line_id"] in new_line_spans:
            start, dur = new_line_spans[params["line_id"]]
        elif prim == "talk":
            if draft_span in draft_span_to_line and line_speakers.get(draft_span_to_line[draft_span]) == actor:
                start, dur = new_line_spans[draft_span_to_line[draft_span]]
            elif actor in speaker_lines:
                lids = speaker_lines[actor]
                first_start = min(new_line_spans[lid][0] for lid in lids)
                last_end = max(new_line_spans[lid][0] + new_line_spans[lid][1] for lid in lids)
                start, dur = first_start, last_end - first_start
            else:
                start, dur = new_shot_start, new_shot_dur
        elif draft_span in draft_span_to_line:
            start, dur = new_line_spans[draft_span_to_line[draft_span]]
        elif prim == "blink":
            start, dur = blink_start, blink_len
        else:
            start, dur = new_shot_start, new_shot_dur

        row: dict = {
            "actor_id": actor,
            "primitive": prim,
            "start_frame": start,
            "duration_frames": max(1, dur),
        }
        if params:
            row["params"] = params
        retimed.append(row)
    return retimed


def measure_timing(
    episode_draft: Episode,
    voice: VoiceManifest,
    job_dir: Path,
    *,
    fps: int | None = None,
    aligner: WordAligner | None = None,
    aligner_mode: AlignerMode = "auto",
    whisper_model: str = "tiny.en",
    fmt: Format = FORMAT,
    enforce_format_duration: bool = False,
) -> tuple[Timing, Episode]:
    """Measure every WAV in ``voice`` and rewrite every frame of ``episode_draft`` from measured audio only.

    Returns ``(timing, episode_timed)``. Both pass their schemas and ``episode_problems(episode_timed) == []``.
    """
    target_fps = episode_draft.fps if fps is None else fps
    if target_fps not in EPISODE_FPS:
        raise TimingError(f"fps must be one of {', '.join(map(str, EPISODE_FPS))}, got {target_fps}")

    voice_by_id: dict[str, VoiceLine] = {}
    speaker_voices: dict[str, str] = {}
    for vline in voice.lines:
        if vline.line_id in voice_by_id:
            raise TimingError(f"duplicate line_id {vline.line_id!r} in voice/voice.json")
        voice_by_id[vline.line_id] = vline
        existing = speaker_voices.get(vline.speaker_id)
        if existing is not None and existing != vline.voice_profile_id:
            raise TimingError(
                f"speaker {vline.speaker_id} has inconsistent voice_profile_id values in voice/voice.json"
            )
        speaker_voices[vline.speaker_id] = vline.voice_profile_id

    # Verify distinct voice_profile_id across speakers in voice.json as well.
    seen_profiles: dict[str, str] = {}
    for spk, vid in speaker_voices.items():
        key = vid.strip().casefold()
        if key in seen_profiles:
            raise TimingError(
                f"speakers {seen_profiles[key]} and {spk} share voice_profile_id {vid!r} in voice/voice.json"
            )
        seen_profiles[key] = spk

    active_aligner = aligner or build_aligner(aligner_mode, model_size=whisper_model)
    gap_frames = round(LINE_GAP_S * target_fps)
    silent_frames = max(1, round(SILENT_SHOT_S[1] * target_fps))
    max_shot_frames = min(shot_frame_limit(target_fps), fmt.shots.max_duration_s * target_fps)

    draft_dict = episode_draft.to_contract()
    new_shots: list[dict] = []
    timing_lines: list[TimingLine] = []
    cursor = 0

    for shot in draft_dict["shots"]:
        shot_start = cursor
        at = shot_start
        new_dialogue: list[dict] = []
        new_line_spans: dict[str, tuple[int, int]] = {}
        draft_line_spans: dict[str, tuple[int, int]] = {}
        line_speakers: dict[str, str] = {}

        for dline in shot["dialogue"]:
            lid = dline["line_id"]
            vline = voice_by_id.get(lid)
            if vline is None:
                raise TimingError(
                    f"shot {shot['shot_id']}: dialogue line {lid!r} is missing from voice/voice.json; "
                    "run `video-studio anim voice` first"
                )
            if vline.speaker_id != dline["speaker_id"]:
                raise TimingError(
                    f"line {lid}: speaker {dline['speaker_id']!r} in episode draft disagrees with "
                    f"{vline.speaker_id!r} in voice/voice.json"
                )
            wav_path = _resolve_wav_path(job_dir, vline.wav.path)
            actual_sha = sha256_file(wav_path)
            if actual_sha != vline.wav.sha256:
                raise TimingError(
                    f"line {lid}: WAV {vline.wav.path} changed on disk (sha256 mismatch); "
                    "run `video-studio anim voice` again"
                )
            measured_ms = max(1, wav_duration_ms(wav_path))
            line_frames = max(1, math.ceil(measured_ms * target_fps / 1000))
            line_start = at

            draft_line_spans[lid] = (dline["start_frame"], dline["duration_frames"])
            new_line_spans[lid] = (line_start, line_frames)
            line_speakers[lid] = dline["speaker_id"]

            timed_words = _align_line_words(
                wav_path, dline["text"], measured_ms, episode_draft.language, active_aligner
            )
            visemes = words_to_visemes(timed_words, line_start, line_frames, target_fps)
            timing_lines.append(
                TimingLine(
                    line_id=lid,
                    start_frame=line_start,
                    duration_frames=line_frames,
                    words=timed_words,
                    visemes=visemes,
                )
            )
            new_dialogue.append(
                {
                    **dline,
                    "start_frame": line_start,
                    "duration_frames": line_frames,
                }
            )
            at += line_frames + gap_frames

        shot_dur = (at - shot_start) if new_dialogue else silent_frames
        if shot_dur > max_shot_frames:
            raise TimingError(
                f"shot {shot['shot_id']} measured {shot_dur} frames ({shot_dur / target_fps:.1f} s), "
                f"exceeding the {max_shot_frames}-frame ({max_shot_frames / target_fps:.1f} s) limit; split the shot"
            )

        new_actions = _retime_actions(
            shot,
            shot_start,
            shot_dur,
            new_line_spans,
            draft_line_spans,
            line_speakers,
            target_fps,
        )
        new_sounds = [
            {
                **snd,
                "start_frame": shot_start,
                "duration_frames": shot_dur,
            }
            for snd in shot["sounds"]
        ]
        new_shots.append(
            {
                **shot,
                "start_frame": shot_start,
                "duration_frames": shot_dur,
                "actions": new_actions,
                "dialogue": new_dialogue,
                "sounds": new_sounds,
            }
        )
        cursor += shot_dur

    # Enforce episode.schema.json minimum duration_frames (30) by extending the final shot tail if needed.
    if cursor < MIN_EPISODE_FRAMES and new_shots:
        extra = MIN_EPISODE_FRAMES - cursor
        new_shots[-1]["duration_frames"] += extra
        cursor = MIN_EPISODE_FRAMES
        padded_dur = new_shots[-1]["duration_frames"]
        if padded_dur > max_shot_frames:
            raise TimingError(
                f"shot {new_shots[-1]['shot_id']} padded to {padded_dur} frames ({padded_dur / target_fps:.1f} s) "
                f"to meet the {MIN_EPISODE_FRAMES}-frame episode minimum, exceeding the {max_shot_frames}-frame "
                f"({max_shot_frames / target_fps:.1f} s) limit; add another shot"
            )

    total_s = cursor / target_fps
    if enforce_format_duration and not fmt.duration_s.holds(total_s):
        raise TimingError(
            f"measured episode duration is {total_s:.2f} s ({cursor} frames at {target_fps} fps), "
            f"outside format.duration_s ({fmt.duration_s.min} to {fmt.duration_s.max} s)"
        )

    # Update characters' voice_profile_id with the resolved voices from voice.json.
    new_characters = [
        {**c, "voice_profile_id": speaker_voices.get(c["id"], c["voice_profile_id"])} for c in draft_dict["characters"]
    ]

    timed_dict = {
        **draft_dict,
        "fps": target_fps,
        "duration_frames": cursor,
        "format": "long" if total_s > LONG_FORMAT_OVER_S else "short",
        "characters": new_characters,
        "shots": new_shots,
    }
    episode_timed = Episode.model_validate(timed_dict)
    problems = episode_problems(episode_timed)
    if problems:
        raise TimingError("timed episode failed reference checks: " + "; ".join(problems))
    timing = Timing(fps=target_fps, lines=timing_lines)
    return timing, episode_timed
