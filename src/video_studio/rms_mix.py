"""RMS-relative voice + background music mixer (G74).

Measures active voice loudness (RMS ignoring near-silence frames) and music loudness (RMS),
scales the music track so its level stays at a caller-chosen relative ratio or dB offset
below the voiceover, loops music seamlessly if shorter than the voiceover, and writes
canonical PCM WAV plus an optional AAC `.m4a` export with no hardcoded paths.
"""

from __future__ import annotations

import array
import math
import os
import subprocess
import tempfile
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_studio.path_guard import PathGuardError, reject_symlink_target, require_regular_file
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import _ffmpeg

DEFAULT_SAMPLE_RATE = 24000
DEFAULT_MUSIC_RATIO = 0.05  # ~-26 dB below active voice RMS
DEFAULT_SILENCE_THRESHOLD = 100
DEFAULT_ANALYSIS_WINDOW_S = 60.0
DEFAULT_MAX_SCALE = 2.0


class RmsMixError(RuntimeError):
    """Raised when RMS audio mixing inputs or FFmpeg conversions fail."""


@dataclass(frozen=True)
class SpeechClipMixInput:
    """One timeline speech clip participating in RMS-relative music level calculation."""

    path: Path
    start_ms: int = 0
    duration_ms: int | None = None
    gain_db: float = 0.0


@dataclass(frozen=True)
class RmsMixResult:
    wav_path: Path
    m4a_path: Path | None
    voice_rms: float
    music_rms: float
    music_scale: float
    target_ratio: float
    achieved_relative_db: float | None
    duration_s: float
    sample_rate: int
    channels: int
    clipped_samples: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "wav_path": str(self.wav_path),
            "m4a_path": str(self.m4a_path) if self.m4a_path is not None else None,
            "voice_rms": round(self.voice_rms, 3),
            "music_rms": round(self.music_rms, 3),
            "music_scale": round(self.music_scale, 6),
            "target_ratio": round(self.target_ratio, 6),
            "achieved_relative_db": round(self.achieved_relative_db, 2)
            if self.achieved_relative_db is not None
            else None,
            "duration_s": round(self.duration_s, 3),
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "clipped_samples": self.clipped_samples,
        }


def ratio_from_db(relative_db: float) -> float:
    """Convert a relative dB gain offset (e.g. -26.0 dB) into a linear amplitude ratio."""
    if not math.isfinite(relative_db):
        raise ValueError("relative_db must be finite")
    return 10.0 ** (relative_db / 20.0)


def measure_active_rms(
    samples: array.array,
    *,
    silence_threshold: int = DEFAULT_SILENCE_THRESHOLD,
    max_samples: int | None = None,
) -> float:
    """Compute RMS over samples whose magnitude exceeds `silence_threshold`."""
    limit = len(samples) if max_samples is None else min(len(samples), max_samples)
    sq_sum = 0.0
    count = 0
    for idx in range(limit):
        val = samples[idx]
        if abs(val) > silence_threshold:
            sq_sum += float(val) * float(val)
            count += 1
    if count == 0:
        return 0.0
    return math.sqrt(sq_sum / count)


def measure_rms(samples: array.array, *, max_samples: int | None = None) -> float:
    """Compute unweighted RMS across all samples up to `max_samples`."""
    limit = len(samples) if max_samples is None else min(len(samples), max_samples)
    if limit <= 0:
        return 0.0
    sq_sum = 0.0
    for idx in range(limit):
        val = samples[idx]
        sq_sum += float(val) * float(val)
    return math.sqrt(sq_sum / limit)


def _measure_looped_rms(samples: array.array, total_samples: int) -> float:
    """Compute unweighted RMS across the exact `total_samples` sequence produced by looping `samples`."""
    n = len(samples)
    if n <= 0 or total_samples <= 0:
        return 0.0
    full_loops, rem = divmod(total_samples, n)
    sq_sum = 0.0
    if full_loops > 0:
        loop_sq = 0.0
        for val in samples:
            loop_sq += float(val) * float(val)
        sq_sum += full_loops * loop_sq
    if rem > 0:
        for idx in range(rem):
            val = samples[idx]
            sq_sum += float(val) * float(val)
    return math.sqrt(sq_sum / total_samples)


