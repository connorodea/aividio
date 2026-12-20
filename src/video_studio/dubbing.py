# Adapted from Huanshere/VideoLingo (Apache-2.0):
#   core/_8_1_audio_task.py, core/_8_2_dub_chunks.py, core/_9_refer_audio.py,
#   core/_10_gen_audio.py, core/_11_merge_audio.py, core/_12_dub_to_vid.py
"""Video dubbing pipeline: per-segment target-language TTS, duration fitting (atempo +
LLM re-phrase), consent-attested optional source voice match, Demucs stem split or
sidechain ducking for background audio, and muxing into a dubbed MP4 + isolated dub track.
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
import wave
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.captions import Cue, to_ass, to_srt, to_vtt
from video_studio.config import Settings
from video_studio.pipeline import _sha256
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError, TTSProvider
from video_studio.providers.offline import EspeakTTS
from video_studio.render import RenderError, _ffmpeg, _threads
from video_studio.subtitle_quality import validate_subtitles
from video_studio.translate import CAPTION_LANGUAGES, clean_line, trim_line_to_duration

log = logging.getLogger(__name__)

SAMPLE_RATE = 44100
CHANNELS = 2

# ISO 639-1 -> ISO 639-2/B codes for MP4 audio stream language metadata tags.
ISO_639_2: dict[str, str] = {
    "ar": "ara",
    "cs": "ces",
    "da": "dan",
    "de": "deu",
    "el": "ell",
    "en": "eng",
    "es": "spa",
    "fa": "fas",
    "fi": "fin",
    "fr": "fra",
    "he": "heb",
    "hu": "hun",
    "it": "ita",
    "ja": "jpn",
    "ko": "kor",
    "nl": "nld",
    "no": "nor",
    "pl": "pol",
    "pt": "por",
    "ro": "ron",
    "ru": "rus",
    "sv": "swe",
    "tr": "tur",
    "uk": "ukr",
    "ur": "urd",
    "zh": "zho",
}

# ISO 639-1 -> eSpeak NG voice identifier for offline multi-language TTS.
ESPEAK_VOICES: dict[str, str] = {
    "ar": "ar",
    "cs": "cs",
    "da": "da",
    "de": "de",
    "el": "el",
    "en": "en-us",
    "es": "es",
    "fa": "fa",
    "fi": "fi",
    "fr": "fr",
    "he": "he",
    "hu": "hu",
    "it": "it",
    "ja": "ja",
    "ko": "ko",
    "nl": "nl",
    "no": "nb",
    "pl": "pl",
    "pt": "pt",
    "ro": "ro",
    "ru": "ru",
    "sv": "sv",
    "tr": "tr",
    "uk": "uk",
    "ur": "ur",
    "zh": "cmn",
}

BackgroundMode = Literal["auto", "demucs", "duck", "off"]


class ConsentAttestation(BaseModel):
    """Explicit speaker-consent attestation required for voice_match (same policy as voice-convert)."""

    model_config = ConfigDict(extra="forbid")

    attested: bool = Field(description="Must be true to confirm documented consent from the source speaker.")
    speaker_name: str = Field(min_length=1, max_length=200, description="Name or identifier of the source speaker.")
    rights_holder: str = Field(min_length=1, max_length=200, description="Person or entity granting voice rights.")
    statement: str = Field(
        min_length=10,
        max_length=1000,
        description="Plain attestation confirming explicit permission to clone/match this speaker's voice.",
    )
    scope: str = Field(default="dubbing-voice-match", min_length=1, max_length=120)

    @model_validator(mode="after")
    def _must_attest(self) -> ConsentAttestation:
        if not self.attested:
            raise ValueError("consent_attestation.attested must be true when voice_match is enabled")
        return self


@dataclass(frozen=True)
class DubSegment:
    index: int
    start_ms: int
    end_ms: int
    source_text: str
    target_text: str


@dataclass(frozen=True)
class DubOptions:
    language: str
    voice: str | None = None
    speed: float = 1.0
    min_speed: float = 0.85
    max_speed: float = 1.4
    preserve_background: BackgroundMode = "auto"
    include_original_audio: bool = True
    voice_match: bool = False
    consent_attestation: ConsentAttestation | None = None
    burn_subtitles: bool = False

    def validate(self) -> None:
        if self.language not in CAPTION_LANGUAGES:
            raise ValueError(f"unknown target language {self.language!r}")
        if not 0.5 <= self.min_speed <= 1.0:
            raise ValueError("min_speed must be between 0.5 and 1.0")
        if not 1.0 <= self.max_speed <= 2.5:
            raise ValueError("max_speed must be between 1.0 and 2.5")
        if self.voice_match:
            if self.consent_attestation is None or not self.consent_attestation.attested:
                raise ValueError(
                    "voice_match requires an explicit consent_attestation with attested=true, "
                    "speaker_name, rights_holder, and statement"
                )


@dataclass
class DubSegmentOutcome:
    index: int
    start_ms: int
    end_ms: int
    slot_ms: int
    raw_ms: int
    fitted_ms: int
    speed_factor: float
    rephrased: bool = False
    truncated: bool = False
    text: str = ""


@dataclass
class DubResult:
    output_mp4: Path
    dub_track_wav: Path
    captions_srt: Path
    captions_vtt: Path
    captions_ass: Path
    report_path: Path
    language: str
    duration_ms: int
    background_mode_used: str
    audio_streams: int
    segments: list[DubSegmentOutcome] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    voice_match_record: dict | None = None

    def to_summary(self) -> dict:
        return {
            "kind": "dub",
            "language": self.language,
            "caption_language": self.language,
            "duration_ms": self.duration_ms,
            "background_mode": self.background_mode_used,
            "audio_streams": self.audio_streams,
            "segments": len(self.segments),
            "rephrased_segments": sum(1 for s in self.segments if s.rephrased),
            "truncated_segments": sum(1 for s in self.segments if s.truncated),
            "dub_track": self.dub_track_wav.name,
            "sha256": _sha256(self.output_mp4),
            "size_bytes": self.output_mp4.stat().st_size,
            "warnings": self.warnings,
            "voice_match": self.voice_match_record,
        }


# ---------- low-level audio helpers ----------


def _run_ffmpeg(cmd: list[str], timeout_s: int = 300) -> subprocess.CompletedProcess:
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError(f"ffmpeg output exceeded limit: {exc}") from exc
    if proc.returncode != 0:
        raise RenderError(proc.stderr.decode(errors="replace")[-2000:])
    return proc


def _ffprobe() -> str:
    path = shutil.which("ffprobe")
    if not path:
        raise RenderError("ffprobe is not installed")
    return path


def probe_media(path: Path, timeout_s: int = 30) -> dict:
    proc = subprocess.run(
        [_ffprobe(), "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        raise RenderError(proc.stderr.decode(errors="replace")[-1000:])
    return json.loads(proc.stdout.decode())


def wav_duration_ms(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as w:
            if w.getframerate() <= 0:
                return 0
            return round(w.getnframes() * 1000 / w.getframerate())
    except (wave.Error, OSError, EOFError):
        info = probe_media(path)
        dur = float(info.get("format", {}).get("duration") or 0.0)
        return round(dur * 1000)


def _atempo_chain(speed: float) -> str:
    """Build a valid ffmpeg atempo filter chain (each stage stays within [0.5, 2.0])."""
    stages: list[str] = []
    rem = float(speed)
    while rem > 2.0:
        stages.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5:
        stages.append("atempo=0.5")
        rem /= 0.5
    stages.append(f"atempo={rem:.4f}")
    return ",".join(stages)


def adjust_audio_speed(src_wav: Path, dst_wav: Path, speed: float, timeout_s: int = 120) -> Path:
    """Time-stretch `src_wav` by `speed` (pitch-preserving) into 44.1 kHz stereo PCM WAV."""
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    af = f"{_atempo_chain(speed)},aresample={SAMPLE_RATE}" if abs(speed - 1.0) >= 0.01 else f"aresample={SAMPLE_RATE}"
    _run_ffmpeg(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-protocol_whitelist",
            "file",
            "-i",
            str(src_wav),
            "-af",
            af,
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_s16le",
            str(dst_wav),
        ],
        timeout_s=timeout_s,
    )
    return dst_wav


def trim_wav_with_fade(wav_path: Path, keep_ms: int, fade_ms: int = 40) -> None:
    """Trim a 16-bit PCM WAV in-place to `keep_ms` with a short fade-out to avoid clicks."""
    with wave.open(str(wav_path), "rb") as w:
        params = w.getparams()
        raw = w.readframes(w.getnframes())
    samples = np.frombuffer(raw, dtype="<i2").reshape(-1, params.nchannels).astype(np.float32)
    keep_frames = max(1, round(keep_ms * params.framerate / 1000))
    if samples.shape[0] <= keep_frames:
        return
    trimmed = samples[:keep_frames].copy()
    fade_frames = min(keep_frames, max(1, round(fade_ms * params.framerate / 1000)))
    ramp = np.linspace(1.0, 0.0, fade_frames, dtype=np.float32)[:, None]
    trimmed[-fade_frames:] *= ramp
    out_bytes = np.clip(trimmed, -32768, 32767).astype("<i2").tobytes()
    tmp = wav_path.with_suffix(".trim.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setparams(params)
        w.writeframes(out_bytes)
    tmp.replace(wav_path)


def _read_stereo_float(wav_path: Path) -> np.ndarray:
    """Load a 16-bit PCM WAV as float32 stereo array at SAMPLE_RATE."""
    with wave.open(str(wav_path), "rb") as w:
        rate, nch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise RenderError(f"unsupported sample width {sw} in {wav_path.name}")
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    arr = arr.reshape(-1, nch)
    if nch == 1:
        arr = np.repeat(arr, 2, axis=1)
    elif nch > 2:
        arr = arr[:, :2]
    if rate != SAMPLE_RATE and arr.shape[0] > 0:
        n_out = max(1, round(arr.shape[0] * SAMPLE_RATE / rate))
        xs = np.linspace(0, arr.shape[0] - 1, n_out)
        idx = np.arange(arr.shape[0])
        arr = np.stack([np.interp(xs, idx, arr[:, c]) for c in range(2)], axis=1).astype(np.float32)
    return arr


def _write_stereo_wav(path: Path, pcm: np.ndarray) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(pcm, -1.0, 1.0)
    data = (clipped * 32767.0).astype("<i2").tobytes()
    tmp = path.with_suffix(".part.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(data)
    tmp.replace(path)
    return path


def assemble_dub_track(
    segment_wavs: Sequence[tuple[int, Path]],
    total_duration_ms: int,
    out_wav: Path,
) -> Path:
    """Place each fitted segment WAV at its exact `start_ms` on a stereo timeline canvas."""
    total_frames = max(1, round(total_duration_ms * SAMPLE_RATE / 1000))
    canvas = np.zeros((total_frames, CHANNELS), dtype=np.float32)
    for start_ms, seg_path in segment_wavs:
        if not seg_path.is_file():
            continue
        seg = _read_stereo_float(seg_path)
        offset = max(0, round(start_ms * SAMPLE_RATE / 1000))
        if offset >= total_frames:
            continue
        end = min(total_frames, offset + seg.shape[0])
        n = end - offset
        if n > 0:
            canvas[offset:end] += seg[:n]
    peak = float(np.max(np.abs(canvas))) if canvas.size else 0.0
    if peak > 0.98:
        canvas *= 0.98 / peak
    return _write_stereo_wav(out_wav, canvas)


def normalize_dub_audio(
    src_wav: Path, dst_wav: Path, *, target_i: float = -16.0, target_tp: float = -1.5, timeout_s: int = 120
) -> Path:
    """Measure gated loudness via ffmpeg loudnorm and apply one peak-limited gain (VideoLingo _12_dub_to_vid)."""
    measured = _run_ffmpeg(
        [
            _ffmpeg(),
            "-hide_banner",
            "-nostdin",
            "-protocol_whitelist",
            "file",
            "-i",
            str(src_wav),
            "-af",
            f"loudnorm=I={target_i}:TP={target_tp}:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ],
        timeout_s=timeout_s,
    )
    stderr = measured.stderr.decode(errors="replace")
    gain = 0.0
    brace = stderr.rfind("{")
    if brace != -1:
        try:
            stats, _ = json.JSONDecoder().raw_decode(stderr[brace:])
            loudness = float(stats.get("input_i", "nan"))
            peak = float(stats.get("input_tp", "nan"))
            if math.isfinite(loudness) and math.isfinite(peak):
                gain = max(-18.0, min(18.0, min(target_i - loudness, target_tp - peak)))
        except (ValueError, TypeError):
            gain = 0.0
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            _ffmpeg(),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-protocol_whitelist",
            "file",
            "-i",
            str(src_wav),
            "-af",
            f"volume={gain:.4f}dB",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_s16le",
            str(dst_wav),
        ],
        timeout_s=timeout_s,
    )
    return dst_wav


# ---------- background preservation (Demucs or ducking) ----------


def extract_source_audio(source_video: Path, out_wav: Path, timeout_s: int = 120) -> Path | None:
    """Extract stereo 44.1 kHz audio from `source_video`; returns None if the source has no audio stream."""
    info = probe_media(source_video)
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    if not has_audio:
        return None
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-protocol_whitelist",
            "file",
            "-i",
            str(source_video),
            "-vn",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        timeout_s=timeout_s,
    )
    return out_wav


def separate_background_demucs(source_wav: Path, work_dir: Path, timeout_s: int = 300) -> Path | None:
    """Run Demucs two-stem vocal separation if the `demucs` CLI is installed; returns no_vocals.wav or None."""
    demucs_bin = shutil.which("demucs")
    if not demucs_bin:
        return None
    stems_dir = work_dir / "stems"
    stems_dir.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [demucs_bin, "--two-stems=vocals", "-n", "htdemucs", "-o", str(stems_dir), str(source_wav)],
            capture_output=True,
            timeout=timeout_s,
        )
        if proc.returncode != 0:
            log.warning("demucs failed (rc=%d); falling back to ducking", proc.returncode)
            return None
        matches = list(stems_dir.rglob("no_vocals.wav"))
        return matches[0] if matches else None
    except (subprocess.TimeoutExpired, OSError):
        log.warning("demucs unavailable or timed out; falling back to ducking", exc_info=True)
        return None


def extract_reference_audio(
    source_wav: Path,
    segments: Sequence[DubSegment],
    out_wav: Path,
    *,
    min_ms: int = 4000,
    max_ms: int = 10000,
    timeout_s: int = 60,
) -> tuple[Path, int, int]:
    """Extract a clean reference speaker audio snippet (adapted from VideoLingo _9_refer_audio.py)."""
    start_ms = segments[0].start_ms if segments else 0
    end_ms = start_ms + max_ms
    if segments:
        # Pick the earliest contiguous run of segments reaching at least min_ms (capped at max_ms).
        acc_start = segments[0].start_ms
        acc_end = segments[0].end_ms
        for seg in segments[1:]:
            if acc_end - acc_start >= min_ms:
                break
            acc_end = seg.end_ms
        start_ms = acc_start
        end_ms = min(acc_start + max_ms, max(acc_end, acc_start + 1000))
    total_ms = wav_duration_ms(source_wav)
    start_ms = max(0, min(start_ms, max(0, total_ms - 500)))
    dur_ms = max(500, min(end_ms - start_ms, total_ms - start_ms))
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-protocol_whitelist",
            "file",
            "-ss",
            f"{start_ms / 1000:.3f}",
            "-t",
            f"{dur_ms / 1000:.3f}",
            "-i",
            str(source_wav),
            "-ac",
            "1",
            "-ar",
            "24000",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        timeout_s=timeout_s,
    )
    return out_wav, start_ms, start_ms + dur_ms


# ---------- TTS provider resolution ----------


class _LanguageAwareEspeakTTS:
    """Thin wrapper around existing EspeakTTS that falls back to en-us if a locale voice isn't installed."""

    name = "espeak"

    def __init__(self, language: str, voice: str | None = None, wpm: int = 165) -> None:
        self._primary = EspeakTTS(voice=voice or ESPEAK_VOICES.get(language, "en-us"), words_per_minute=wpm)
        self._fallback = EspeakTTS(voice="en-us", words_per_minute=wpm)

    def synthesize(self, text: str, out_path: Path) -> Path:
        try:
            return self._primary.synthesize(text, out_path)
        except ProviderError:
            return self._fallback.synthesize(text, out_path)


