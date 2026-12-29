"""Lookahead voice-activity sidechain music ducking, seamless loop extender, and PCM mixer.

Pure Python 3.13 standard-library DSP (`wave`, `array`, `math`, `io`, `sqlite3`, `hmac`,
`hashlib`) + Pydantic v2 models with zero heavy native audio/vision dependencies:

1. ``compute_ducking_envelope``: reads 16-bit PCM WAV narration safely (``O_NOFOLLOW``
   symlink rejection), computes ``20ms`` frame RMS dBFS, and synthesizes a click-free
   sidechain gain envelope with lookahead anticipation (so music ducks before plosives
   land), hold, and exponential attack/release ballistics.
2. ``extend_music_bed_seamlessly``: extends shorter music stems to an exact target
   duration via equal-power (``cos``/``sin``) crossfades, supporting both seamless
   wrap-around boundaries for infinite Shorts replay (``loop_for_shorts=True``) and
   smooth cosine tail fade-outs for longform exports.
3. ``mix_narration_music_and_sfx`` & ``build_ffmpeg_sidechain_filtergraph``: places
   timestamped scene/beat SFX cues with optional extra music ducking, sums narration +
   ducked bed + SFX in floating-point headroom through a ``C^1`` soft-knee ``tanh``
   peak ceiling (``ceiling_dbfs=-1.0``, zero clipped ``int16`` samples), verifies
   post-mix ``speech_to_bed_snr_db``, and emits shell-injection-safe ``ffmpeg``
   ``-filter_complex`` graphs.
4. ``AudioMixReceipt`` + ``verify_audio_mix_receipt`` + ``MusicDuckingStore``:
   HMAC-SHA256 signed mix telemetry receipts persisted in SQLite WAL with ``404``
   tenant isolation and ``422`` tamper rejection.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import math
import os
import re
import sqlite3
import stat
import sys
import uuid
import wave
from array import array
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

__all__ = [
    "AudioMixReceipt",
    "DuckingConfig",
    "DuckingEnvelope",
    "DuckingFrame",
    "MusicDuckingError",
    "MusicDuckingNotFoundError",
    "MusicDuckingStore",
    "MusicDuckingValidationError",
    "MusicLoopResult",
    "SfxCue",
    "build_ffmpeg_sidechain_filtergraph",
    "compute_ducking_envelope",
    "extend_music_bed_seamlessly",
    "mix_narration_music_and_sfx",
    "verify_audio_mix_receipt",
]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_FFMPEG_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:]{0,63}$")
_MIN_SIGNING_SECRET_BYTES = 16
_INT16_FULL_SCALE = 32767.0
_MIN_DBFS_FLOOR = -120.0


class MusicDuckingError(Exception):
    """Base error for music ducking and SFX mixer operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class MusicDuckingValidationError(MusicDuckingError, ValueError):
    """Raised with HTTP 422 semantics on invalid audio stems, parameters, or tampered receipts."""

    status_code: int = 422


class MusicDuckingNotFoundError(MusicDuckingError, LookupError):
    """Raised with HTTP 404 semantics on missing or cross-tenant receipt lookups."""

    status_code: int = 404


def _validate_safe_id(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise MusicDuckingValidationError(f"Invalid {field_name}: {value!r}")
    return cleaned


def _validate_signing_secret(secret: str | bytes) -> bytes:
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if len(raw) < _MIN_SIGNING_SECRET_BYTES:
        raise MusicDuckingValidationError(f"signing_secret must be at least {_MIN_SIGNING_SECRET_BYTES} bytes.")
    return raw


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    """Allow standard Darwin root symlinks (/var -> private/var) for OS temp dirs."""
    if sys.platform != "darwin" or candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path, *, label: str) -> Path:
    raw_path = Path(path)
    if not str(raw_path).strip():
        raise MusicDuckingValidationError(f"{label} must not be empty.")
    expanded = raw_path.expanduser()
    probe = expanded if expanded.is_absolute() else Path.cwd() / expanded
    parts = probe.parts
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink() and not _is_macos_private_root_symlink(cur):
            raise MusicDuckingValidationError(f"Symlink path rejected for {label}: {cur}")
    return probe