def _decode_to_pcm_wav(src: Path, dest: Path, *, sample_rate: int, channels: int, timeout_s: int = 120) -> Path:
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        "-i",
        str(src),
        "-vn",
        "-sn",
        "-dn",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(dest),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
        raise RmsMixError(f"failed decoding {src.name} to PCM WAV: {exc}") from exc
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 44:
        tail = proc.stderr.decode(errors="replace").strip()[-300:]
        raise RmsMixError(f"ffmpeg decode failed for {src.name}: {tail}")
    return dest


def _encode_aac_m4a(src_wav: Path, dest_m4a: Path, *, bitrate: str = "192k", timeout_s: int = 120) -> Path:
    dest_m4a = Path(dest_m4a)
    dest_m4a.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rms-mix-", suffix=".m4a", dir=dest_m4a.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        cmd = [
            _ffmpeg(),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-protocol_whitelist",
            "file",
            "-i",
            str(src_wav),
            "-c:a",
            "aac",
            "-b:a",
            bitrate,
            "-movflags",
            "+faststart",
            str(tmp),
        ]
        try:
            proc = run_bounded(cmd, timeout=timeout_s)
        except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
            raise RmsMixError(f"AAC encode failed: {exc}") from exc
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            tail = proc.stderr.decode(errors="replace").strip()[-300:]
            raise RmsMixError(f"ffmpeg AAC encode failed: {tail}")
        os.replace(tmp, dest_m4a)
        return dest_m4a
    finally:
        tmp.unlink(missing_ok=True)


def _read_pcm_16(wav_path: Path) -> tuple[wave._wave_params, array.array]:
    with wave.open(str(wav_path), "rb") as wf:
        params = wf.getparams()
        raw = wf.readframes(wf.getnframes())
    if params.sampwidth != 2:
        raise RmsMixError(f"{wav_path.name}: expected 16-bit PCM WAV")
    samples = array.array("h")
    samples.frombytes(raw)
    return params, samples


def _decode_music_window_to_pcm_wav(
    src: Path,
    dest: Path,
    *,
    sample_rate: int,
    channels: int,
    offset_ms: int = 0,
    duration_ms: int | None = None,
    loop_music: bool = False,
    timeout_s: int = 120,
) -> Path:
    in_args: list[str] = []
    if loop_music:
        in_args.extend(["-stream_loop", "-1"])
    if offset_ms > 0:
        in_args.extend(["-ss", f"{offset_ms / 1000:.3f}"])
    if duration_ms is not None and duration_ms > 0:
        in_args.extend(["-t", f"{duration_ms / 1000:.3f}"])
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        *in_args,
        "-i",
        str(src),
        "-vn",
        "-sn",
        "-dn",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(dest),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
        raise RmsMixError(f"failed decoding {src.name} to PCM WAV: {exc}") from exc
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 44:
        tail = proc.stderr.decode(errors="replace").strip()[-300:]
        raise RmsMixError(f"ffmpeg decode failed for {src.name}: {tail}")
    return dest


def _mix_speech_clips_to_pcm_wav(
    clips: Sequence[SpeechClipMixInput],
    dest: Path,
    *,
    sample_rate: int,
    channels: int,
    timeline_duration_ms: int | None = None,
    timeout_s: int = 120,
) -> Path:
    cl_layout = "mono" if channels == 1 else "stereo"
    in_args: list[str] = []
    filters: list[str] = []
    labels: list[str] = []
    for idx, clip in enumerate(clips):
        in_args.extend(["-i", str(clip.path)])
        parts = [f"aresample={sample_rate}", f"aformat=channel_layouts={cl_layout}"]
        if clip.duration_ms is not None and clip.duration_ms > 0:
            parts.append(f"atrim=0:{clip.duration_ms / 1000:.3f}")
        if clip.start_ms > 0:
            delay_arg = f"{clip.start_ms}" if channels == 1 else f"{clip.start_ms}|{clip.start_ms}"
            parts.append(f"adelay={delay_arg}")
        parts.append(f"volume={clip.gain_db}dB")
        filters.append(f"[{idx}:a]{','.join(parts)}[a{idx}]")
        labels.append(f"[a{idx}]")

    if len(labels) > 1:
        mix_expr = f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0"
    else:
        mix_expr = f"{labels[0]}anull"
    if timeline_duration_ms is not None and timeline_duration_ms > 0:
        mix_expr = f"{mix_expr},atrim=0:{timeline_duration_ms / 1000:.3f}"
    filters.append(f"{mix_expr}[speech]")

    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        *in_args,
        "-filter_complex",
        ";".join(filters),
        "-map",
        "[speech]",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(dest),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
        raise RmsMixError(f"failed mixing speech clips for RMS measurement: {exc}") from exc
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 44:
        tail = proc.stderr.decode(errors="replace").strip()[-300:]
        raise RmsMixError(f"ffmpeg speech mix decode failed: {tail}")
    return dest


