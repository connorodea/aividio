"""Perceptual golden-frame, PCM audio envelope, and container contract regression suite.

Provides deterministic cross-platform render verification without OpenCV or NumPy:
1. Pure `PIL` + `math` visual comparator (`compare_golden_frame_sequence`) computing
   PSNR (dB), 8x8 block structural similarity (`block_ssim`), 64-bit `dHash` Hamming
   distance, and 4x4 tile local MAE (`max_tile_mae`) with `<= 36_000_000` pixel guard.
2. Stdlib `wave` + `array` 16-bit PCM audio comparator (`compare_golden_pcm_audio`)
   auditing `<= 20ms` duration drift, 50ms windowed RMS dBFS envelope delta/correlation,
   silence dropouts, and `0 dBFS` digital clipping.
3. Container stream metadata contract verifier (`verify_container_stream_contract`) for
   YouTube Shorts (`1080x1920`) and Longform (`1920x1080`) `yuv420p`/`bt709`/`faststart`.
4. SQLite WAL `GoldenBaselineStore` enforcing audited CAS baseline ratchets (`409` on
   stale digest) and HMAC-SHA256 `GoldenRegressionReceipt` tamper checks (`422`).
"""

from __future__ import annotations

import array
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
import wave
from contextlib import closing
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VisualRegressionClass = Literal[
    "EXACT_OR_SUBPIXEL_EQUIVALENT",
    "TOLERATED_CODEC_DRIFT",
    "VISUAL_REGRESSION_DETECTED",
]

AudioRegressionVerdict = Literal[
    "AUDIO_EQUIVALENT",
    "AUDIO_REGRESSION_DETECTED",
]

GateAction = Literal["ALLOW", "BLOCK"]

MAX_GOLDEN_FRAME_PIXELS: int = 36_000_000
FINITE_IDENTICAL_PSNR_DB: float = 99.0
PCM16_FULL_SCALE: float = 32768.0
PCM16_CLIP_THRESHOLD: int = 32766
SILENCE_FLOOR_DBFS: float = -100.0
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class GoldenRegressionError(Exception):
    """Base typed error for golden render regression and baseline ratchet operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class GoldenRegressionValidationError(GoldenRegressionError):
    """Raised on pixel-bomb inputs, invalid WAV/paths, rubber-stamp ratchets, or receipt tamper (HTTP 422)."""

    status_code: int = 422


class GoldenBaselineNotFoundError(GoldenRegressionError):
    """Raised when a golden baseline does not exist within the tenant/suite scope (HTTP 404)."""

    status_code: int = 404


class BaselineStalePreconditionError(GoldenRegressionError):
    """Raised when `ratify_golden_baseline` fails compare-and-swap on `previous_baseline_sha256` (HTTP 409)."""

    status_code: int = 409


class GoldenSigningKey:
    """HMAC-SHA256 signing key holder with redacted `repr` and `str` representations."""

    __slots__ = ("_key_id", "_raw_bytes")

    def __init__(self, *, key_id: str, raw_bytes: bytes) -> None:
        clean_id = key_id.strip()
        if not clean_id:
            raise GoldenRegressionValidationError("key_id must be non-empty.")
        if len(raw_bytes) < 16:
            raise GoldenRegressionValidationError("Signing key material must be at least 16 bytes.")
        self._key_id = clean_id
        self._raw_bytes = bytes(raw_bytes)

    @classmethod
    def from_raw_bytes(cls, *, key_id: str, raw_key: bytes) -> GoldenSigningKey:
        return cls(key_id=key_id, raw_bytes=raw_key)

    @property
    def key_id(self) -> str:
        return self._key_id

    def sign_bytes(self, payload: bytes) -> str:
        return hmac.new(self._raw_bytes, payload, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return f"GoldenSigningKey(key_id={self._key_id!r}, material='***REDACTED***')"

    def __str__(self) -> str:
        return f"GoldenSigningKey(key_id={self._key_id}, material=***REDACTED***)"


def _read_safe_file_bytes(file_path: Path) -> bytes:
    raw = Path(file_path)
    if raw.is_symlink():
        raise GoldenRegressionValidationError(f"Symlink file path is forbidden: {raw}")
    probe = raw if raw.is_absolute() else (Path.cwd() / raw)
    for candidate in (probe, *probe.parents):
        if candidate.exists() or candidate.is_symlink():
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode):
                raise GoldenRegressionValidationError(f"Symlink component in path is forbidden: {candidate}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(probe), flags)
    except OSError as exc:
        raise GoldenRegressionValidationError(f"Unable to open file safely: {probe}") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read()
    except OSError as exc:
        raise GoldenRegressionValidationError(f"Failed reading file bytes: {probe}") from exc


class VisualToleranceThresholds(BaseModel):
    """Per-tier PSNR, 8x8 block SSIM, dHash, and 4x4 tile MAE tolerances."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exact_min_psnr_db: float = 48.0
    exact_min_block_ssim: float = 0.995
    exact_max_dhash_hamming: int = 1
    exact_max_tile_mae: float = 1.5

    drift_min_psnr_db: float = 36.0
    drift_min_block_ssim: float = 0.975
    drift_max_dhash_hamming: int = 4
    drift_max_tile_mae: float = 4.5