def _open_regular_file_bytes(path: Path | str, *, label: str, max_bytes: int = 256 * 1024 * 1024) -> bytes:
    checked = _reject_symlink_chain(Path(path), label=label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(checked), flags)
    except OSError as exc:
        raise MusicDuckingValidationError(f"Cannot safely open {label} at {checked}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MusicDuckingValidationError(f"{label} must be a regular file: {checked}")
        if st.st_size <= 0:
            raise MusicDuckingValidationError(f"{label} is empty: {checked}")
        if st.st_size > max_bytes:
            raise MusicDuckingValidationError(f"{label} exceeds {max_bytes} byte limit: {checked}")
        chunks: list[bytes] = []
        remaining = st.st_size
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_regular_file_bytes(path: Path | str, payload: bytes, *, label: str) -> Path:
    checked = _reject_symlink_chain(Path(path), label=label)
    checked.parent.mkdir(parents=True, exist_ok=True)
    if checked.exists() and checked.is_symlink():
        raise MusicDuckingValidationError(f"Refusing to overwrite symlink for {label}: {checked}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(checked), flags, 0o644)
    except OSError as exc:
        raise MusicDuckingValidationError(f"Cannot safely write {label} at {checked}: {exc}") from exc
    try:
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise MusicDuckingValidationError(f"Short write on {label}: {checked}")
            written += n
    finally:
        os.close(fd)
    os.chmod(checked, 0o644)
    return checked


def _read_pcm16_wav(path: Path | str, *, label: str) -> tuple[int, int, array[int]]:
    raw = _open_regular_file_bytes(path, label=label)
    try:
        with wave.open(io.BytesIO(raw), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sample_rate = wf.getframerate()
            n_frames = wf.getnframes()
            comp_type = wf.getcomptype()
            pcm_bytes = wf.readframes(n_frames)
    except (wave.Error, EOFError, ValueError) as exc:
        raise MusicDuckingValidationError(f"Corrupted or invalid WAV for {label}: {exc}") from exc

    if comp_type != "NONE":
        raise MusicDuckingValidationError(f"Compressed WAV ({comp_type}) unsupported for {label}.")
    if sampwidth != 2:
        raise MusicDuckingValidationError(f"{label} must be 16-bit PCM WAV (sampwidth=2, got {sampwidth}).")
    if channels not in (1, 2):
        raise MusicDuckingValidationError(f"{label} must have 1 or 2 channels (got {channels}).")
    if sample_rate < 8_000 or sample_rate > 96_000:
        raise MusicDuckingValidationError(f"{label} sample_rate out of bounds [8000, 96000]: {sample_rate}")
    expected_bytes = n_frames * channels * 2
    if n_frames <= 0 or len(pcm_bytes) < expected_bytes or len(pcm_bytes) == 0:
        raise MusicDuckingValidationError(f"{label} contains zero or truncated PCM frames.")

    samples = array("h")
    samples.frombytes(pcm_bytes[:expected_bytes])
    if sys.byteorder != "little":
        samples.byteswap()
    return sample_rate, channels, samples


def _write_pcm16_wav(
    path: Path | str,
    *,
    sample_rate: int,
    channels: int,
    samples: array[int],
    label: str,
) -> tuple[Path, bytes]:
    out_arr = array("h", samples)
    if sys.byteorder != "little":
        out_arr.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(out_arr.tobytes())
    wav_bytes = buf.getvalue()
    written_path = _write_regular_file_bytes(path, wav_bytes, label=label)
    return written_path, wav_bytes


def _db_to_linear(db: float) -> float:
    return math.pow(10.0, db / 20.0)


def _rms_dbfs(sum_sq: float, count: int) -> float:
    if count <= 0 or sum_sq <= 0.0:
        return _MIN_DBFS_FLOOR
    rms = math.sqrt(sum_sq / count)
    if rms <= 1e-6:
        return _MIN_DBFS_FLOOR
    return max(_MIN_DBFS_FLOOR, 20.0 * math.log10(rms))


def _normalize_channels_and_rate(
    samples: array[int],
    *,
    src_channels: int,
    src_rate: int,
    dst_channels: int,
    dst_rate: int,
) -> list[float]:
    """Convert int16 interleaved PCM into normalized [-1.0, 1.0] floats at dst_rate & dst_channels."""
    n_src_frames = len(samples) // src_channels
    # First build frame-aligned channels in normalized float
    if src_channels == dst_channels and src_rate == dst_rate:
        return [s / _INT16_FULL_SCALE for s in samples]

    # Convert channels at src_rate
    src_frames_ch: list[float] = [0.0] * (n_src_frames * dst_channels)
    if src_channels == 1 and dst_channels == 2:
        for i in range(n_src_frames):
            v = samples[i] / _INT16_FULL_SCALE
            src_frames_ch[2 * i] = v
            src_frames_ch[2 * i + 1] = v
    elif src_channels == 2 and dst_channels == 1:
        for i in range(n_src_frames):
            v = 0.5 * (samples[2 * i] + samples[2 * i + 1]) / _INT16_FULL_SCALE
            src_frames_ch[i] = v
    else:
        for i in range(len(samples)):
            src_frames_ch[i] = samples[i] / _INT16_FULL_SCALE

    if src_rate == dst_rate or n_src_frames <= 1:
        return src_frames_ch

    n_dst_frames = max(1, round(n_src_frames * dst_rate / src_rate))
    out: list[float] = [0.0] * (n_dst_frames * dst_channels)
    ratio = (n_src_frames - 1) / max(1, n_dst_frames - 1)
    for dst_idx in range(n_dst_frames):
        pos = dst_idx * ratio
        i0 = int(pos)
        i1 = min(n_src_frames - 1, i0 + 1)
        frac = pos - i0
        for ch in range(dst_channels):
            v0 = src_frames_ch[i0 * dst_channels + ch]
            v1 = src_frames_ch[i1 * dst_channels + ch]
            out[dst_idx * dst_channels + ch] = v0 + (v1 - v0) * frac
    return out


class DuckingConfig(BaseModel):
    """Sidechain voice-activity ducking envelope configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_ms: float = Field(default=20.0)
    speech_threshold_dbfs: float = Field(default=-38.0)
    lookahead_ms: float = Field(default=50.0)
    attack_ms: float = Field(default=45.0)
    hold_ms: float = Field(default=180.0)
    release_ms: float = Field(default=350.0)
    duck_gain_db: float = Field(default=-14.0)
    bed_gain_db: float = Field(default=-5.0)

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise MusicDuckingValidationError(str(exc)) from exc

    @model_validator(mode="after")
    def _check_bounds(self) -> DuckingConfig:
        for name, val in (
            ("frame_ms", self.frame_ms),
            ("speech_threshold_dbfs", self.speech_threshold_dbfs),
            ("lookahead_ms", self.lookahead_ms),
            ("attack_ms", self.attack_ms),
            ("hold_ms", self.hold_ms),
            ("release_ms", self.release_ms),
            ("duck_gain_db", self.duck_gain_db),
            ("bed_gain_db", self.bed_gain_db),
        ):
            if not math.isfinite(val):
                raise ValueError(f"{name} must be finite.")
        if not (2.0 <= self.frame_ms <= 100.0):
            raise ValueError("frame_ms must be within [2.0, 100.0].")
        if not (-90.0 <= self.speech_threshold_dbfs <= -3.0):
            raise ValueError("speech_threshold_dbfs must be within [-90.0, -3.0].")
        if not (0.0 <= self.lookahead_ms <= 500.0):
            raise ValueError("lookahead_ms must be within [0.0, 500.0].")
        if not (1.0 <= self.attack_ms <= 2_000.0):
            raise ValueError("attack_ms must be within [1.0, 2000.0].")
        if not (0.0 <= self.hold_ms <= 5_000.0):
            raise ValueError("hold_ms must be within [0.0, 5000.0].")
        if not (5.0 <= self.release_ms <= 10_000.0):
            raise ValueError("release_ms must be within [5.0, 10000.0].")
        if not (-48.0 <= self.duck_gain_db < 0.0):
            raise ValueError("duck_gain_db must be negative within [-48.0, 0.0).")
        if not (-36.0 <= self.bed_gain_db <= 6.0):
            raise ValueError("bed_gain_db must be within [-36.0, 6.0].")
        return self


class DuckingFrame(BaseModel):
    """Per-20ms frame speech activity and sidechain music gain telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_index: int
    start_s: float
    end_s: float
    narration_rms_dbfs: float
    is_speech: bool
    lookahead_active: bool
    hold_active: bool
    gain_db: float
    gain_linear: float


class DuckingEnvelope(BaseModel):
    """Computed lookahead sidechain gain envelope across a narration stem."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sample_rate_hz: int
    total_samples_per_channel: int
    duration_s: float
    frame_ms: float
    bed_gain_db: float
    duck_gain_db: float
    ducked_target_gain_db: float
    speech_frame_ratio: float
    min_gain_db: float
    max_gain_db: float
    frames: list[DuckingFrame]


class MusicLoopResult(BaseModel):
    """Summary of seamless equal-power music bed loop extension."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output_wav_path: str
    sample_rate_hz: int
    channels: int
    target_duration_s: float
    actual_duration_s: float
    total_frames: int
    loop_count: int
    crossfade_ms: float
    loop_for_shorts: bool
    loop_boundary_step_norm: float


class SfxCue(BaseModel):
    """Timestamped scene/beat sound-effect cue."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sfx_id: str
    wav_path: Path
    start_s: float = Field(default=0.0)
    gain_db: float = Field(default=-3.0)
    duck_music_extra_db: float = Field(default=-3.0)

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise MusicDuckingValidationError(str(exc)) from exc

    @model_validator(mode="after")
    def _validate_cue(self) -> SfxCue:
        _validate_safe_id(self.sfx_id, "sfx_id")
        if not math.isfinite(self.start_s) or self.start_s < 0.0:
            raise ValueError("start_s must be finite and >= 0.0.")
        if not math.isfinite(self.gain_db) or not (-48.0 <= self.gain_db <= 12.0):
            raise ValueError("gain_db must be within [-48.0, 12.0].")
        if not math.isfinite(self.duck_music_extra_db) or not (-24.0 <= self.duck_music_extra_db <= 0.0):
            raise ValueError("duck_music_extra_db must be within [-24.0, 0.0].")
        return self


class AudioMixReceipt(BaseModel):
    """HMAC-SHA256 signed receipt for a mixed narration + ducked music + SFX render."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    job_id: str
    output_wav_path: str
    output_sha256: str
    sample_rate_hz: int
    channels: int
    duration_s: float
    sfx_count: int
    ceiling_dbfs: float
    peak_dbfs: float
    clipped_sample_count: int
    speech_rms_dbfs: float
    ducked_music_during_speech_dbfs: float
    pause_music_rms_dbfs: float
    speech_to_bed_snr_db: float
    loop_for_shorts: bool
    created_at: str
    signature_hmac_sha256: str


def compute_ducking_envelope(
    narration_wav_path: Path | str,
    *,
    config: DuckingConfig | None = None,
) -> DuckingEnvelope:
    """Compute a smooth lookahead voice-activity sidechain gain envelope from a 16-bit WAV."""
    cfg = config or DuckingConfig()
    sample_rate, channels, samples = _read_pcm16_wav(narration_wav_path, label="narration_wav_path")
    total_frames_pcm = len(samples) // channels
    frame_len = max(1, round(sample_rate * cfg.frame_ms / 1000.0))
    n_env_frames = math.ceil(total_frames_pcm / frame_len)

    rms_dbfs_list: list[float] = []
    raw_speech: list[bool] = []
    for f_idx in range(n_env_frames):
        start_f = f_idx * frame_len
        end_f = min(total_frames_pcm, start_f + frame_len)
        sum_sq = 0.0
        count = (end_f - start_f) * channels
        for pcm_i in range(start_f * channels, end_f * channels):
            norm = samples[pcm_i] / _INT16_FULL_SCALE
            sum_sq += norm * norm
        dbfs = _rms_dbfs(sum_sq, count)
        rms_dbfs_list.append(dbfs)
        raw_speech.append(dbfs >= cfg.speech_threshold_dbfs)

    lookahead_frames = math.ceil(cfg.lookahead_ms / cfg.frame_ms) if cfg.lookahead_ms > 0.0 else 0
    hold_frames = round(cfg.hold_ms / cfg.frame_ms) if cfg.hold_ms > 0.0 else 0

    lookahead_flags = [False] * n_env_frames
    if lookahead_frames > 0:
        for f_idx, speaking in enumerate(raw_speech):
            if speaking:
                lo = max(0, f_idx - lookahead_frames)
                for k in range(lo, f_idx):
                    if not raw_speech[k]:
                        lookahead_flags[k] = True

    hold_flags = [False] * n_env_frames
    hold_remaining = 0
    for f_idx in range(n_env_frames):
        if raw_speech[f_idx]:
            hold_remaining = hold_frames
        elif hold_remaining > 0:
            if not lookahead_flags[f_idx]:
                hold_flags[f_idx] = True
            hold_remaining -= 1

    bed_db = cfg.bed_gain_db
    ducked_target_db = cfg.bed_gain_db + cfg.duck_gain_db
    alpha_attack = 1.0 - math.exp(-cfg.frame_ms / cfg.attack_ms)
    alpha_release = 1.0 - math.exp(-math.log(4.0) * cfg.frame_ms / cfg.release_ms)

    current_db = bed_db
    env_frames: list[DuckingFrame] = []
    for f_idx in range(n_env_frames):
        active = raw_speech[f_idx] or lookahead_flags[f_idx] or hold_flags[f_idx]
        target_db = ducked_target_db if active else bed_db
        if target_db < current_db:
            current_db += alpha_attack * (target_db - current_db)
        else:
            current_db += alpha_release * (target_db - current_db)
        start_s = (f_idx * frame_len) / sample_rate
        end_s = min(total_frames_pcm, (f_idx + 1) * frame_len) / sample_rate
        env_frames.append(
            DuckingFrame(
                frame_index=f_idx,
                start_s=round(start_s, 6),
                end_s=round(end_s, 6),
                narration_rms_dbfs=round(rms_dbfs_list[f_idx], 4),
                is_speech=raw_speech[f_idx],
                lookahead_active=lookahead_flags[f_idx],
                hold_active=hold_flags[f_idx],
                gain_db=round(current_db, 5),
                gain_linear=round(_db_to_linear(current_db), 6),
            )
        )

    speech_count = sum(1 for flag in raw_speech if flag)
    gains = [fr.gain_db for fr in env_frames]
    return DuckingEnvelope(
        sample_rate_hz=sample_rate,
        total_samples_per_channel=total_frames_pcm,
        duration_s=round(total_frames_pcm / sample_rate, 6),
        frame_ms=cfg.frame_ms,
        bed_gain_db=bed_db,
        duck_gain_db=cfg.duck_gain_db,
        ducked_target_gain_db=ducked_target_db,
        speech_frame_ratio=round(speech_count / max(1, n_env_frames), 6),
        min_gain_db=min(gains),
        max_gain_db=max(gains),
        frames=env_frames,
    )


def _extend_float_bed_frames(
    stem_floats: list[float],
    *,
    channels: int,
    sample_rate: int,
    target_frames: int,
    crossfade_ms: float,
    loop_for_shorts: bool,
    fade_out_ms: float,
) -> tuple[list[float], int]:
    stem_frames = len(stem_floats) // channels
    xfade_frames = round(crossfade_ms * sample_rate / 1000.0) if crossfade_ms > 0.0 else 0
    needed_frames = target_frames + (xfade_frames if loop_for_shorts else 0)

    if xfade_frames > 0 and stem_frames <= 2 * xfade_frames and stem_frames < needed_frames:
        raise MusicDuckingValidationError(
            f"Music stem ({stem_frames / sample_rate:.3f}s) must exceed 2 * crossfade_ms "
            f"({2.0 * crossfade_ms / 1000.0:.3f}s) for seamless looping."
        )

    buf = list(stem_floats)
    buf_frames = stem_frames
    loop_count = 1

    while buf_frames < needed_frames:
        if xfade_frames > 0:
            overlap_start_buf = (buf_frames - xfade_frames) * channels
            for k in range(xfade_frames):
                theta = (k / max(1, xfade_frames - 1)) * (0.5 * math.pi)
                w_out = math.cos(theta)
                w_in = math.sin(theta)
                b_base = overlap_start_buf + k * channels
                s_base = k * channels
                for ch in range(channels):
                    buf[b_base + ch] = buf[b_base + ch] * w_out + stem_floats[s_base + ch] * w_in
            buf.extend(stem_floats[xfade_frames * channels :])
            buf_frames += stem_frames - xfade_frames
        else:
            buf.extend(stem_floats)
            buf_frames += stem_frames
        loop_count += 1

    out = buf[: target_frames * channels]

    if loop_for_shorts and xfade_frames > 0 and xfade_frames < target_frames:
        # Fold frames [target_frames .. target_frames + xfade_frames) into [0 .. xfade_frames)
        # using equal-power weights so out[0] == buf[target_frames], seamlessly continuing
        # out[target_frames - 1] == buf[target_frames - 1] on infinite Shorts replay!
        tail_offset = target_frames * channels
        for k in range(xfade_frames):
            theta = (k / max(1, xfade_frames - 1)) * (0.5 * math.pi)
            w_wrap = math.cos(theta)
            w_head = math.sin(theta)
            base = k * channels
            for ch in range(channels):
                out[base + ch] = buf[tail_offset + base + ch] * w_wrap + out[base + ch] * w_head
    elif not loop_for_shorts and fade_out_ms > 0.0:
        fade_frames = min(target_frames, round(fade_out_ms * sample_rate / 1000.0))
        if fade_frames > 0:
            fade_start = target_frames - fade_frames
            for k in range(fade_frames):
                gain = 0.5 * (1.0 + math.cos(math.pi * k / max(1, fade_frames - 1)))
                base = (fade_start + k) * channels
                for ch in range(channels):
                    out[base + ch] *= gain

    return out, loop_count


def extend_music_bed_seamlessly(
    music_wav_path: Path | str,
    output_wav_path: Path | str,
    *,
    target_duration_s: float,
    crossfade_ms: float = 250.0,
    loop_for_shorts: bool = False,
    fade_out_ms: float = 600.0,
) -> MusicLoopResult:
    """Loop or trim a 16-bit PCM WAV music bed to exact target_duration_s via equal-power crossfades."""
    for name, val in (
        ("target_duration_s", target_duration_s),
        ("crossfade_ms", crossfade_ms),
        ("fade_out_ms", fade_out_ms),
    ):
        if not math.isfinite(val):
            raise MusicDuckingValidationError(f"{name} must be finite.")
    if target_duration_s <= 0.0 or target_duration_s > 7_200.0:
        raise MusicDuckingValidationError("target_duration_s must be within (0.0, 7200.0].")
    if crossfade_ms < 0.0 or crossfade_ms > 5_000.0:
        raise MusicDuckingValidationError("crossfade_ms must be within [0.0, 5000.0].")
    if fade_out_ms < 0.0 or fade_out_ms > 10_000.0:
        raise MusicDuckingValidationError("fade_out_ms must be within [0.0, 10000.0].")

    sample_rate, channels, raw_samples = _read_pcm16_wav(music_wav_path, label="music_wav_path")
    target_frames = max(1, round(target_duration_s * sample_rate))
    stem_floats = [s / _INT16_FULL_SCALE for s in raw_samples]

    extended_floats, loop_count = _extend_float_bed_frames(
        stem_floats,
        channels=channels,
        sample_rate=sample_rate,
        target_frames=target_frames,
        crossfade_ms=crossfade_ms,
        loop_for_shorts=loop_for_shorts,
        fade_out_ms=fade_out_ms,
    )

    pcm_out = array(
        "h",
        (max(-32767, min(32767, round(v * _INT16_FULL_SCALE))) for v in extended_floats),
    )
    written_path, _ = _write_pcm16_wav(
        output_wav_path,
        sample_rate=sample_rate,
        channels=channels,
        samples=pcm_out,
        label="output_wav_path",
    )

    max_wrap_step = 0.0
    if target_frames >= 2:
        last_base = (target_frames - 1) * channels
        for ch in range(channels):
            step = abs(extended_floats[ch] - extended_floats[last_base + ch])
            if step > max_wrap_step:
                max_wrap_step = step

    return MusicLoopResult(
        output_wav_path=str(written_path),
        sample_rate_hz=sample_rate,
        channels=channels,
        target_duration_s=target_duration_s,
        actual_duration_s=round(target_frames / sample_rate, 6),
        total_frames=target_frames,
        loop_count=loop_count,
        crossfade_ms=crossfade_ms,
        loop_for_shorts=loop_for_shorts,
        loop_boundary_step_norm=round(max_wrap_step, 6),
    )


def _soft_knee_limit(sample: float, *, ceiling_linear: float) -> float:
    """Smooth C^1 soft-knee tanh limiter strictly bounded below ceiling_linear."""
    safe_ceiling = ceiling_linear * (32766.0 / _INT16_FULL_SCALE)
    knee = 0.75 * safe_ceiling
    mag = abs(sample)
    if mag <= knee:
        return sample
    headroom = safe_ceiling - knee
    compressed = knee + headroom * math.tanh((mag - knee) / max(1e-9, headroom))
    return math.copysign(compressed, sample)


def _receipt_signing_payload(data: dict[str, Any]) -> bytes:
    canonical = {k: v for k, v in data.items() if k != "signature_hmac_sha256"}
    return json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_receipt_hmac(data: dict[str, Any], secret_bytes: bytes) -> str:
    return hmac.new(secret_bytes, _receipt_signing_payload(data), hashlib.sha256).hexdigest()


def verify_audio_mix_receipt(
    receipt: AudioMixReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify HMAC-SHA256 integrity of an AudioMixReceipt; raises 422 on tamper."""
    secret_bytes = _validate_signing_secret(signing_secret)
    expected = _compute_receipt_hmac(receipt.model_dump(mode="json"), secret_bytes)
    if not hmac.compare_digest(expected, receipt.signature_hmac_sha256):
        raise MusicDuckingValidationError("AudioMixReceipt HMAC signature verification failed.")
    return True


def mix_narration_music_and_sfx(
    *,
    tenant_id: str,
    job_id: str,
    narration_wav_path: Path | str,
    music_wav_path: Path | str,
    output_wav_path: Path | str,
    signing_secret: str | bytes,
    sfx_cues: Sequence[SfxCue] = (),
    ducking_config: DuckingConfig | None = None,
    ceiling_dbfs: float = -1.0,
    loop_for_shorts: bool = True,
    crossfade_ms: float = 250.0,
    fade_out_ms: float = 600.0,
) -> AudioMixReceipt:
    """Mix 16-bit PCM narration, ducked music bed, and timestamped SFX cues with soft peak limiting."""
    clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
    clean_job = _validate_safe_id(job_id, "job_id")
    secret_bytes = _validate_signing_secret(signing_secret)

    if not math.isfinite(ceiling_dbfs) or not (-12.0 <= ceiling_dbfs <= -0.1):
        raise MusicDuckingValidationError("ceiling_dbfs must be finite within [-12.0, -0.1].")

    cfg = ducking_config or DuckingConfig()
    vo_rate, vo_ch, vo_raw = _read_pcm16_wav(narration_wav_path, label="narration_wav_path")
    bed_rate, bed_ch, bed_raw = _read_pcm16_wav(music_wav_path, label="music_wav_path")

    out_rate = vo_rate
    out_channels = max(vo_ch, bed_ch)
    total_frames = len(vo_raw) // vo_ch

    vo_floats = _normalize_channels_and_rate(
        vo_raw,
        src_channels=vo_ch,
        src_rate=vo_rate,
        dst_channels=out_channels,
        dst_rate=out_rate,
    )
    bed_stem_floats = _normalize_channels_and_rate(
        bed_raw,
        src_channels=bed_ch,
        src_rate=bed_rate,
        dst_channels=out_channels,
        dst_rate=out_rate,
    )
    bed_extended, _ = _extend_float_bed_frames(
        bed_stem_floats,
        channels=out_channels,
        sample_rate=out_rate,
        target_frames=total_frames,
        crossfade_ms=crossfade_ms,
        loop_for_shorts=loop_for_shorts,
        fade_out_ms=fade_out_ms,
    )

    envelope = compute_ducking_envelope(narration_wav_path, config=cfg)
    frame_len = max(1, round(out_rate * cfg.frame_ms / 1000.0))
    n_env_frames = len(envelope.frames)

    # Build per-frame linear gain knot array (+1 endpoint for smooth sample-level linear interpolation)
    knot_gains_db = [fr.gain_db for fr in envelope.frames]
    knot_gains_db.append(knot_gains_db[-1])

    # Place SFX cues into sfx_bus and apply smooth extra music ducking over active SFX windows
    sfx_bus = [0.0] * (total_frames * out_channels)
    sfx_extra_db = [0.0] * (n_env_frames + 1)
    seen_sfx_ids: set[str] = set()
    for cue in sfx_cues:
        if cue.sfx_id in seen_sfx_ids:
            raise MusicDuckingValidationError(f"Duplicate sfx_id: {cue.sfx_id!r}")
        seen_sfx_ids.add(cue.sfx_id)
        sfx_rate, sfx_ch, sfx_raw = _read_pcm16_wav(cue.wav_path, label=f"sfx_cue[{cue.sfx_id}]")
        sfx_floats = _normalize_channels_and_rate(
            sfx_raw,
            src_channels=sfx_ch,
            src_rate=sfx_rate,
            dst_channels=out_channels,
            dst_rate=out_rate,
        )
        start_frame = round(cue.start_s * out_rate)
        if start_frame >= total_frames:
            continue
        sfx_frames = len(sfx_floats) // out_channels
        end_frame = min(total_frames, start_frame + sfx_frames)
        sfx_gain = _db_to_linear(cue.gain_db)
        for idx_f in range(start_frame, end_frame):
            s_off = (idx_f - start_frame) * out_channels
            d_off = idx_f * out_channels
            for ch in range(out_channels):
                sfx_bus[d_off + ch] += sfx_floats[s_off + ch] * sfx_gain

        if cue.duck_music_extra_db < 0.0:
            env_lo = max(0, start_frame // frame_len)
            env_hi = min(n_env_frames, math.ceil(end_frame / frame_len))
            for k in range(env_lo, env_hi + 1):
                sfx_extra_db[k] = min(sfx_extra_db[k], cue.duck_music_extra_db)

    knot_linear = [_db_to_linear(knot_gains_db[k] + sfx_extra_db[k]) for k in range(n_env_frames + 1)]

    # Apply sample-interpolated ducking gain to music bed (zero zipper clicks)
    ducked_bed = [0.0] * (total_frames * out_channels)
    for f_idx in range(n_env_frames):
        f_start = f_idx * frame_len
        f_end = min(total_frames, f_start + frame_len)
        span = max(1, f_end - f_start)
        g0 = knot_linear[f_idx]
        dg = (knot_linear[f_idx + 1] - g0) / span
        for pcm_f in range(f_start, f_end):
            g = g0 + dg * (pcm_f - f_start)
            base = pcm_f * out_channels
            for ch in range(out_channels):
                ducked_bed[base + ch] = bed_extended[base + ch] * g

    # Measure speech vs ducked-bed SNR and pause swell directly on post-ducked waveforms
    speech_sq = 0.0
    speech_n = 0
    ducked_during_speech_sq = 0.0
    pause_bed_sq = 0.0
    pause_n = 0

    for f_idx, fr in enumerate(envelope.frames):
        f_start = f_idx * frame_len
        f_end = min(total_frames, f_start + frame_len)
        sample_start = f_start * out_channels
        sample_end = f_end * out_channels
        if fr.is_speech:
            for i in range(sample_start, sample_end):
                speech_sq += vo_floats[i] * vo_floats[i]
                ducked_during_speech_sq += ducked_bed[i] * ducked_bed[i]
            speech_n += sample_end - sample_start
        elif not fr.lookahead_active and not fr.hold_active:
            for i in range(sample_start, sample_end):
                pause_bed_sq += ducked_bed[i] * ducked_bed[i]
            pause_n += sample_end - sample_start

    speech_rms_dbfs = _rms_dbfs(speech_sq, speech_n)
    ducked_music_speech_dbfs = _rms_dbfs(ducked_during_speech_sq, speech_n)
    pause_music_dbfs = _rms_dbfs(pause_bed_sq, pause_n)
    snr_db = speech_rms_dbfs - ducked_music_speech_dbfs if speech_n > 0 else 0.0

    # Sum master mix and apply soft-knee ceiling limiter
    ceiling_linear = _db_to_linear(ceiling_dbfs)
    pcm_master = array("h", [0] * (total_frames * out_channels))
    max_abs_int16 = 0
    clipped_count = 0

    for i in range(total_frames * out_channels):
        raw_mix = vo_floats[i] + ducked_bed[i] + sfx_bus[i]
        limited = _soft_knee_limit(raw_mix, ceiling_linear=ceiling_linear)
        quantized = round(limited * _INT16_FULL_SCALE)
        if quantized >= 32767 or quantized <= -32767:
            clipped_count += 1
            quantized = max(-32767, min(32767, quantized))
        abs_q = abs(quantized)
        if abs_q > max_abs_int16:
            max_abs_int16 = abs_q
        pcm_master[i] = quantized

    written_path, wav_bytes = _write_pcm16_wav(
        output_wav_path,
        sample_rate=out_rate,
        channels=out_channels,
        samples=pcm_master,
        label="output_wav_path",
    )
    output_sha256 = hashlib.sha256(wav_bytes).hexdigest()
    peak_dbfs = 20.0 * math.log10(max_abs_int16 / _INT16_FULL_SCALE) if max_abs_int16 > 0 else _MIN_DBFS_FLOOR

    unsigned_data: dict[str, Any] = {
        "receipt_id": f"mix_{uuid.uuid4().hex}",
        "tenant_id": clean_tenant,
        "job_id": clean_job,
        "output_wav_path": str(written_path),
        "output_sha256": output_sha256,
        "sample_rate_hz": out_rate,
        "channels": out_channels,
        "duration_s": round(total_frames / out_rate, 6),
        "sfx_count": len(sfx_cues),
        "ceiling_dbfs": round(ceiling_dbfs, 4),
        "peak_dbfs": round(peak_dbfs, 4),
        "clipped_sample_count": clipped_count,
        "speech_rms_dbfs": round(speech_rms_dbfs, 4),
        "ducked_music_during_speech_dbfs": round(ducked_music_speech_dbfs, 4),
        "pause_music_rms_dbfs": round(pause_music_dbfs, 4),
        "speech_to_bed_snr_db": round(snr_db, 4),
        "loop_for_shorts": loop_for_shorts,
        "created_at": datetime.now(UTC).isoformat(),
    }
    sig = _compute_receipt_hmac(unsigned_data, secret_bytes)
    return AudioMixReceipt(**unsigned_data, signature_hmac_sha256=sig)


def build_ffmpeg_sidechain_filtergraph(
    *,
    ducking_config: DuckingConfig | None = None,
    sfx_cues: Sequence[SfxCue] = (),
    ceiling_dbfs: float = -1.0,
    narration_label: str = "0:a",
    music_label: str = "1:a",
    sfx_start_input_index: int = 2,
    output_label: str = "mix_out",
) -> str:
    """Build a deterministic, shell-injection-safe ffmpeg -filter_complex sidechain graph."""
    cfg = ducking_config or DuckingConfig()
    for name, label in (
        ("narration_label", narration_label),
        ("music_label", music_label),
        ("output_label", output_label),
    ):
        if not _SAFE_FFMPEG_LABEL_RE.match(label):
            raise MusicDuckingValidationError(f"Unsafe ffmpeg stream label for {name}: {label!r}")
    if sfx_start_input_index < 0 or sfx_start_input_index > 128:
        raise MusicDuckingValidationError("sfx_start_input_index must be within [0, 128].")
    if not math.isfinite(ceiling_dbfs) or not (-12.0 <= ceiling_dbfs <= -0.1):
        raise MusicDuckingValidationError("ceiling_dbfs must be finite within [-12.0, -0.1].")

    threshold_lin = max(0.000976563, min(1.0, _db_to_linear(cfg.speech_threshold_dbfs)))
    ratio = max(2.0, min(20.0, round(abs(cfg.duck_gain_db) / 1.75, 2)))
    ceiling_lin = max(0.0625, min(1.0, _db_to_linear(ceiling_dbfs)))

    chains: list[str] = [
        f"[{narration_label}]asplit=2[vo_main][vo_sc]",
        f"[{music_label}]volume={cfg.bed_gain_db:.2f}dB[music_bed]",
        (
            f"[music_bed][vo_sc]sidechaincompress="
            f"threshold={threshold_lin:.6f}:"
            f"ratio={ratio:.2f}:"
            f"attack={cfg.attack_ms:.1f}:"
            f"release={cfg.release_ms:.1f}:"
            f"makeup=1[music_ducked]"
        ),
    ]

    mix_inputs = ["[vo_main]", "[music_ducked]"]
    seen_ids: set[str] = set()
    for idx, cue in enumerate(sfx_cues):
        if cue.sfx_id in seen_ids:
            raise MusicDuckingValidationError(f"Duplicate sfx_id in filtergraph: {cue.sfx_id!r}")
        seen_ids.add(cue.sfx_id)
        in_idx = sfx_start_input_index + idx
        delay_ms = round(cue.start_s * 1000.0)
        pad_label = f"sfx_{idx}"
        chains.append(f"[{in_idx}:a]volume={cue.gain_db:.2f}dB,adelay={delay_ms}:all=1[{pad_label}]")
        mix_inputs.append(f"[{pad_label}]")

    chains.append(f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:normalize=0:dropout_transition=0[pre_limit]")
    chains.append(f"[pre_limit]alimiter=limit={ceiling_lin:.6f}:attack=5:release=50:level=false[{output_label}]")
    return ";".join(chains)


class MusicDuckingStore:
    """SQLite WAL store for HMAC-signed AudioMixReceipt records with strict tenant isolation."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        self._db_path = _reject_symlink_chain(Path(db_path), label="db_path")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if self._db_path.exists() and self._db_path.is_symlink():
            raise MusicDuckingValidationError(f"Symlink db_path rejected: {self._db_path}")
        self._secret_bytes = _validate_signing_secret(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"MusicDuckingStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.exists() and self._db_path.is_symlink():
            raise MusicDuckingValidationError(f"Symlink db_path rejected: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audio_mix_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    output_wav_path TEXT NOT NULL,
                    output_sha256 TEXT NOT NULL,
                    sample_rate_hz INTEGER NOT NULL,
                    channels INTEGER NOT NULL,
                    duration_s REAL NOT NULL,
                    sfx_count INTEGER NOT NULL,
                    ceiling_dbfs REAL NOT NULL,
                    peak_dbfs REAL NOT NULL,
                    clipped_sample_count INTEGER NOT NULL,
                    speech_rms_dbfs REAL NOT NULL,
                    ducked_music_during_speech_dbfs REAL NOT NULL,
                    pause_music_rms_dbfs REAL NOT NULL,
                    speech_to_bed_snr_db REAL NOT NULL,
                    loop_for_shorts INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hmac_sha256 TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audio_mix_receipts_tenant_job
                ON audio_mix_receipts (tenant_id, job_id, created_at)
                """
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def inspect_pragmas(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            bt = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}
        finally:
            conn.close()

    def save_mix_receipt(self, receipt: AudioMixReceipt) -> AudioMixReceipt:
        verify_audio_mix_receipt(receipt, signing_secret=self._secret_bytes)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO audio_mix_receipts (
                    receipt_id, tenant_id, job_id, output_wav_path, output_sha256,
                    sample_rate_hz, channels, duration_s, sfx_count, ceiling_dbfs,
                    peak_dbfs, clipped_sample_count, speech_rms_dbfs,
                    ducked_music_during_speech_dbfs, pause_music_rms_dbfs,
                    speech_to_bed_snr_db, loop_for_shorts, created_at,
                    signature_hmac_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.tenant_id,
                    receipt.job_id,
                    receipt.output_wav_path,
                    receipt.output_sha256,
                    receipt.sample_rate_hz,
                    receipt.channels,
                    receipt.duration_s,
                    receipt.sfx_count,
                    receipt.ceiling_dbfs,
                    receipt.peak_dbfs,
                    receipt.clipped_sample_count,
                    receipt.speech_rms_dbfs,
                    receipt.ducked_music_during_speech_dbfs,
                    receipt.pause_music_rms_dbfs,
                    receipt.speech_to_bed_snr_db,
                    1 if receipt.loop_for_shorts else 0,
                    receipt.created_at,
                    receipt.signature_hmac_sha256,
                ),
            )
            conn.execute("COMMIT")
            return receipt
        except sqlite3.IntegrityError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise MusicDuckingValidationError(f"Duplicate receipt_id {receipt.receipt_id!r}") from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _row_to_receipt(self, row: sqlite3.Row) -> AudioMixReceipt:
        rec = AudioMixReceipt(
            receipt_id=str(row["receipt_id"]),
            tenant_id=str(row["tenant_id"]),
            job_id=str(row["job_id"]),
            output_wav_path=str(row["output_wav_path"]),
            output_sha256=str(row["output_sha256"]),
            sample_rate_hz=int(row["sample_rate_hz"]),
            channels=int(row["channels"]),
            duration_s=float(row["duration_s"]),
            sfx_count=int(row["sfx_count"]),
            ceiling_dbfs=float(row["ceiling_dbfs"]),
            peak_dbfs=float(row["peak_dbfs"]),
            clipped_sample_count=int(row["clipped_sample_count"]),
            speech_rms_dbfs=float(row["speech_rms_dbfs"]),
            ducked_music_during_speech_dbfs=float(row["ducked_music_during_speech_dbfs"]),
            pause_music_rms_dbfs=float(row["pause_music_rms_dbfs"]),
            speech_to_bed_snr_db=float(row["speech_to_bed_snr_db"]),
            loop_for_shorts=bool(row["loop_for_shorts"]),
            created_at=str(row["created_at"]),
            signature_hmac_sha256=str(row["signature_hmac_sha256"]),
        )
        verify_audio_mix_receipt(rec, signing_secret=self._secret_bytes)
        return rec

    def get_mix_receipt(self, tenant_id: str, receipt_id: str) -> AudioMixReceipt:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_id = _validate_safe_id(receipt_id, "receipt_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM audio_mix_receipts WHERE receipt_id = ? AND tenant_id = ?",
                (clean_id, clean_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise MusicDuckingNotFoundError(f"AudioMixReceipt {clean_id!r} not found for tenant {clean_tenant!r}.")
        return self._row_to_receipt(row)

    def list_mix_receipts(
        self,
        tenant_id: str,
        *,
        job_id: str | None = None,
    ) -> list[AudioMixReceipt]:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        conn = self._connect()
        try:
            if job_id is not None:
                clean_job = _validate_safe_id(job_id, "job_id")
                rows = conn.execute(
                    """
                    SELECT * FROM audio_mix_receipts
                    WHERE tenant_id = ? AND job_id = ?
                    ORDER BY created_at ASC
                    """,
                    (clean_tenant, clean_job),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM audio_mix_receipts
                    WHERE tenant_id = ?
                    ORDER BY created_at ASC
                    """,
                    (clean_tenant,),
                ).fetchall()
        finally:
            conn.close()
        return [self._row_to_receipt(r) for r in rows]