def build_dub_tts(settings: Settings, language: str, *, voice: str | None = None, speed: float = 1.0) -> TTSProvider:
    """Resolve an existing TTS provider configured for `language` (no duplicate TTS engine)."""
    if settings.tts_provider == "espeak":
        wpm = max(90, min(280, round(165 * speed)))
        return _LanguageAwareEspeakTTS(language=language, voice=voice, wpm=wpm)
    from video_studio.pipeline import build_tts_provider

    return build_tts_provider(settings, voice=voice, speed=speed)


# ---------- main dubbing pipeline ----------


def run_dub_pipeline(
    source_video: Path,
    segments: Sequence[DubSegment],
    out_dir: Path,
    settings: Settings,
    options: DubOptions,
    *,
    tts: TTSProvider | None = None,
    script_provider=None,
    on_stage: Callable[[str], None] = lambda _s: None,
    on_progress: Callable[[float, str], None] = lambda _f, _d: None,
) -> DubResult:
    """Dub `source_video` into `options.language`, writing `output.mp4`, `dub_track.wav`,
    subtitles (`captions.srt`, `captions.vtt`, `captions.ass`), and `dub_report.json`."""
    options.validate()
    if not source_video.is_file():
        raise RenderError(f"source video not found: {source_video}")
    if not segments:
        raise RenderError("no segments to dub")

    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / "work" / "dub"
    work.mkdir(parents=True, exist_ok=True)
    timeout_s = settings.render_timeout_s
    warnings: list[str] = []

    on_stage("dub_prepare")
    on_progress(0.05, "probing source media")
    probe = probe_media(source_video)
    video_streams = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
    if not video_streams:
        raise RenderError("source file has no video stream")
    vstream = video_streams[0]
    width = int(vstream.get("width") or 1080)
    height = int(vstream.get("height") or 1920)
    duration_ms = round(float(probe.get("format", {}).get("duration") or 0.0) * 1000)
    if duration_ms <= 0:
        duration_ms = max(s.end_ms for s in segments) + 500

    source_wav = extract_source_audio(source_video, work / "source_audio.wav", timeout_s=timeout_s)

    # Optional consent-attested voice match
    voice_match_record: dict | None = None
    ref_audio_path: Path | None = None
    if options.voice_match:
        att = options.consent_attestation
        assert att is not None and att.attested  # guaranteed by options.validate()
        if source_wav is not None:
            ref_audio_path, ref_start, ref_end = extract_reference_audio(
                source_wav, segments, work / "reference_speaker.wav", timeout_s=timeout_s
            )
            voice_match_record = {
                "enabled": True,
                "attested": True,
                "speaker_name": att.speaker_name,
                "rights_holder": att.rights_holder,
                "scope": att.scope,
                "statement_sha256": _sha256(ref_audio_path),
                "reference_window_ms": [ref_start, ref_end],
                "recorded_at": datetime.now(UTC).isoformat(),
            }
        else:
            warnings.append("voice_match requested, but source video has no audio track to sample")
            voice_match_record = {
                "enabled": True,
                "attested": True,
                "speaker_name": att.speaker_name,
                "rights_holder": att.rights_holder,
                "scope": att.scope,
                "reference_window_ms": None,
                "recorded_at": datetime.now(UTC).isoformat(),
            }

    # Resolve TTS provider
    tts_engine = tts or build_dub_tts(settings, options.language, voice=options.voice, speed=options.speed)
    if ref_audio_path is not None and not hasattr(tts_engine, "synthesize_with_reference"):
        warnings.append(
            f"voice_match consent recorded, but active TTS backend ({getattr(tts_engine, 'name', 'unknown')}) "
            "does not support reference-audio cloning; narrated with target-language TTS voice"
        )

    # Synthesize & duration-fit each segment
    on_stage("dub_tts")
    outcomes: list[DubSegmentOutcome] = []
    placed_wavs: list[tuple[int, Path]] = []
    dub_cues: list[Cue] = []
    ordered = sorted(segments, key=lambda s: (s.start_ms, s.index))

    for i, seg in enumerate(ordered):
        on_progress(0.10 + 0.50 * (i / max(1, len(ordered))), f"synthesizing segment {i + 1}/{len(ordered)}")
        text = clean_line(seg.target_text)
        if not text:
            continue
        next_start = ordered[i + 1].start_ms if i + 1 < len(ordered) else duration_ms
        slot_ms = max(250, min(next_start - seg.start_ms, max(seg.end_ms - seg.start_ms, 250) + 300))

        raw_wav = work / f"seg_{i:04d}_raw.wav"
        if ref_audio_path is not None and hasattr(tts_engine, "synthesize_with_reference"):
            tts_engine.synthesize_with_reference(text, raw_wav, ref_audio_path)
        else:
            tts_engine.synthesize(text, raw_wav)
        raw_ms = wav_duration_ms(raw_wav)

        rephrased = False
        if raw_ms > slot_ms * options.max_speed and script_provider is not None:
            shortened, changed = trim_line_to_duration(
                text, slot_ms / 1000.0, options.language, provider=script_provider, max_speed=options.max_speed
            )
            if changed and shortened:
                text = shortened
                rephrased = True
                if ref_audio_path is not None and hasattr(tts_engine, "synthesize_with_reference"):
                    tts_engine.synthesize_with_reference(text, raw_wav, ref_audio_path)
                else:
                    tts_engine.synthesize(text, raw_wav)
                raw_ms = wav_duration_ms(raw_wav)

        if raw_ms > slot_ms:
            speed_factor = min(options.max_speed, max(1.0, raw_ms / slot_ms))
        else:
            speed_factor = 1.0

        fitted_wav = work / f"seg_{i:04d}_fit.wav"
        adjust_audio_speed(raw_wav, fitted_wav, speed_factor, timeout_s=timeout_s)
        fitted_ms = wav_duration_ms(fitted_wav)
        truncated = False
        if fitted_ms > slot_ms + 30:
            trim_wav_with_fade(fitted_wav, slot_ms)
            fitted_ms = wav_duration_ms(fitted_wav)
            truncated = True

        outcomes.append(
            DubSegmentOutcome(
                index=seg.index,
                start_ms=seg.start_ms,
                end_ms=seg.end_ms,
                slot_ms=slot_ms,
                raw_ms=raw_ms,
                fitted_ms=fitted_ms,
                speed_factor=round(speed_factor, 3),
                rephrased=rephrased,
                truncated=truncated,
                text=text,
            )
        )
        placed_wavs.append((seg.start_ms, fitted_wav))
        dub_cues.append(Cue(text=text, start_ms=seg.start_ms, duration_ms=max(250, min(slot_ms, fitted_ms))))

    # Assemble & normalize isolated dub vocal track
    on_stage("dub_mix")
    on_progress(0.65, "assembling dubbed vocal track")
    raw_dub_wav = work / "dub_raw.wav"
    assemble_dub_track(placed_wavs, duration_ms, raw_dub_wav)
    dub_track_wav = out_dir / "dub_track.wav"
    normalize_dub_audio(raw_dub_wav, dub_track_wav, timeout_s=timeout_s)

    # Background preservation: Demucs stem split if available, else ducking
    bg_mode_used = "off"
    bg_stem_wav: Path | None = None
    if source_wav is not None and options.preserve_background != "off":
        if options.preserve_background in ("auto", "demucs"):
            bg_stem_wav = separate_background_demucs(source_wav, work, timeout_s=timeout_s)
            if bg_stem_wav is not None:
                bg_mode_used = "demucs"
            else:
                bg_mode_used = "duck"
                if options.preserve_background == "demucs":
                    warnings.append("demucs is not installed; preserved background audio with ducking instead")
        else:
            bg_mode_used = "duck"

    # Write target-language subtitles & validation report
    captions_srt = out_dir / "captions.srt"
    captions_vtt = out_dir / "captions.vtt"
    captions_ass = out_dir / "captions.ass"
    captions_srt.write_text(to_srt(dub_cues), encoding="utf-8")
    captions_vtt.write_text(to_vtt(dub_cues), encoding="utf-8")
    captions_ass.write_text(to_ass(dub_cues, width=width, height=height, language=options.language), encoding="utf-8")
    sub_report = validate_subtitles(dub_cues, language=options.language)
    (out_dir / "subtitle_report.json").write_text(json.dumps(sub_report.to_dict(), indent=2), encoding="utf-8")

    # Optional caption overlay concat if burn_subtitles=True
    cap_concat: Path | None = None
    if options.burn_subtitles and dub_cues:
        from video_studio import caption_styles as cs
        from video_studio import edit_ops as eo
        from video_studio.text_shaping import tokenize_caption_words

        spec = cs.get_style("classic")
        pages: list[cs.Page] = []
        for cue in dub_cues:
            tokens = tokenize_caption_words(cue.text, language=options.language) or [cue.text]
            total = max(1, sum(len(t) for t in tokens))
            wlist, used = [], 0
            for tok in tokens:
                s0 = cue.start_ms + cue.duration_ms * used // total
                used += len(tok)
                s1 = max(s0 + 1, cue.start_ms + cue.duration_ms * used // total)
                wlist.append(eo.Word(tok, s0, s1))
            pages.append(cs.Page(tuple(wlist), cue.start_ms, cue.start_ms + cue.duration_ms))
        raster = cs.rasterize(pages, spec, duration_ms, work / "burn_caps", width, height)
        cap_concat = raster.concat_file

    # Mux final dubbed MP4
    on_stage("dub_render")
    on_progress(0.82, "muxing dubbed MP4")
    out_mp4 = out_dir / "output.mp4"
    tmp_mp4 = out_mp4.with_suffix(".partial.mp4")

    cmd: list[str] = [_ffmpeg(), "-hide_banner", "-y", "-protocol_whitelist", "file", "-i", str(source_video)]
    dub_in = 1
    cmd += ["-protocol_whitelist", "file", "-i", str(dub_track_wav)]
    next_in = 2

    bg_in: int | None = None
    if bg_mode_used == "demucs" and bg_stem_wav is not None:
        bg_in = next_in
        cmd += ["-protocol_whitelist", "file", "-i", str(bg_stem_wav)]
        next_in += 1
    elif bg_mode_used == "duck" and source_wav is not None:
        bg_in = next_in
        cmd += ["-protocol_whitelist", "file", "-i", str(source_wav)]
        next_in += 1

    cap_in: int | None = None
    if cap_concat is not None:
        cap_in = next_in
        cmd += ["-protocol_whitelist", "file", "-f", "concat", "-i", str(cap_concat)]
        next_in += 1

    filters: list[str] = []
    if cap_in is not None:
        filters.append(f"[{cap_in}:v]format=rgba[cap]")
        filters.append("[0:v][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[vout]")
        video_map = "[vout]"
        video_codec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    else:
        video_map = "0:v:0"
        video_codec = ["-c:v", "copy"]

    if bg_mode_used == "demucs" and bg_in is not None:
        filters.append(
            f"[{bg_in}:a]volume=-4dB[bg];[{dub_in}:a]volume=0dB[vox];"
            "[bg][vox]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[aout]"
        )
        audio_map = "[aout]"
    elif bg_mode_used == "duck" and bg_in is not None:
        # Attenuate source and sidechain-duck under dubbed vocals so music/ambience stays audible.
        filters.append(
            f"[{dub_in}:a]asplit=2[vox][sc];"
            f"[{bg_in}:a]volume=-12dB[bg_pre];"
            "[bg_pre][sc]sidechaincompress=threshold=0.02:ratio=8:attack=20:release=250[bg_ducked];"
            "[bg_ducked][vox]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[aout]"
        )
        audio_map = "[aout]"
    else:
        audio_map = f"{dub_in}:a:0"

    if filters:
        cmd += ["-filter_complex", ";".join(filters)]

    cmd += ["-map", video_map, "-map", audio_map]
    include_orig = options.include_original_audio and source_wav is not None
    if include_orig:
        cmd += ["-map", "0:a:0"]

    lang_tag = ISO_639_2.get(options.language, "und")
    cmd += [
        *_threads(),
        *video_codec,
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-ar",
        str(SAMPLE_RATE),
        "-metadata:s:a:0",
        f"language={lang_tag}",
        "-metadata:s:a:0",
        f"title=Dub ({CAPTION_LANGUAGES[options.language]})",
        "-disposition:a:0",
        "default",
    ]
    if include_orig:
        cmd += [
            "-metadata:s:a:1",
            "title=Original",
            "-disposition:a:1",
            "0",
        ]
    cmd += ["-t", f"{duration_ms / 1000:.3f}", "-movflags", "+faststart", str(tmp_mp4)]
    _run_ffmpeg(cmd, timeout_s=timeout_s)
    tmp_mp4.replace(out_mp4)

    out_probe = probe_media(out_mp4)
    actual_audio_streams = sum(1 for s in out_probe.get("streams", []) if s.get("codec_type") == "audio")
    actual_dur_ms = round(float(out_probe.get("format", {}).get("duration") or (duration_ms / 1000)) * 1000)

    report_path = out_dir / "dub_report.json"
    report_data = {
        "language": options.language,
        "duration_ms": actual_dur_ms,
        "background_mode_requested": options.preserve_background,
        "background_mode_used": bg_mode_used,
        "include_original_audio": include_orig,
        "audio_streams": actual_audio_streams,
        "burn_subtitles": options.burn_subtitles,
        "voice_match": voice_match_record,
        "warnings": warnings,
        "segments": [asdict(o) for o in outcomes],
    }
    report_path.write_text(json.dumps(report_data, indent=2, ensure_ascii=False), encoding="utf-8")
    on_progress(1.0, "dubbed video verified")

    return DubResult(
        output_mp4=out_mp4,
        dub_track_wav=dub_track_wav,
        captions_srt=captions_srt,
        captions_vtt=captions_vtt,
        captions_ass=captions_ass,
        report_path=report_path,
        language=options.language,
        duration_ms=actual_dur_ms,
        background_mode_used=bg_mode_used,
        audio_streams=actual_audio_streams,
        segments=outcomes,
        warnings=warnings,
        voice_match_record=voice_match_record,
    )
