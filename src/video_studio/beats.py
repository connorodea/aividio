"""Beat detection for beat-synced cuts (UPS-680).

Only numpy and the ffmpeg binary are used, so there is no new dependency. `beat_times` decodes audio to mono
22.05 kHz float32 through an ffmpeg pipe, builds a spectral-flux onset envelope with a numpy STFT, finds the tempo
(60-200 BPM) from the envelope's autocorrelation, then places a beat grid and snaps it to the envelope peaks.
`snap_cuts` moves scene cuts onto nearby beats without reordering them.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import numpy as np

SAMPLE_RATE = 22050
N_FFT = 2048
HOP = 512
MIN_BPM = 60.0
MAX_BPM = 200.0
FFMPEG_TIMEOUT_S = 120
LOG_GAIN = 100.0  # log compression of magnitudes before the flux
PEAK_SEARCH = 0.2  # grid picks look within this fraction of a beat period either side
STRONG_BEAT = 0.1  # a grid point counts as a beat when its envelope peak is at least this share of the maximum
CHUNK_FRAMES = 512
# A spectral-flux peak lands about this long before a percussive onset (measured on click tracks at 90-140 BPM).
ONSET_LAG_S = 0.019


class BeatError(RuntimeError):
    """The audio could not be read or analysed."""


def load_mono(path: Path) -> np.ndarray:
    """Decode `path` to mono float64 samples at SAMPLE_RATE, via an ffmpeg pipe."""
    if not path.is_file():
        raise BeatError(f"audio file not found: {path}")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise BeatError("ffmpeg is not installed")
    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "f32le",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BeatError(f"ffmpeg could not read the audio: {exc}") from exc
    if proc.returncode != 0:
        raise BeatError("ffmpeg could not read the audio: " + proc.stderr.decode(errors="replace")[-300:])
    return np.frombuffer(proc.stdout, dtype="<f4").astype(np.float64)


def onset_envelope(y: np.ndarray) -> np.ndarray:
    """Half-wave rectified spectral flux per STFT frame, scaled so the largest value is 1 (all zeros for silence)."""
    if y.size < N_FFT:
        return np.zeros(0)
    n_frames = 1 + (y.size - N_FFT) // HOP
    window = np.hanning(N_FFT)
    env = np.zeros(n_frames)
    last: np.ndarray | None = None
    for start in range(0, n_frames, CHUNK_FRAMES):
        stop = min(start + CHUNK_FRAMES, n_frames)
        idx = np.arange(start, stop)[:, None] * HOP + np.arange(N_FFT)[None, :]
        logmag = np.log1p(np.abs(np.fft.rfft(y[idx] * window, axis=1)) * LOG_GAIN)
        head = logmag[:1] if last is None else last
        before = np.vstack([head, logmag[:-1]])
        env[start:stop] = np.maximum(logmag - before, 0.0).sum(axis=1)
        last = logmag[-1:]
    peak = env.max()
    return env / peak if peak > 0 else np.zeros(0)


def tempo_period(env: np.ndarray, frames_per_s: float) -> float | None:
    """Beat period in envelope frames, from the autocorrelation peak in the 60-200 BPM range."""
    n = env.size
    x = env - env.mean()
    size = 1 << (2 * n - 1).bit_length()
    spectrum = np.fft.rfft(x, size)
    ac = np.fft.irfft(spectrum * np.conj(spectrum), size)[:n]
    ac = ac / np.maximum(n - np.arange(n), 1)  # unbiased for the overlap at each lag
    lo = max(int(math.floor(60.0 * frames_per_s / MAX_BPM)), 1)
    hi = min(int(math.ceil(60.0 * frames_per_s / MIN_BPM)), n - 2)
    if hi <= lo:
        return None
    # A beat period that is not a whole number of frames splits its peak between two lags, so each lag is scored
    # by its 3-lag window. The window's centroid then gives the fractional period.
    window = ac[lo - 1 : hi + 2]
    score = window[:-2] + window[1:-1] + window[2:]
    top = score.max()
    if top <= 0:
        return None
    left = np.concatenate(([-np.inf], score[:-1]))
    right = np.concatenate((score[1:], [-np.inf]))
    # The shortest lag close to the top score is the beat, not a multiple of it.
    peaks = np.flatnonzero((score >= 0.9 * top) & (score >= left) & (score >= right))
    k = lo + int(peaks[0])
    lags = np.arange(k - 1, k + 2)
    weights = ac[k - 1 : k + 2]
    if weights.sum() <= 0:
        return float(k)
    return float((lags * weights).sum() / weights.sum())


def _peak_near(env: np.ndarray, centre: float, radius: int) -> tuple[float, float]:
    """The envelope maximum within `radius` frames of `centre`: (sub-frame position, strength)."""
    c = int(round(centre))
    lo = max(c - radius, 0)
    hi = min(c + radius + 1, env.size)
    j = lo + int(np.argmax(env[lo:hi]))
    strength = float(env[j])
    if 0 < j < env.size - 1:
        y0, y1, y2 = env[j - 1], env[j], env[j + 1]
        denom = y0 - 2 * y1 + y2
        if denom < 0:
            return j + float(np.clip(0.5 * (y0 - y2) / denom, -0.5, 0.5)), strength
    return float(j), strength


def beat_frames(env: np.ndarray, period: float) -> list[float]:
    """Beat positions in envelope frames: a phase search on the tempo grid, then a fitted period for the drift."""
    n = env.size
    radius = max(1, int(round(PEAK_SEARCH * period)))
    ks = np.arange(0, int((n - 1) / period) + 2)
    phases = np.arange(0.0, period, 0.25)
    grid = phases[:, None] + ks[None, :] * period
    sampled = env[np.clip(np.rint(grid).astype(int), 0, n - 1)] * (grid <= n - 1)
    phase = float(phases[int(np.argmax(sampled.sum(axis=1)))])

    picks_k: list[int] = []
    picks_f: list[float] = []
    for k in ks:
        g = phase + k * period
        if g > n - 1:
            break
        pos, strength = _peak_near(env, g, radius)
        if strength >= STRONG_BEAT:
            picks_k.append(int(k))
            picks_f.append(pos)
    if len(picks_k) < 2:
        return []
    slope, offset = np.polyfit(picks_k, picks_f, 1)  # refine the period so the grid does not drift

    out: list[float] = []
    for k in range(0, int((n - 1 - offset) / slope) + 2):
        g = offset + k * slope
        if g < 0 or g > n - 1:
            continue
        pos, strength = _peak_near(env, g, radius)
        if strength >= STRONG_BEAT and (not out or pos > out[-1]):
            out.append(pos)
    return out


def beat_times(audio_path: Path | str) -> list[float]:
    """Beat times in seconds from the start of the audio file. An empty list when there are no beats (silence)."""
    path = Path(audio_path)
    y = load_mono(path)
    env = onset_envelope(y)
    if env.size == 0:
        return []
    period = tempo_period(env, SAMPLE_RATE / HOP)
    if period is None:
        return []
    duration = y.size / SAMPLE_RATE
    times = [(f * HOP + N_FFT / 2) / SAMPLE_RATE + ONSET_LAG_S for f in beat_frames(env, period)]
    return [round(t, 4) for t in times if 0.0 <= t <= duration]


def snap_cuts(cut_times, beats, max_shift: float = 0.25) -> list[float]:
    """Move each cut to the nearest beat within `max_shift` seconds, keeping the cuts in order.

    A cut only moves within the halfway points to its neighbours, so it never passes a neighbour. Cuts with no
    beat in reach stay where they are. Cut times must be strictly increasing."""
    cuts = [float(c) for c in cut_times]
    if any(b <= a for a, b in zip(cuts, cuts[1:], strict=False)):
        raise ValueError("cut times must be strictly increasing")
    if max_shift < 0:
        raise ValueError("max_shift must not be negative")
    grid = np.sort(np.asarray(beats, dtype=float))
    out: list[float] = []
    for i, c in enumerate(cuts):
        lo = (cuts[i - 1] + c) / 2 if i > 0 else -math.inf
        hi = (c + cuts[i + 1]) / 2 if i + 1 < len(cuts) else math.inf
        a = np.searchsorted(grid, max(lo, c - max_shift), side="left")
        z = np.searchsorted(grid, min(hi, c + max_shift), side="right")
        candidates = grid[a:z]
        if candidates.size == 0:
            out.append(c)
        else:
            out.append(float(candidates[int(np.argmin(np.abs(candidates - c)))]))
    for i in range(1, len(out)):
        if out[i] <= out[i - 1]:  # two cuts claimed the same beat: the later one keeps its place
            out[i] = cuts[i]
    return out
