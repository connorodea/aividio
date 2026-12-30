"""Offline, deterministic procedural SFX synthesizer for YouTube-safe animated films.

Synthesizes six core sound effects directly in NumPy (zero external audio files, zero third-party licenses):
  - whoosh      swept band-filtered air rush for cuts and motion
  - pop         quick upward pitch chirp for stat pops and UI reveals
  - hit         punchy sub-bass impact + crisp transient snap
  - typewriter  mechanical keystroke transient for title-card reveals
  - ui_click    clean crisp dual-tone HUD tick
  - riser       ascending harmonic tension swell leading into reveals

Every synthesis routine uses a fixed deterministic seed so identical inputs produce bit-identical WAV output.
"""

from __future__ import annotations

import hashlib
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

SAMPLE_RATE = 44100
SFX_NAMES: tuple[str, ...] = (
    "whoosh",
    "pop",
    "hit",
    "typewriter",
    "ui_click",
    "riser",
    "ding",
    "success",
    "fail",
    "cash",
)
SFX_ALIASES: dict[str, str] = {
    "ui-click": "ui_click",
    "ui click": "ui_click",
    "click": "ui_click",
    "type": "typewriter",
    "typing": "typewriter",
    "key": "typewriter",
    "impact": "hit",
    "punch": "hit",
    "swoosh": "whoosh",
    "transition": "whoosh",
    "swell": "riser",
    "reveal": "riser",
    "emphasis": "ding",
    "chime": "ding",
    "cash_register": "cash",
    "register": "cash",
}

SFX_PRESETS: tuple[str, ...] = ("whoosh", "pop", "hit", "riser", "typewriter", "click", "impact", "swoosh")
SFX_DEFAULT_DURATION_S: dict[str, float] = {
    "whoosh": 0.75,
    "pop": 0.18,
    "hit": 0.35,
    "riser": 2.0,
    "typewriter": 1.2,
    "click": 0.08,
    "impact": 1.4,
    "swoosh": 0.45,
}
SFX_DEFAULT_PITCH_HZ: dict[str, float] = {
    "whoosh": 520.0,
    "pop": 420.0,
    "hit": 140.0,
    "riser": 220.0,
    "typewriter": 1850.0,
    "click": 2400.0,
    "impact": 95.0,
    "swoosh": 900.0,
}

PROVENANCE: dict[str, Any] = {
    "generator": "video_studio.film_sfx",
    "license": "procedural-original",
    "youtube_safe": True,
    "offline": True,
    "deterministic": True,
}


def normalize_sfx_name(name: str) -> str:
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    if key in SFX_NAMES:
        return key
    if key in SFX_ALIASES:
        return SFX_ALIASES[key]
    raise ValueError(f"unknown sfx {name!r}; choose one of {', '.join(SFX_NAMES)}")