class FrameComparisonMetrics(BaseModel):
    """Per-checkpoint-frame visual regression metrics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_index: int = Field(ge=0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    psnr_db: float
    block_ssim: float = Field(ge=-1.0, le=1.0)
    dhash_hamming: int = Field(ge=0, le=64)
    max_tile_mae: float = Field(ge=0.0, le=255.0)
    classification: VisualRegressionClass
    failure_reasons: tuple[str, ...] = ()


class VisualSequenceRegressionReport(BaseModel):
    """Aggregate visual regression verdict across all checkpoint frames."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_count: int = Field(ge=1)
    min_psnr_db: float
    min_block_ssim: float
    max_dhash_hamming: int
    worst_tile_mae: float
    overall_classification: VisualRegressionClass
    gate_action: GateAction
    frames: tuple[FrameComparisonMetrics, ...]


def _load_validated_pil_image(source: Image.Image | Path | bytes) -> Image.Image:
    if isinstance(source, Image.Image):
        w, h = source.size
        if w <= 0 or h <= 0 or (w * h) > MAX_GOLDEN_FRAME_PIXELS:
            raise GoldenRegressionValidationError(
                f"Frame dimensions {w}x{h} exceed pixel limit {MAX_GOLDEN_FRAME_PIXELS}."
            )
        return source.convert("RGB")

    raw_bytes = _read_safe_file_bytes(source) if isinstance(source, Path) else bytes(source)
    old_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_GOLDEN_FRAME_PIXELS
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            w, h = opened.size
            if w <= 0 or h <= 0 or (w * h) > MAX_GOLDEN_FRAME_PIXELS:
                raise GoldenRegressionValidationError(
                    f"Frame dimensions {w}x{h} exceed pixel limit {MAX_GOLDEN_FRAME_PIXELS}."
                )
            return opened.convert("RGB")
    except GoldenRegressionValidationError:
        raise
    except Exception as exc:
        raise GoldenRegressionValidationError("Invalid or decompression-bomb image frame.") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_max


def _compute_dhash_64(gray_img: Image.Image) -> int:
    resized = gray_img.resize((9, 8), resample=Image.Resampling.BILINEAR)
    raw = resized.tobytes()
    bits = 0
    for row in range(8):
        row_offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if raw[row_offset + col] > raw[row_offset + col + 1] else 0)
    return bits


def _compute_8x8_block_ssim(luma_a: bytes, luma_b: bytes, width: int, height: int) -> float:
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    ssim_sum = 0.0
    block_count = 0

    for y0 in range(0, height, 8):
        y1 = min(height, y0 + 8)
        for x0 in range(0, width, 8):
            x1 = min(width, x0 + 8)
            n = (y1 - y0) * (x1 - x0)
            if n <= 0:
                continue

            sum_x = 0.0
            sum_y = 0.0
            for y in range(y0, y1):
                row_off = y * width
                for x in range(x0, x1):
                    sum_x += luma_a[row_off + x]
                    sum_y += luma_b[row_off + x]
            mu_x = sum_x / n
            mu_y = sum_y / n

            var_x = 0.0
            var_y = 0.0
            cov_xy = 0.0
            for y in range(y0, y1):
                row_off = y * width
                for x in range(x0, x1):
                    dx = luma_a[row_off + x] - mu_x
                    dy = luma_b[row_off + x] - mu_y
                    var_x += dx * dx
                    var_y += dy * dy
                    cov_xy += dx * dy

            var_x /= n
            var_y /= n
            cov_xy /= n

            numerator = (2.0 * mu_x * mu_y + c1) * (2.0 * cov_xy + c2)
            denominator = (mu_x * mu_x + mu_y * mu_y + c1) * (var_x + var_y + c2)
            block_ssim = numerator / denominator if denominator > 0.0 else 1.0
            ssim_sum += max(-1.0, min(1.0, block_ssim))
            block_count += 1

    return round(ssim_sum / max(1, block_count), 6)