def compute_timeline_relative_music_gain_db(
    speech_clips: Sequence[SpeechClipMixInput],
    music_path: Path,
    *,
    relative_db: float | None = None,
    music_ratio: float | None = None,
    music_offset_ms: int = 0,
    timeline_duration_ms: int | None = None,
    loop_music: bool = False,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = 1,
    silence_threshold: int = DEFAULT_SILENCE_THRESHOLD,
    analysis_window_s: float = DEFAULT_ANALYSIS_WINDOW_S,
    max_scale: float = DEFAULT_MAX_SCALE,
    allowed_root: Path | None = None,
) -> float:
    """Measure rendered speech mix (all clips with start/duration/gain_db) vs selected music window."""
    if music_ratio is not None and relative_db is not None:
        raise ValueError("specify either music_ratio or relative_db, not both")
    if relative_db is not None:
        target_ratio = ratio_from_db(relative_db)
    elif music_ratio is not None:
        target_ratio = float(music_ratio)
    else:
        target_ratio = DEFAULT_MUSIC_RATIO
    if not math.isfinite(target_ratio) or target_ratio <= 0.0 or target_ratio > 2.0:
        raise ValueError("target music ratio must be in (0.0, 2.0]")

    try:
        music_src = require_regular_file(music_path, allowed_root=allowed_root, label="music file")
        checked_clips = [
            SpeechClipMixInput(
                path=require_regular_file(clip.path, allowed_root=allowed_root, label="voiceover file"),
                start_ms=max(0, int(clip.start_ms)),
                duration_ms=int(clip.duration_ms) if clip.duration_ms is not None else None,
                gain_db=float(clip.gain_db),
            )
            for clip in speech_clips
        ]
    except PathGuardError as exc:
        raise RmsMixError(str(exc)) from exc

    window_samples = int(round(max(1.0, analysis_window_s) * sample_rate * channels))
    with tempfile.TemporaryDirectory(prefix="vs-rms-tl-gain-") as scratch:
        scratch_dir = Path(scratch)
        mu_wav = _decode_music_window_to_pcm_wav(
            music_src,
            scratch_dir / "music.wav",
            sample_rate=sample_rate,
            channels=channels,
            offset_ms=max(0, int(music_offset_ms)),
            duration_ms=timeline_duration_ms,
            loop_music=loop_music,
        )
        _mu_params, mu_samples = _read_pcm_16(mu_wav)
        if not mu_samples:
            raise RmsMixError("music audio contains no samples")
        music_rms = measure_rms(mu_samples, max_samples=window_samples)

        voice_rms = 0.0
        if checked_clips:
            vo_wav = _mix_speech_clips_to_pcm_wav(
                checked_clips,
                scratch_dir / "speech.wav",
                sample_rate=sample_rate,
                channels=channels,
                timeline_duration_ms=timeline_duration_ms,
            )
            _vo_params, vo_samples = _read_pcm_16(vo_wav)
            if vo_samples:
                voice_rms = measure_active_rms(
                    vo_samples, silence_threshold=silence_threshold, max_samples=window_samples
                )
                if voice_rms <= 0.0:
                    voice_rms = measure_active_rms(vo_samples, silence_threshold=0, max_samples=window_samples)

    if music_rms > 0.0 and voice_rms > 0.0:
        music_scale = min(max_scale, (voice_rms * target_ratio) / music_rms)
    else:
        music_scale = target_ratio
    return round(20.0 * math.log10(max(1e-6, music_scale)), 3)