def _seed_for(cue: str, variant: int = 0) -> int:
    digest = hashlib.sha256(f"vs-sfx:{cue}:{variant}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _one_pole_lowpass(x: np.ndarray, cutoff_hz: np.ndarray | float, sr: int) -> np.ndarray:
    """Simple deterministic vector-friendly lowpass filter (FFT band mask for static, leaky integrator for swept)."""
    if np.ndim(cutoff_hz) == 0:
        freqs = np.fft.rfftfreq(len(x), d=1.0 / sr)
        spec = np.fft.rfft(x)
        cutoff = float(cutoff_hz)
        gain = 1.0 / np.sqrt(1.0 + (freqs / max(cutoff, 20.0)) ** 4)
        return np.fft.irfft(spec * gain, n=len(x))
    # Swept cutoff: blockwise frequency shaping (fast and smooth).
    n = len(x)
    out = np.zeros(n, dtype=np.float64)
    block = 512
    hop = block // 2
    window = np.hanning(block)
    freqs = np.fft.rfftfreq(block, d=1.0 / sr)
    cutoffs = np.asarray(cutoff_hz, dtype=np.float64)
    for start in range(0, max(1, n - block + 1), hop):
        end = start + block
        seg = x[start:end]
        if len(seg) < block:
            seg = np.pad(seg, (0, block - len(seg)))
        center = float(cutoffs[min(start + hop, n - 1)])
        bw = max(center * 0.55, 120.0)
        band = np.exp(-0.5 * ((freqs - center) / bw) ** 2)
        shaped = np.fft.irfft(np.fft.rfft(seg * window) * band, n=block)
        take = min(block, n - start)
        out[start : start + take] += shaped[:take]
    return out


def synthesize_sfx(name: str, *, sample_rate: int = SAMPLE_RATE, variant: int = 0) -> np.ndarray:
    """Return a mono float64 waveform in [-1, 1] for the requested procedural SFX cue."""
    cue = normalize_sfx_name(name)
    rng = np.random.default_rng(_seed_for(cue, variant))

    if cue == "whoosh":
        dur = 0.42
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        noise = rng.normal(0.0, 1.0, size=n)
        sweep = 260.0 + 2400.0 * np.sin(np.pi * (t / dur)) ** 1.4
        filtered = _one_pole_lowpass(noise, sweep, sample_rate)
        env = np.sin(np.pi * (t / dur)) ** 1.6
        tone = 0.12 * np.sin(2.0 * np.pi * (140.0 + 180.0 * np.sin(np.pi * t / dur)) * t)
        sig = (filtered * 2.4 + tone) * env

    elif cue == "pop":
        dur = 0.095
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        freq = 240.0 + 520.0 * (1.0 - np.exp(-t * 42.0))
        phase = 2.0 * np.pi * np.cumsum(freq) / sample_rate
        attack = np.minimum(1.0, t / 0.004)
        decay = np.exp(-t * 36.0)
        sig = (0.85 * np.sin(phase) + 0.25 * np.sin(2.0 * phase)) * attack * decay

    elif cue == "hit":
        dur = 0.24
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        freq = 44.0 + 135.0 * np.exp(-t * 28.0)
        phase = 2.0 * np.pi * np.cumsum(freq) / sample_rate
        sub = np.sin(phase) * np.exp(-t * 14.0)
        crack = _one_pole_lowpass(rng.normal(0.0, 1.0, size=n), 2800.0, sample_rate) * np.exp(-t * 65.0)
        sig = np.tanh(1.5 * (0.9 * sub + 0.55 * crack))

    elif cue == "typewriter":
        dur = 0.055
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        noise = rng.normal(0.0, 1.0, size=n)
        high_snap = (noise - _one_pole_lowpass(noise, 1100.0, sample_rate)) * np.exp(-t * 140.0)
        body = (0.55 * np.sin(2.0 * np.pi * 1750.0 * t) + 0.35 * np.sin(2.0 * np.pi * 3320.0 * t)) * np.exp(-t * 95.0)
        sig = (0.75 * high_snap + body) * np.minimum(1.0, t / 0.0015)

    elif cue == "ui_click":
        dur = 0.032
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        sig = (
            (0.65 * np.sin(2.0 * np.pi * 1320.0 * t) + 0.45 * np.sin(2.0 * np.pi * 2640.0 * t))
            * np.exp(-t * 155.0)
            * np.minimum(1.0, t / 0.001)
        )

    elif cue == "ding":
        dur = 0.45
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        env = np.minimum(1.0, t / 0.003) * np.exp(-t * 7.5)
        sig = (
            0.70 * np.sin(2.0 * np.pi * 1046.5 * t)
            + 0.35 * np.sin(2.0 * np.pi * 2093.0 * t)
            + 0.18 * np.sin(2.0 * np.pi * 3136.0 * t) * np.exp(-t * 14.0)
        ) * env

    elif cue == "success":
        dur = 0.52
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        sig = np.zeros(n, dtype=np.float64)
        for offset_s, f_hz in ((0.0, 523.25), (0.09, 659.25), (0.18, 783.99), (0.27, 1046.5)):
            dt = t - offset_s
            active = dt >= 0.0
            env = np.where(
                active, np.minimum(1.0, np.maximum(0.0, dt) / 0.004) * np.exp(-np.maximum(0.0, dt) * 9.0), 0.0
            )
            sig += (
                0.65 * np.sin(2.0 * np.pi * f_hz * np.maximum(0.0, dt))
                + 0.25 * np.sin(4.0 * np.pi * f_hz * np.maximum(0.0, dt))
            ) * env

    elif cue == "fail":
        dur = 0.48
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        freq = 310.0 * (2.0 ** (-0.65 * (t / dur)))
        phase = 2.0 * np.pi * np.cumsum(freq) / sample_rate
        env = np.minimum(1.0, t / 0.01) * np.exp(-t * 4.5)
        sig = np.tanh(1.6 * (0.75 * np.sin(phase) + 0.35 * np.sin(2.0 * phase) + 0.2 * np.sin(3.0 * phase))) * env

    elif cue == "cash":
        dur = 0.55
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        # Mechanical drawer clink (0..0.11s) followed by bright twin-bell ring (0.10..0.55s)
        noise = rng.normal(0.0, 1.0, size=n)
        clink = (noise - _one_pole_lowpass(noise, 1800.0, sample_rate)) * np.exp(-t * 38.0) * (t < 0.12)
        bell_t = np.maximum(0.0, t - 0.10)
        bell_on = (t >= 0.10).astype(np.float64)
        bell_env = bell_on * np.minimum(1.0, bell_t / 0.002) * np.exp(-bell_t * 6.5)
        bell = (
            0.70 * np.sin(2.0 * np.pi * 2349.3 * bell_t)
            + 0.45 * np.sin(2.0 * np.pi * 3520.0 * bell_t)
            + 0.25 * np.sin(2.0 * np.pi * 4698.6 * bell_t)
        ) * bell_env
        sig = 0.55 * clink + bell

    else:  # riser
        dur = 1.25
        n = int(sample_rate * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        frac = t / dur
        freq = 110.0 * (2.0 ** (2.3 * frac))
        phase = 2.0 * np.pi * np.cumsum(freq) / sample_rate
        harmonics = 0.6 * np.sin(phase) + 0.3 * np.sin(2.0 * phase) + 0.15 * np.sin(3.0 * phase)
        air = _one_pole_lowpass(rng.normal(0.0, 1.0, size=n), 350.0 + 3600.0 * frac**1.5, sample_rate)
        env = (frac**2.1) * np.minimum(1.0, (dur - t) / 0.04)
        sig = (0.65 * harmonics + 1.1 * air) * env

    peak = float(np.max(np.abs(sig))) if len(sig) else 0.0
    if peak > 1e-9:
        sig = sig / peak * 0.88
    return np.clip(sig, -1.0, 1.0)


def write_wav(samples: np.ndarray, path: Path, sample_rate: int = SAMPLE_RATE) -> Path:
    """Write mono `(N,)` or multi-channel `(N, C)` float64 samples in [-1, 1] to a 16-bit PCM WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    channels = samples.shape[1] if samples.ndim == 2 else 1
    pcm = np.round(np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())
    return path


def _stft_bandpass_sweep(
    signal: np.ndarray,
    sample_rate: int,
    center_freqs_hz: np.ndarray,
    bandwidth_ratio: float,
) -> np.ndarray:
    """Fast vectorized STFT overlap-add time-varying Gaussian bandpass filter (pure NumPy)."""
    n_samples = signal.size
    n_fft = 512
    hop = 128
    window = np.hanning(n_fft).astype(np.float64)
    padded = np.pad(signal, (n_fft, n_fft))
    n_frames = 1 + (padded.size - n_fft) // hop
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)

    out = np.zeros_like(padded, dtype=np.float64)
    norm = np.zeros_like(padded, dtype=np.float64)

    for i in range(n_frames):
        start = i * hop
        frame = padded[start : start + n_fft] * window
        spec = np.fft.rfft(frame)
        orig_idx = min(max(0, start + n_fft // 2 - n_fft), max(0, n_samples - 1))
        fc = max(30.0, float(center_freqs_hz[orig_idx]))
        sigma = max(40.0, fc * bandwidth_ratio)
        response = np.exp(-0.5 * ((freqs - fc) / sigma) ** 2)
        filtered = np.fft.irfft(spec * response, n=n_fft) * window
        out[start : start + n_fft] += filtered
        norm[start : start + n_fft] += window**2

    valid = out[n_fft : n_fft + n_samples]
    valid_norm = np.maximum(norm[n_fft : n_fft + n_samples], 1e-8)
    return valid / valid_norm


def _bandpass_static(signal: np.ndarray, sample_rate: int, lo_hz: float, hi_hz: float) -> np.ndarray:
    """Smooth FFT bandpass filter for static noise shaping."""
    n = signal.size
    if n == 0:
        return signal
    spec = np.fft.rfft(signal)
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
    lo = max(10.0, lo_hz)
    hi = min(sample_rate * 0.48, max(lo + 20.0, hi_hz))
    mask = np.ones_like(freqs)
    low_slope = np.clip((freqs - lo * 0.7) / max(lo * 0.3, 1.0), 0.0, 1.0)
    high_slope = np.clip((hi * 1.25 - freqs) / max(hi * 0.25, 1.0), 0.0, 1.0)
    mask *= low_slope * high_slope
    return np.fft.irfft(spec * mask, n=n)


def synthesize_sfx_parametric(
    *,
    preset: str,
    duration_s: float,
    pitch_hz: float,
    intensity: float,
    direction: str,
    count: int | None,
    seed: int,
    sample_rate: int,
    channels: int,
    gain_db: float,
) -> np.ndarray:
    """Synthesize a deterministic procedural SFX waveform of shape `(n_samples, channels)` in `[-1, 1]`."""
    rng = np.random.default_rng(seed)
    n = max(16, int(round(duration_s * sample_rate)))
    t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float64)
    u = np.linspace(0.0, 1.0, n, endpoint=False, dtype=np.float64)

    if preset == "whoosh":
        noise = rng.standard_normal(n)
        if direction == "in":
            sweep = pitch_hz * (0.35 + 2.2 * (u**1.4))
            env = np.sin(np.pi * np.clip(u**0.75, 0.0, 1.0)) ** 1.3
        elif direction == "out":
            sweep = pitch_hz * (2.5 - 2.1 * (u**0.85))
            env = np.sin(np.pi * np.clip(u**1.3, 0.0, 1.0)) ** 1.3
        else:
            sweep = pitch_hz * (0.4 + 2.2 * np.sin(np.pi * u) ** 1.2)
            env = np.sin(np.pi * u) ** 1.5
        body = _stft_bandpass_sweep(noise, sample_rate, sweep, bandwidth_ratio=0.45)
        phase = 2.0 * np.pi * np.cumsum(sweep * 0.5) / sample_rate
        air_tone = 0.18 * intensity * np.sin(phase)
        mono = (body + air_tone) * env

    elif preset == "swoosh":
        noise = rng.standard_normal(n)
        if direction == "in":
            sweep = pitch_hz * (0.5 + 3.8 * (u**1.2))
        elif direction == "out":
            sweep = pitch_hz * (4.2 - 3.6 * (u**0.7))
        else:
            sweep = pitch_hz * (0.7 + 3.6 * np.sin(np.pi * u) ** 0.85)
        body = _stft_bandpass_sweep(noise, sample_rate, sweep, bandwidth_ratio=0.28)
        attack = np.clip(u / 0.18, 0.0, 1.0) ** 0.7
        release = np.exp(-3.5 * np.maximum(0.0, u - 0.18))
        env = attack * release
        whistle_phase = 2.0 * np.pi * np.cumsum(sweep * 0.75) / sample_rate
        mono = (body * 1.15 + 0.22 * intensity * np.sin(whistle_phase)) * env

    elif preset == "pop":
        f_inst = pitch_hz * (0.55 + 1.85 * np.exp(-t / max(0.012, duration_s * 0.18)))
        phase = 2.0 * np.pi * np.cumsum(f_inst) / sample_rate
        env = np.minimum(1.0, t / 0.0025) * np.exp(-t / max(0.015, duration_s * 0.24))
        transient = _bandpass_static(rng.standard_normal(n), sample_rate, 1200.0, 6000.0) * np.exp(-t / 0.004)
        mono = (np.sin(phase) + 0.35 * intensity * np.sin(2.0 * phase)) * env + 0.25 * intensity * transient

    elif preset == "hit":
        f_sub = pitch_hz * (0.35 + 1.3 * np.exp(-t / max(0.018, duration_s * 0.14)))
        phase = 2.0 * np.pi * np.cumsum(f_sub) / sample_rate
        sub = np.sin(phase) * np.exp(-t / max(0.04, duration_s * 0.32))
        snap_noise = _bandpass_static(rng.standard_normal(n), sample_rate, 600.0, 4800.0)
        snap = snap_noise * np.exp(-t / max(0.01, duration_s * 0.08))
        mono = np.tanh((1.0 + 2.0 * intensity) * (0.9 * sub + 0.65 * intensity * snap))

    elif preset == "impact":
        f_low = max(32.0, pitch_hz * 0.35) + max(40.0, pitch_hz * 1.15) * np.exp(-t / 0.055)
        phase = 2.0 * np.pi * np.cumsum(f_low) / sample_rate
        sub = (np.sin(phase) + 0.35 * np.sin(1.5 * phase)) * np.exp(-t / max(0.2, duration_s * 0.42))
        rumble = _bandpass_static(rng.standard_normal(n), sample_rate, 40.0, 320.0) * np.exp(
            -t / max(0.25, duration_s * 0.48)
        )
        crunch = _bandpass_static(rng.standard_normal(n), sample_rate, 500.0, 5200.0) * np.exp(-t / 0.035)
        mono = np.tanh((1.2 + 2.5 * intensity) * (0.85 * sub + 0.55 * rumble + 0.6 * intensity * crunch))

    elif preset == "riser":
        f_inst = pitch_hz * (2.0 ** (2.2 * (u**1.35)))
        phase = 2.0 * np.pi * np.cumsum(f_inst) / sample_rate
        tone = 0.55 * np.sin(phase) + 0.25 * np.sin(2.0 * phase) + 0.15 * np.sin(3.0 * phase)
        noise = rng.standard_normal(n)
        shimmer = _stft_bandpass_sweep(noise, sample_rate, np.minimum(f_inst * 2.5, sample_rate * 0.42), 0.3)
        swell = (0.04 + 0.96 * (u**2.2)) * (1.0 - np.clip((u - 0.97) / 0.03, 0.0, 1.0))
        mono = (tone * (0.5 + 0.5 * intensity) + shimmer * (0.45 + 0.55 * intensity)) * swell

    elif preset == "typewriter":
        mono = np.zeros(n, dtype=np.float64)
        key_count = count if count is not None else max(3, min(20, int(round(duration_s * 7.5))))
        base_positions = np.linspace(0.03, max(0.05, duration_s - 0.08), key_count)
        jitter_scale = min(0.025, duration_s / max(key_count * 4.0, 1.0))
        hit_len = max(16, int(round(0.045 * sample_rate)))
        ht = np.arange(hit_len, dtype=np.float64) / sample_rate
        for idx, base_pos in enumerate(base_positions):
            jitter = float(rng.uniform(-jitter_scale, jitter_scale)) if key_count > 1 else 0.0
            pos_s = max(0.0, min(duration_s - 0.02, base_pos + jitter))
            start_i = int(round(pos_s * sample_rate))
            end_i = min(n, start_i + hit_len)
            seg_len = end_i - start_i
            if seg_len <= 4:
                continue
            local_t = ht[:seg_len]
            f_var = pitch_hz * float(rng.uniform(0.92, 1.08))
            click_burst = _bandpass_static(rng.standard_normal(seg_len), sample_rate, 1600.0, 7500.0) * np.exp(
                -local_t / 0.0022
            )
            body = np.sin(2.0 * np.pi * f_var * local_t) * np.exp(-local_t / 0.008) + 0.5 * np.sin(
                2.0 * np.pi * (f_var * 1.73) * local_t
            ) * np.exp(-local_t / 0.005)
            vel = float(rng.uniform(0.75, 1.0)) * (0.5 + 0.5 * intensity)
            mono[start_i:end_i] += vel * (0.75 * click_burst + 0.55 * body)
            if key_count >= 8 and idx == key_count - 1:
                bell_len = min(n - start_i, int(round(0.18 * sample_rate)))
                bt = np.arange(bell_len, dtype=np.float64) / sample_rate
                mono[start_i : start_i + bell_len] += 0.25 * np.sin(2.0 * np.pi * 3120.0 * bt) * np.exp(-bt / 0.05)

    elif preset == "click":
        impulse = _bandpass_static(rng.standard_normal(n), sample_rate, max(300.0, pitch_hz * 0.45), pitch_hz * 2.2)
        primary = impulse * np.exp(-t / 0.0018) + 0.7 * np.sin(2.0 * np.pi * pitch_hz * t) * np.exp(-t / 0.0035)
        t2 = np.maximum(0.0, t - 0.011)
        gate2 = (t >= 0.011).astype(np.float64)
        secondary = gate2 * 0.28 * intensity * np.sin(2.0 * np.pi * (pitch_hz * 1.25) * t2) * np.exp(-t2 / 0.0025)
        mono = primary + secondary

    else:
        raise ValueError(f"unsupported preset: {preset!r}")

    mono = mono - float(np.mean(mono))
    fade_n = min(n // 4, max(4, int(round(0.002 * sample_rate))))
    if fade_n > 0:
        ramp = np.linspace(0.0, 1.0, fade_n, dtype=np.float64)
        mono[:fade_n] *= ramp
        mono[-fade_n:] *= ramp[::-1]

    peak = float(np.max(np.abs(mono))) if mono.size else 0.0
    target_amp = 10.0 ** (gain_db / 20.0)
    if peak > 1e-9:
        mono = mono * (target_amp / peak)
    mono = np.clip(mono, -1.0, 1.0)

    if channels == 1:
        return mono[:, np.newaxis]

    if preset in ("whoosh", "swoosh"):
        pan = u if direction != "out" else (1.0 - u)
        left_gain = np.cos(0.5 * np.pi * pan)
        right_gain = np.sin(0.5 * np.pi * pan)
        return np.stack([mono * left_gain, mono * right_gain], axis=1)
    delay = max(1, int(round(0.0006 * sample_rate)))
    right = np.concatenate([np.zeros(delay, dtype=np.float64), mono[:-delay]])
    return np.stack([mono, right], axis=1)


def render_sfx_wav(name: str, path: Path, *, sample_rate: int = SAMPLE_RATE, variant: int = 0) -> Path:
    return write_wav(synthesize_sfx(name, sample_rate=sample_rate, variant=variant), path, sample_rate=sample_rate)


def mix_sfx_events(
    events: Sequence[tuple[float, str, float]],
    total_duration_s: float,
    *,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Place `(time_s, cue_name, gain)` events onto a silent bed of length `total_duration_s`."""
    total_samples = max(1, int(round(total_duration_s * sample_rate)))
    bed = np.zeros(total_samples, dtype=np.float64)
    cache: dict[tuple[str, int], np.ndarray] = {}
    for idx, (at_s, cue, gain) in enumerate(events):
        if at_s < 0 or at_s >= total_duration_s:
            continue
        canonical = normalize_sfx_name(cue)
        variant = idx % 4 if canonical == "typewriter" else 0
        key = (canonical, variant)
        if key not in cache:
            cache[key] = synthesize_sfx(canonical, sample_rate=sample_rate, variant=variant)
        clip = cache[key] * float(gain)
        start = int(round(at_s * sample_rate))
        end = min(total_samples, start + len(clip))
        if end > start:
            bed[start:end] += clip[: end - start]
    # Add subtle low-level room floor so AAC encoding always has clean continuous audio energy.
    peak = float(np.max(np.abs(bed)))
    if peak > 0.92:
        bed = np.tanh(bed / peak * 1.15) * 0.9
    return np.clip(bed, -1.0, 1.0)


def build_film_soundtrack(
    scenes: Sequence[dict[str, Any]],
    out_wav: Path,
    *,
    sample_rate: int = SAMPLE_RATE,
) -> dict[str, Any]:
    """Generate and write the complete deterministic procedural SFX track for a scene list."""
    events: list[tuple[float, str, float]] = []
    cursor = 0.0
    for idx, sc in enumerate(scenes):
        dur = max(0.25, float(sc.get("duration_s", 2.0)))
        cues = list(sc.get("sfx") or [])
        kind = sc.get("kind", "calm")
        if idx > 0 and not cues:
            cues = ["whoosh"] if kind != "title_card" else ["riser"]
        if sc.get("impact_flash") and "hit" not in cues:
            cues.append("hit")
        if sc.get("hud_pop") and "pop" not in cues:
            cues.append("pop")

        if kind == "title_card":
            title_text = str(sc.get("narrator_text") or sc.get("visual") or "TITLE")
            letters = min(16, max(4, len(title_text.strip())))
            step = min(0.11, (dur * 0.35) / max(1, letters))
            for k in range(letters):
                events.append((cursor + 0.15 + k * step, "typewriter", 0.55))
            if "riser" in cues:
                events.append((cursor, "riser", 0.45))
        else:
            for c_idx, cue_raw in enumerate(cues):
                try:
                    cue = normalize_sfx_name(str(cue_raw))
                except ValueError:
                    continue
                offset = 0.0 if c_idx == 0 else min(dur * 0.45, 0.22 * c_idx)
                gain = 0.72 if cue in ("hit", "whoosh") else 0.58
                events.append((cursor + offset, cue, gain))
        cursor += dur

    total_s = max(0.5, cursor)
    samples = mix_sfx_events(events, total_s, sample_rate=sample_rate)
    write_wav(samples, out_wav, sample_rate=sample_rate)
    return {
        "path": str(out_wav),
        "sample_rate": sample_rate,
        "duration_s": round(total_s, 3),
        "event_count": len(events),
        "cues_used": sorted({e[1] for e in events}),
        "provenance": dict(PROVENANCE),
    }