def _compute_psnr_and_4x4_tile_mae(
    rgb_a: bytes,
    rgb_b: bytes,
    width: int,
    height: int,
) -> tuple[float, float]:
    total_channels = width * height * 3
    sq_err_sum = 0

    # 4x4 spatial tile accumulators: [tile_idx] -> (abs_err_sum, channel_count)
    tile_abs_err = [0] * 16
    tile_counts = [0] * 16

    for y in range(height):
        ty = min(3, (y * 4) // height)
        row_byte_off = y * width * 3
        for x in range(width):
            tx = min(3, (x * 4) // width)
            t_idx = ty * 4 + tx
            px_off = row_byte_off + (x * 3)

            dr = rgb_a[px_off] - rgb_b[px_off]
            dg = rgb_a[px_off + 1] - rgb_b[px_off + 1]
            db = rgb_a[px_off + 2] - rgb_b[px_off + 2]

            sq_err_sum += dr * dr + dg * dg + db * db
            tile_abs_err[t_idx] += abs(dr) + abs(dg) + abs(db)
            tile_counts[t_idx] += 3

    if sq_err_sum == 0:
        psnr_db = FINITE_IDENTICAL_PSNR_DB
    else:
        mse = sq_err_sum / float(total_channels)
        psnr_db = min(FINITE_IDENTICAL_PSNR_DB, 10.0 * math.log10((255.0 * 255.0) / mse))

    max_tile_mae = max((tile_abs_err[i] / float(tile_counts[i])) if tile_counts[i] > 0 else 0.0 for i in range(16))
    return round(psnr_db, 4), round(max_tile_mae, 4)


def compare_golden_frame_sequence(
    golden_frames: list[Image.Image | Path | bytes] | tuple[Image.Image | Path | bytes, ...],
    candidate_frames: list[Image.Image | Path | bytes] | tuple[Image.Image | Path | bytes, ...],
    *,
    thresholds: VisualToleranceThresholds | None = None,
) -> VisualSequenceRegressionReport:
    """Compare golden vs candidate checkpoint frames using PSNR, 8x8 SSIM, dHash, and 4x4 tile MAE."""
    if not golden_frames or len(golden_frames) != len(candidate_frames):
        raise GoldenRegressionValidationError(
            "golden_frames and candidate_frames must be non-empty sequences of equal length."
        )

    cfg = thresholds or VisualToleranceThresholds()
    per_frame: list[FrameComparisonMetrics] = []

    for idx, (g_src, c_src) in enumerate(zip(golden_frames, candidate_frames, strict=True)):
        g_rgb = _load_validated_pil_image(g_src)
        c_rgb = _load_validated_pil_image(c_src)

        if g_rgb.size != c_rgb.size:
            per_frame.append(
                FrameComparisonMetrics(
                    frame_index=idx,
                    width=c_rgb.size[0],
                    height=c_rgb.size[1],
                    psnr_db=0.0,
                    block_ssim=0.0,
                    dhash_hamming=64,
                    max_tile_mae=255.0,
                    classification="VISUAL_REGRESSION_DETECTED",
                    failure_reasons=("frame_dimension_mismatch",),
                )
            )
            continue

        width, height = g_rgb.size
        psnr_db, max_tile_mae = _compute_psnr_and_4x4_tile_mae(
            g_rgb.tobytes(),
            c_rgb.tobytes(),
            width,
            height,
        )
        g_gray = g_rgb.convert("L")
        c_gray = c_rgb.convert("L")
        block_ssim = _compute_8x8_block_ssim(g_gray.tobytes(), c_gray.tobytes(), width, height)
        hamming = (_compute_dhash_64(g_gray) ^ _compute_dhash_64(c_gray)).bit_count()

        if (
            psnr_db >= cfg.exact_min_psnr_db
            and block_ssim >= cfg.exact_min_block_ssim
            and hamming <= cfg.exact_max_dhash_hamming
            and max_tile_mae <= cfg.exact_max_tile_mae
        ):
            cls_verdict: VisualRegressionClass = "EXACT_OR_SUBPIXEL_EQUIVALENT"
            reasons: tuple[str, ...] = ()
        elif (
            psnr_db >= cfg.drift_min_psnr_db
            and block_ssim >= cfg.drift_min_block_ssim
            and hamming <= cfg.drift_max_dhash_hamming
            and max_tile_mae <= cfg.drift_max_tile_mae
        ):
            cls_verdict = "TOLERATED_CODEC_DRIFT"
            reasons = ()
        else:
            cls_verdict = "VISUAL_REGRESSION_DETECTED"
            fail_list: list[str] = []
            if psnr_db < cfg.drift_min_psnr_db:
                fail_list.append("psnr_below_threshold")
            if block_ssim < cfg.drift_min_block_ssim:
                fail_list.append("block_ssim_below_threshold")
            if hamming > cfg.drift_max_dhash_hamming:
                fail_list.append("dhash_hamming_exceeded")
            if max_tile_mae > cfg.drift_max_tile_mae:
                fail_list.append("localized_tile_mae_exceeded")
            reasons = tuple(fail_list)

        per_frame.append(
            FrameComparisonMetrics(
                frame_index=idx,
                width=width,
                height=height,
                psnr_db=psnr_db,
                block_ssim=block_ssim,
                dhash_hamming=hamming,
                max_tile_mae=max_tile_mae,
                classification=cls_verdict,
                failure_reasons=reasons,
            )
        )

    if any(f.classification == "VISUAL_REGRESSION_DETECTED" for f in per_frame):
        overall: VisualRegressionClass = "VISUAL_REGRESSION_DETECTED"
        gate: GateAction = "BLOCK"
    elif any(f.classification == "TOLERATED_CODEC_DRIFT" for f in per_frame):
        overall = "TOLERATED_CODEC_DRIFT"
        gate = "ALLOW"
    else:
        overall = "EXACT_OR_SUBPIXEL_EQUIVALENT"
        gate = "ALLOW"

    return VisualSequenceRegressionReport(
        frame_count=len(per_frame),
        min_psnr_db=min(f.psnr_db for f in per_frame),
        min_block_ssim=min(f.block_ssim for f in per_frame),
        max_dhash_hamming=max(f.dhash_hamming for f in per_frame),
        worst_tile_mae=max(f.max_tile_mae for f in per_frame),
        overall_classification=overall,
        gate_action=gate,
        frames=tuple(per_frame),
    )


class AudioEnvelopeRegressionReport(BaseModel):
    """16-bit PCM WAV golden audio comparison report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: AudioRegressionVerdict
    gate_action: GateAction
    sample_rate_hz: int
    channels: int
    duration_drift_ms: float
    envelope_correlation: float = Field(ge=-1.0, le=1.0)
    max_window_rms_delta_db: float = Field(ge=0.0)
    dropout_window_count: int = Field(ge=0)
    newly_clipped_samples: int = Field(ge=0)
    failure_reasons: tuple[str, ...] = ()


def _decode_pcm16_wav(source: Path | bytes) -> tuple[int, int, array.array[int]]:
    raw_bytes = _read_safe_file_bytes(source) if isinstance(source, Path) else bytes(source)
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            pcm_bytes = wf.readframes(nframes)
    except Exception as exc:
        raise GoldenRegressionValidationError("Invalid WAV container stream.") from exc

    if sampwidth != 2 or channels < 1 or sr <= 0:
        raise GoldenRegressionValidationError(
            f"Expected 16-bit PCM WAV (sampwidth=2), got sampwidth={sampwidth}, channels={channels}, sr={sr}."
        )
    samples = array.array("h")
    samples.frombytes(pcm_bytes)
    if sys.byteorder != "little":
        samples.byteswap()
    return sr, channels, samples


def _window_rms_dbfs(samples: array.array[int], window_samples: int) -> list[float]:
    envelopes: list[float] = []
    total = len(samples)
    for start in range(0, total, window_samples):
        end = min(total, start + window_samples)
        count = end - start
        if count <= 0:
            continue
        sq_sum = 0.0
        for idx in range(start, end):
            val = float(samples[idx])
            sq_sum += val * val
        rms = math.sqrt(sq_sum / count) / PCM16_FULL_SCALE
        dbfs = max(SILENCE_FLOOR_DBFS, 20.0 * math.log10(max(rms, 1e-5)))
        envelopes.append(dbfs)
    return envelopes


def _pearson_correlation(xs: list[float], ys: list[float]) -> float:
    n = min(len(xs), len(ys))
    if n <= 1:
        return 1.0
    mean_x = sum(xs[:n]) / n
    mean_y = sum(ys[:n]) / n
    var_x = sum((xs[i] - mean_x) ** 2 for i in range(n))
    var_y = sum((ys[i] - mean_y) ** 2 for i in range(n))
    if var_x < 1e-9 and var_y < 1e-9:
        return 1.0
    if var_x < 1e-9 or var_y < 1e-9:
        return 0.0
    cov = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    return max(-1.0, min(1.0, cov / math.sqrt(var_x * var_y)))


def compare_golden_pcm_audio(
    golden_wav: Path | bytes,
    candidate_wav: Path | bytes,
    *,
    max_duration_drift_ms: float = 20.0,
    max_window_rms_delta_db: float = 1.5,
    min_envelope_correlation: float = 0.92,
    window_ms: int = 50,
) -> AudioEnvelopeRegressionReport:
    """Audit 16-bit PCM WAV envelope delta, duration drift, silence dropouts, and `0 dBFS` clipping."""
    g_sr, g_ch, g_samples = _decode_pcm16_wav(golden_wav)
    c_sr, c_ch, c_samples = _decode_pcm16_wav(candidate_wav)

    reasons: list[str] = []
    if g_sr != c_sr:
        reasons.append("sample_rate_mismatch")
    if g_ch != c_ch:
        reasons.append("channel_count_mismatch")

    g_dur_ms = (len(g_samples) / float(g_ch * g_sr)) * 1000.0
    c_dur_ms = (len(c_samples) / float(c_ch * c_sr)) * 1000.0
    dur_drift_ms = abs(c_dur_ms - g_dur_ms)
    if dur_drift_ms > max_duration_drift_ms:
        reasons.append("duration_sync_drift_exceeded")

    win_len_g = max(1, int((g_sr * g_ch * window_ms) / 1000))
    win_len_c = max(1, int((c_sr * c_ch * window_ms) / 1000))
    env_g = _window_rms_dbfs(g_samples, win_len_g)
    env_c = _window_rms_dbfs(c_samples, win_len_c)

    aligned_n = min(len(env_g), len(env_c))
    max_delta_db = 0.0
    dropouts = 0
    for idx in range(aligned_n):
        delta = abs(env_g[idx] - env_c[idx])
        if delta > max_delta_db:
            max_delta_db = delta
        if env_g[idx] > -45.0 and env_c[idx] <= -65.0:
            dropouts += 1

    corr = _pearson_correlation(env_g[:aligned_n], env_c[:aligned_n]) if aligned_n > 0 else 1.0
    # If both envelopes are steady tone (near-zero variance), correlation is 1.0 when max_delta_db is clean
    if aligned_n > 0 and max_delta_db <= max_window_rms_delta_db and corr == 0.0:
        corr = 1.0

    ref_clipped = sum(1 for s in g_samples if abs(s) >= PCM16_CLIP_THRESHOLD)
    cand_clipped = sum(1 for s in c_samples if abs(s) >= PCM16_CLIP_THRESHOLD)
    newly_clipped = max(0, cand_clipped - ref_clipped)

    if dropouts > 0:
        reasons.append("silence_dropout_detected")
    if newly_clipped > 0:
        reasons.append("digital_0dbfs_clipping_detected")
    if max_delta_db > max_window_rms_delta_db:
        reasons.append("window_rms_delta_exceeded")
    if corr < min_envelope_correlation:
        reasons.append("envelope_correlation_below_threshold")

    verdict: AudioRegressionVerdict = "AUDIO_EQUIVALENT" if not reasons else "AUDIO_REGRESSION_DETECTED"
    gate: GateAction = "ALLOW" if not reasons else "BLOCK"

    return AudioEnvelopeRegressionReport(
        verdict=verdict,
        gate_action=gate,
        sample_rate_hz=c_sr,
        channels=c_ch,
        duration_drift_ms=round(dur_drift_ms, 4),
        envelope_correlation=round(corr, 6),
        max_window_rms_delta_db=round(max_delta_db, 4),
        dropout_window_count=dropouts,
        newly_clipped_samples=newly_clipped,
        failure_reasons=tuple(reasons),
    )


class ContainerGoldenSpec(BaseModel):
    """Canonical output container contract for Shorts or Longform MP4 deliveries."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: str
    width: int
    height: int
    expected_sar: str = "1:1"
    expected_pix_fmt: str = "yuv420p"
    expected_color_space: str = "bt709"
    target_fps: float = 30.0
    max_vfr_fps_drift: float = 0.05
    target_video_bitrate_bps: int = 8_000_000
    bitrate_tolerance_ratio: float = 0.25
    max_keyframe_interval_s: float = 2.0
    expected_audio_codec: str = "aac"
    expected_audio_sample_rate_hz: int = 48_000
    require_faststart: bool = True


CANONICAL_CONTAINER_SPECS: dict[str, ContainerGoldenSpec] = {
    "youtube_shorts_1080x1920": ContainerGoldenSpec(
        profile_id="youtube_shorts_1080x1920",
        width=1080,
        height=1920,
        target_video_bitrate_bps=8_000_000,
    ),
    "youtube_longform_1920x1080": ContainerGoldenSpec(
        profile_id="youtube_longform_1920x1080",
        width=1920,
        height=1080,
        target_video_bitrate_bps=12_000_000,
    ),
}


class ContainerContractViolation(BaseModel):
    """Single container/stream contract violation discovered in probe metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    detail: str


class ContainerContractReport(BaseModel):
    """Container stream verification report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: str
    passed: bool
    gate_action: GateAction
    violations: tuple[ContainerContractViolation, ...] = ()


def _parse_ffprobe_rate(rate_str: str) -> float:
    clean = str(rate_str).strip()
    if "/" in clean:
        num_s, den_s = clean.split("/", 1)
        den = float(den_s)
        return (float(num_s) / den) if den != 0.0 else 0.0
    return float(clean) if clean else 0.0


def verify_container_stream_contract(
    probe_metadata: dict[str, Any],
    *,
    spec: ContainerGoldenSpec | str = "youtube_shorts_1080x1920",
) -> ContainerContractReport:
    """Validate `ffprobe`-style JSON stream metadata against Shorts or Longform golden contracts."""
    if isinstance(spec, str):
        if spec not in CANONICAL_CONTAINER_SPECS:
            raise GoldenRegressionValidationError(f"Unknown container spec profile '{spec}'.")
        cfg = CANONICAL_CONTAINER_SPECS[spec]
    else:
        cfg = spec

    violations: list[ContainerContractViolation] = []
    fmt = probe_metadata.get("format") or {}
    streams = probe_metadata.get("streams") or []

    if cfg.require_faststart and not bool(fmt.get("moov_at_front", False)):
        violations.append(
            ContainerContractViolation(
                code="faststart_moov_missing",
                detail="MP4 moov atom is not placed at front of file (+faststart required).",
            )
        )

    video_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]

    if not video_streams:
        violations.append(ContainerContractViolation(code="missing_video_stream", detail="No video stream found."))
    else:
        vs = video_streams[0]
        if int(vs.get("width", 0)) != cfg.width or int(vs.get("height", 0)) != cfg.height:
            violations.append(
                ContainerContractViolation(
                    code="resolution_mismatch",
                    detail=f"Expected {cfg.width}x{cfg.height}, got {vs.get('width')}x{vs.get('height')}.",
                )
            )
        sar = str(vs.get("sample_aspect_ratio", "1:1")).replace("/", ":")
        if sar != cfg.expected_sar:
            violations.append(
                ContainerContractViolation(
                    code="sar_mismatch",
                    detail=f"Expected SAR {cfg.expected_sar}, got {sar}.",
                )
            )
        if str(vs.get("pix_fmt", "")) != cfg.expected_pix_fmt:
            violations.append(
                ContainerContractViolation(
                    code="pixel_format_mismatch",
                    detail=f"Expected {cfg.expected_pix_fmt}, got {vs.get('pix_fmt')}.",
                )
            )
        if str(vs.get("color_space", "")) != cfg.expected_color_space:
            violations.append(
                ContainerContractViolation(
                    code="color_space_mismatch",
                    detail=f"Expected {cfg.expected_color_space}, got {vs.get('color_space')}.",
                )
            )

        r_fps = _parse_ffprobe_rate(str(vs.get("r_frame_rate", "0/1")))
        avg_fps = _parse_ffprobe_rate(str(vs.get("avg_frame_rate", "0/1")))
        if abs(r_fps - avg_fps) > cfg.max_vfr_fps_drift or abs(avg_fps - cfg.target_fps) > cfg.max_vfr_fps_drift:
            violations.append(
                ContainerContractViolation(
                    code="variable_frame_rate_drift",
                    detail=f"r_frame_rate={r_fps:.3f}, avg_frame_rate={avg_fps:.3f}, target={cfg.target_fps:.3f}.",
                )
            )

        bitrate = int(vs.get("bit_rate", 0))
        min_br = cfg.target_video_bitrate_bps * (1.0 - cfg.bitrate_tolerance_ratio)
        max_br = cfg.target_video_bitrate_bps * (1.0 + cfg.bitrate_tolerance_ratio)
        if bitrate < min_br or bitrate > max_br:
            violations.append(
                ContainerContractViolation(
                    code="video_bitrate_out_of_bounds",
                    detail=f"Video bit_rate {bitrate} outside [{int(min_br)}, {int(max_br)}].",
                )
            )

        kf_interval = float(vs.get("keyframe_interval_s", cfg.max_keyframe_interval_s))
        if kf_interval > cfg.max_keyframe_interval_s:
            violations.append(
                ContainerContractViolation(
                    code="keyframe_interval_exceeded",
                    detail=f"Keyframe interval {kf_interval}s exceeds {cfg.max_keyframe_interval_s}s.",
                )
            )

    if not audio_streams:
        violations.append(ContainerContractViolation(code="missing_audio_stream", detail="No audio stream found."))
    else:
        aus = audio_streams[0]
        if str(aus.get("codec_name", "")) != cfg.expected_audio_codec:
            violations.append(
                ContainerContractViolation(
                    code="audio_codec_mismatch",
                    detail=f"Expected {cfg.expected_audio_codec}, got {aus.get('codec_name')}.",
                )
            )
        if int(aus.get("sample_rate", 0)) != cfg.expected_audio_sample_rate_hz:
            violations.append(
                ContainerContractViolation(
                    code="audio_sample_rate_mismatch",
                    detail=(f"Expected {cfg.expected_audio_sample_rate_hz}Hz, got {aus.get('sample_rate')}Hz."),
                )
            )

    passed = len(violations) == 0
    return ContainerContractReport(
        profile_id=cfg.profile_id,
        passed=passed,
        gate_action="ALLOW" if passed else "BLOCK",
        violations=tuple(violations),
    )


class GoldenBaselineRecord(BaseModel):
    """Ratified golden baseline snapshot tracked in `GoldenBaselineStore`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    suite_id: str
    case_id: str
    version: int = Field(ge=1)
    baseline_sha256: str = Field(min_length=64, max_length=64)
    previous_baseline_sha256: str | None = None
    operator_id: str
    pr_or_ticket_ref: str
    reason: str
    ratified_at_epoch_s: int = Field(ge=0)

    @field_validator("baseline_sha256")
    @classmethod
    def _check_hex(cls, v: str) -> str:
        low = v.strip().lower()
        if not _HEX_SHA256_RE.match(low):
            raise GoldenRegressionValidationError("baseline_sha256 must be a 64-char lowercase hex SHA-256.")
        return low

    @model_validator(mode="after")
    def _check_audit_fields(self) -> GoldenBaselineRecord:
        if not self.operator_id.strip() or not self.pr_or_ticket_ref.strip():
            raise GoldenRegressionValidationError("operator_id and pr_or_ticket_ref are mandatory.")
        if len(self.reason.strip()) < 8:
            raise GoldenRegressionValidationError("Ratification reason must be at least 8 characters.")
        return self


class GoldenRegressionReceipt(BaseModel):
    """HMAC-SHA256 signed receipt binding visual, audio, and container regression checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    suite_id: str
    case_id: str
    baseline_sha256: str = Field(min_length=64, max_length=64)
    gate_action: GateAction
    report_bundle_sha256: str = Field(min_length=64, max_length=64)
    issued_at_epoch_s: int = Field(ge=0)
    key_id: str
    signature_hex: str = Field(min_length=64, max_length=64)


def _receipt_signing_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    suite_id: str,
    case_id: str,
    baseline_sha256: str,
    gate_action: str,
    report_bundle_sha256: str,
    issued_at_epoch_s: int,
    key_id: str,
) -> bytes:
    envelope = {
        "baseline_sha256": baseline_sha256,
        "case_id": case_id,
        "gate_action": gate_action,
        "issued_at_epoch_s": issued_at_epoch_s,
        "key_id": key_id,
        "receipt_id": receipt_id,
        "report_bundle_sha256": report_bundle_sha256,
        "suite_id": suite_id,
        "tenant_id": tenant_id,
    }
    return json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_golden_regression_receipt(
    *,
    tenant_id: str,
    suite_id: str,
    case_id: str,
    baseline_sha256: str,
    visual_report: VisualSequenceRegressionReport | None,
    audio_report: AudioEnvelopeRegressionReport | None,
    container_report: ContainerContractReport | None,
    issued_at_epoch_s: int,
    signing_key: GoldenSigningKey,
    receipt_id: str | None = None,
) -> GoldenRegressionReceipt:
    """Sign an HMAC-SHA256 `GoldenRegressionReceipt` over regression suite outcomes."""
    clean_base = baseline_sha256.strip().lower()
    if not _HEX_SHA256_RE.match(clean_base):
        raise GoldenRegressionValidationError("Invalid baseline_sha256.")
    if visual_report is None and audio_report is None and container_report is None:
        raise GoldenRegressionValidationError("At least one regression report must be supplied.")

    sub_gates: list[GateAction] = []
    if visual_report is not None:
        sub_gates.append(visual_report.gate_action)
    if audio_report is not None:
        sub_gates.append(audio_report.gate_action)
    if container_report is not None:
        sub_gates.append(container_report.gate_action)
    overall_gate: GateAction = "BLOCK" if "BLOCK" in sub_gates else "ALLOW"

    bundle = {
        "audio": audio_report.model_dump(mode="json") if audio_report is not None else None,
        "container": container_report.model_dump(mode="json") if container_report is not None else None,
        "visual": visual_report.model_dump(mode="json") if visual_report is not None else None,
    }
    bundle_digest = hashlib.sha256(
        json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    rid = receipt_id or f"grr_{uuid4().hex[:16]}"
    sig_hex = signing_key.sign_bytes(
        _receipt_signing_bytes(
            receipt_id=rid,
            tenant_id=tenant_id.strip(),
            suite_id=suite_id.strip(),
            case_id=case_id.strip(),
            baseline_sha256=clean_base,
            gate_action=overall_gate,
            report_bundle_sha256=bundle_digest,
            issued_at_epoch_s=issued_at_epoch_s,
            key_id=signing_key.key_id,
        )
    )
    return GoldenRegressionReceipt(
        receipt_id=rid,
        tenant_id=tenant_id.strip(),
        suite_id=suite_id.strip(),
        case_id=case_id.strip(),
        baseline_sha256=clean_base,
        gate_action=overall_gate,
        report_bundle_sha256=bundle_digest,
        issued_at_epoch_s=issued_at_epoch_s,
        key_id=signing_key.key_id,
        signature_hex=sig_hex,
    )


def verify_golden_regression_receipt(
    receipt: GoldenRegressionReceipt,
    *,
    signing_key: GoldenSigningKey,
) -> bool:
    """Verify HMAC-SHA256 signature on a `GoldenRegressionReceipt` or raise `422`."""
    if receipt.key_id != signing_key.key_id:
        raise GoldenRegressionValidationError("GoldenRegressionReceipt key_id mismatch.")
    expected = signing_key.sign_bytes(
        _receipt_signing_bytes(
            receipt_id=receipt.receipt_id,
            tenant_id=receipt.tenant_id,
            suite_id=receipt.suite_id,
            case_id=receipt.case_id,
            baseline_sha256=receipt.baseline_sha256,
            gate_action=receipt.gate_action,
            report_bundle_sha256=receipt.report_bundle_sha256,
            issued_at_epoch_s=receipt.issued_at_epoch_s,
            key_id=receipt.key_id,
        )
    )
    if not hmac.compare_digest(receipt.signature_hex, expected):
        raise GoldenRegressionValidationError("GoldenRegressionReceipt HMAC verification failed.")
    return True


def _validate_safe_sqlite_path(db_path: Path) -> Path:
    raw = Path(db_path)
    if raw.is_symlink():
        raise GoldenRegressionValidationError(f"Symlink SQLite database path is forbidden: {raw}")

    probe = raw if raw.is_absolute() else (Path.cwd() / raw)
    for candidate in (probe, *probe.parents):
        if candidate.exists() or candidate.is_symlink():
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode):
                raise GoldenRegressionValidationError(
                    f"Symlink directory component in SQLite path is forbidden: {candidate}"
                )

    probe.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(probe), flags, 0o600)
    except OSError as exc:
        raise GoldenRegressionValidationError(f"Unsafe or inaccessible SQLite path: {probe}") from exc
    os.close(fd)
    return probe