def compute_relative_music_gain_db(
    voice_path: Path | None,
    music_path: Path,
    *,
    relative_db: float | None = None,
    music_ratio: float | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = 1,
    silence_threshold: int = DEFAULT_SILENCE_THRESHOLD,
    analysis_window_s: float = DEFAULT_ANALYSIS_WINDOW_S,
    max_scale: float = DEFAULT_MAX_SCALE,
    allowed_root: Path | None = None,
) -> float:
    """Measure active voice RMS and music RMS and return the music gain offset in dB for FFmpeg mixing."""
    if music_ratio is not None and relative_db is not None:
        raise ValueError("specify either music_ratio or relative_db, not both")
    if relative_db is not None:
        target_ratio = ratio_from_db(relative_db)
    elif music_ratio is not None:
        target_ratio = float(music_ratio)
    else:
        target_ratio = DEFAULT_MUSIC_RATIO
    if not math.isfinite(target_ratio) or target_ratio <= 0.0 or target_ratio > 2.0:
        raise ValueError("target music ratio must be in (0.0, 2.0]")

    try:
        music_src = require_regular_file(music_path, allowed_root=allowed_root, label="music file")
        voice_src = (
            require_regular_file(voice_path, allowed_root=allowed_root, label="voiceover file")
            if voice_path is not None
            else None
        )
    except PathGuardError as exc:
        raise RmsMixError(str(exc)) from exc

    window_samples = int(round(max(1.0, analysis_window_s) * sample_rate * channels))
    with tempfile.TemporaryDirectory(prefix="vs-rms-gain-") as scratch:
        scratch_dir = Path(scratch)
        mu_wav = _decode_to_pcm_wav(music_src, scratch_dir / "music.wav", sample_rate=sample_rate, channels=channels)
        _mu_params, mu_samples = _read_pcm_16(mu_wav)
        if not mu_samples:
            raise RmsMixError("music audio contains no samples")
        music_rms = measure_rms(mu_samples, max_samples=window_samples)

        voice_rms = 0.0
        if voice_src is not None:
            vo_wav = _decode_to_pcm_wav(
                voice_src, scratch_dir / "voice.wav", sample_rate=sample_rate, channels=channels
            )
            _vo_params, vo_samples = _read_pcm_16(vo_wav)
            if vo_samples:
                voice_rms = measure_active_rms(
                    vo_samples, silence_threshold=silence_threshold, max_samples=window_samples
                )
                if voice_rms <= 0.0:
                    voice_rms = measure_rms(vo_samples, max_samples=window_samples)

    if music_rms > 0.0 and voice_rms > 0.0:
        music_scale = min(max_scale, (voice_rms * target_ratio) / music_rms)
    else:
        music_scale = target_ratio
    return round(20.0 * math.log10(max(1e-6, music_scale)), 3)


def mix_voice_and_music_rms(
    voice_path: Path,
    music_path: Path,
    out_wav: Path,
    *,
    out_m4a: Path | None = None,
    music_ratio: float | None = None,
    relative_db: float | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = 1,
    silence_threshold: int = DEFAULT_SILENCE_THRESHOLD,
    analysis_window_s: float = DEFAULT_ANALYSIS_WINDOW_S,
    max_scale: float = DEFAULT_MAX_SCALE,
    aac_bitrate: str = "192k",
    allowed_root: Path | None = None,
) -> RmsMixResult:
    """Mix voiceover and music with music scaled relative to measured active voice RMS.

    Specify either `music_ratio` (linear ratio, e.g. `0.05` for 5% of active voice RMS) or
    `relative_db` (e.g. `-26.0` dB relative to voice RMS). Defaults to `music_ratio=0.05`.
    """
    try:
        voice_src = require_regular_file(voice_path, allowed_root=allowed_root, label="voiceover file")
        music_src = require_regular_file(music_path, allowed_root=allowed_root, label="music file")
        out_wav = reject_symlink_target(out_wav, allowed_root=allowed_root, label="out_wav")
        if out_m4a is not None:
            out_m4a = reject_symlink_target(out_m4a, allowed_root=allowed_root, label="out_m4a")
    except PathGuardError as exc:
        raise RmsMixError(str(exc)) from exc
    if music_ratio is not None and relative_db is not None:
        raise ValueError("specify either music_ratio or relative_db, not both")
    if relative_db is not None:
        target_ratio = ratio_from_db(relative_db)
    elif music_ratio is not None:
        target_ratio = float(music_ratio)
    else:
        target_ratio = DEFAULT_MUSIC_RATIO
    if not math.isfinite(target_ratio) or target_ratio < 0.0 or target_ratio > 2.0:
        raise ValueError("target music ratio must be between 0.0 and 2.0")
    if sample_rate <= 0 or channels not in (1, 2):
        raise ValueError("sample_rate must be positive and channels must be 1 or 2")

    with tempfile.TemporaryDirectory(prefix="vs-rms-mix-") as scratch:
        scratch_dir = Path(scratch)
        vo_wav = _decode_to_pcm_wav(voice_src, scratch_dir / "voice.wav", sample_rate=sample_rate, channels=channels)
        mu_wav = _decode_to_pcm_wav(music_src, scratch_dir / "music.wav", sample_rate=sample_rate, channels=channels)
        vo_params, vo_samples = _read_pcm_16(vo_wav)
        _mu_params, mu_samples = _read_pcm_16(mu_wav)

    if not vo_samples:
        raise RmsMixError("voiceover audio contains no samples")
    if not mu_samples:
        raise RmsMixError("music audio contains no samples")

    window_samples = int(round(max(1.0, analysis_window_s) * sample_rate * channels))
    voice_rms = measure_active_rms(vo_samples, silence_threshold=silence_threshold, max_samples=window_samples)
    if voice_rms <= 0.0:
        voice_rms = measure_rms(vo_samples, max_samples=window_samples)
    music_rms = _measure_looped_rms(mu_samples, len(vo_samples))

    if music_rms > 0.0 and voice_rms > 0.0:
        music_scale = min(max_scale, (voice_rms * target_ratio) / music_rms)
    else:
        music_scale = target_ratio

    mu_len = len(mu_samples)
    mixed = array.array("h", [0]) * len(vo_samples)
    clipped = 0
    for i, vo_val in enumerate(vo_samples):
        mu_val = mu_samples[i % mu_len]
        val = vo_val + int(round(mu_val * music_scale))
        if val > 32767:
            val = 32767
            clipped += 1
        elif val < -32768:
            val = -32768
            clipped += 1
        mixed[i] = val

    out_wav = Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rms-mix-", suffix=".wav", dir=out_wav.parent)
    os.close(fd)
    tmp_wav = Path(tmp_name)
    try:
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(vo_params.nchannels)
            wf.setsampwidth(2)
            wf.setframerate(vo_params.framerate)
            wf.writeframes(mixed.tobytes())
        os.replace(tmp_wav, out_wav)
    finally:
        tmp_wav.unlink(missing_ok=True)

    encoded_m4a: Path | None = None
    if out_m4a is not None:
        encoded_m4a = _encode_aac_m4a(out_wav, Path(out_m4a), bitrate=aac_bitrate)

    scaled_music_rms = music_rms * music_scale
    achieved_db = (
        20.0 * math.log10(scaled_music_rms / voice_rms) if voice_rms > 0.0 and scaled_music_rms > 0.0 else None
    )
    duration_s = (len(vo_samples) / channels) / float(sample_rate)

    return RmsMixResult(
        wav_path=out_wav,
        m4a_path=encoded_m4a,
        voice_rms=voice_rms,
        music_rms=music_rms,
        music_scale=music_scale,
        target_ratio=target_ratio,
        achieved_relative_db=achieved_db,
        duration_s=duration_s,
        sample_rate=sample_rate,
        channels=channels,
        clipped_samples=clipped,
    )