class GoldenBaselineStore:
    """SQLite WAL store enforcing audited CAS golden baseline ratchets and tenant isolation."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = _validate_safe_sqlite_path(Path(db_path))
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        _validate_safe_sqlite_path(self._db_path)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS golden_baselines (
                        tenant_id TEXT NOT NULL,
                        suite_id TEXT NOT NULL,
                        case_id TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        baseline_sha256 TEXT NOT NULL,
                        previous_baseline_sha256 TEXT,
                        operator_id TEXT NOT NULL,
                        pr_or_ticket_ref TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        ratified_at_epoch_s INTEGER NOT NULL,
                        PRIMARY KEY (tenant_id, suite_id, case_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS golden_baseline_audit_log (
                        audit_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        suite_id TEXT NOT NULL,
                        case_id TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        baseline_sha256 TEXT NOT NULL,
                        previous_baseline_sha256 TEXT,
                        operator_id TEXT NOT NULL,
                        pr_or_ticket_ref TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        ratified_at_epoch_s INTEGER NOT NULL,
                        FOREIGN KEY (tenant_id, suite_id, case_id)
                            REFERENCES golden_baselines(tenant_id, suite_id, case_id)
                            ON DELETE CASCADE
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, str | int]:
        """Inspect active SQLite connection pragmas (`WAL`, `busy_timeout=5000`, `foreign_keys=1`)."""
        with closing(self._connect()) as conn:
            j_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            b_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            f_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        return {
            "journal_mode": j_mode,
            "busy_timeout": b_timeout,
            "foreign_keys": f_keys,
        }

    def ratify_golden_baseline(
        self,
        *,
        tenant_id: str,
        suite_id: str,
        case_id: str,
        new_baseline_sha256: str,
        previous_baseline_sha256: str | None,
        operator_id: str,
        pr_or_ticket_ref: str,
        reason: str,
        ratified_at_epoch_s: int,
    ) -> GoldenBaselineRecord:
        """Atomically ratify a new golden baseline using CAS on `previous_baseline_sha256`."""
        clean_tenant = tenant_id.strip()
        clean_suite = suite_id.strip()
        clean_case = case_id.strip()
        clean_new = new_baseline_sha256.strip().lower()
        clean_prev = previous_baseline_sha256.strip().lower() if previous_baseline_sha256 else None

        if not clean_tenant or not clean_suite or not clean_case:
            raise GoldenRegressionValidationError("tenant_id, suite_id, and case_id must be non-empty.")
        if clean_prev is not None and not _HEX_SHA256_RE.match(clean_prev):
            raise GoldenRegressionValidationError("previous_baseline_sha256 must be a valid 64-char hex digest.")

        # Validate candidate record fields up front
        provisional = GoldenBaselineRecord(
            tenant_id=clean_tenant,
            suite_id=clean_suite,
            case_id=clean_case,
            version=1,
            baseline_sha256=clean_new,
            previous_baseline_sha256=clean_prev,
            operator_id=operator_id.strip(),
            pr_or_ticket_ref=pr_or_ticket_ref.strip(),
            reason=reason.strip(),
            ratified_at_epoch_s=ratified_at_epoch_s,
        )

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT version, baseline_sha256
                    FROM golden_baselines
                    WHERE tenant_id = ? AND suite_id = ? AND case_id = ?
                    """,
                    (clean_tenant, clean_suite, clean_case),
                ).fetchone()

                if existing is None:
                    if clean_prev is not None:
                        conn.execute("ROLLBACK")
                        raise BaselineStalePreconditionError(
                            "Initial baseline ratification requires previous_baseline_sha256=None."
                        )
                    next_version = 1
                    conn.execute(
                        """
                        INSERT INTO golden_baselines (
                            tenant_id, suite_id, case_id, version, baseline_sha256,
                            previous_baseline_sha256, operator_id, pr_or_ticket_ref,
                            reason, ratified_at_epoch_s
                        ) VALUES (?, ?, ?, 1, ?, NULL, ?, ?, ?, ?)
                        """,
                        (
                            clean_tenant,
                            clean_suite,
                            clean_case,
                            provisional.baseline_sha256,
                            provisional.operator_id,
                            provisional.pr_or_ticket_ref,
                            provisional.reason,
                            provisional.ratified_at_epoch_s,
                        ),
                    )
                else:
                    current_sha = str(existing["baseline_sha256"])
                    if clean_prev is None or not hmac.compare_digest(current_sha, clean_prev):
                        conn.execute("ROLLBACK")
                        raise BaselineStalePreconditionError(
                            f"CAS precondition failed for '{clean_case}': "
                            f"expected previous_baseline_sha256={current_sha}, got {clean_prev}."
                        )
                    next_version = int(existing["version"]) + 1
                    conn.execute(
                        """
                        UPDATE golden_baselines
                        SET version = ?,
                            baseline_sha256 = ?,
                            previous_baseline_sha256 = ?,
                            operator_id = ?,
                            pr_or_ticket_ref = ?,
                            reason = ?,
                            ratified_at_epoch_s = ?
                        WHERE tenant_id = ? AND suite_id = ? AND case_id = ?
                        """,
                        (
                            next_version,
                            provisional.baseline_sha256,
                            clean_prev,
                            provisional.operator_id,
                            provisional.pr_or_ticket_ref,
                            provisional.reason,
                            provisional.ratified_at_epoch_s,
                            clean_tenant,
                            clean_suite,
                            clean_case,
                        ),
                    )

                conn.execute(
                    """
                    INSERT INTO golden_baseline_audit_log (
                        audit_id, tenant_id, suite_id, case_id, version,
                        baseline_sha256, previous_baseline_sha256, operator_id,
                        pr_or_ticket_ref, reason, ratified_at_epoch_s
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"gbaudit_{uuid4().hex[:16]}",
                        clean_tenant,
                        clean_suite,
                        clean_case,
                        next_version,
                        provisional.baseline_sha256,
                        clean_prev,
                        provisional.operator_id,
                        provisional.pr_or_ticket_ref,
                        provisional.reason,
                        provisional.ratified_at_epoch_s,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return provisional.model_copy(update={"version": next_version})

    def get_golden_baseline(
        self,
        *,
        tenant_id: str,
        suite_id: str,
        case_id: str,
    ) -> GoldenBaselineRecord:
        """Fetch active ratified golden baseline enforcing strict `404` tenant/suite isolation."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT tenant_id, suite_id, case_id, version, baseline_sha256,
                       previous_baseline_sha256, operator_id, pr_or_ticket_ref,
                       reason, ratified_at_epoch_s
                FROM golden_baselines
                WHERE tenant_id = ? AND suite_id = ? AND case_id = ?
                """,
                (tenant_id.strip(), suite_id.strip(), case_id.strip()),
            ).fetchone()
        if row is None:
            raise GoldenBaselineNotFoundError(
                f"Golden baseline '{case_id}' not found in suite '{suite_id}' for tenant '{tenant_id}'."
            )
        return self._row_to_record(row)

    def list_ratification_audit_log(
        self,
        tenant_id: str,
        suite_id: str,
    ) -> list[GoldenBaselineRecord]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT tenant_id, suite_id, case_id, version, baseline_sha256,
                       previous_baseline_sha256, operator_id, pr_or_ticket_ref,
                       reason, ratified_at_epoch_s
                FROM golden_baseline_audit_log
                WHERE tenant_id = ? AND suite_id = ?
                ORDER BY version ASC
                """,
                (tenant_id.strip(), suite_id.strip()),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> GoldenBaselineRecord:
        return GoldenBaselineRecord(
            tenant_id=str(row["tenant_id"]),
            suite_id=str(row["suite_id"]),
            case_id=str(row["case_id"]),
            version=int(row["version"]),
            baseline_sha256=str(row["baseline_sha256"]),
            previous_baseline_sha256=(
                str(row["previous_baseline_sha256"]) if row["previous_baseline_sha256"] is not None else None
            ),
            operator_id=str(row["operator_id"]),
            pr_or_ticket_ref=str(row["pr_or_ticket_ref"]),
            reason=str(row["reason"]),
            ratified_at_epoch_s=int(row["ratified_at_epoch_s"]),
        )
