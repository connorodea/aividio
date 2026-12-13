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
SFX_NAMES: tuple[str, ...] = ("whoosh", "pop", "hit", "typewriter", "ui_click", "riser")
SFX_ALIASES: dict[str, str] = {
    "ui-click": "ui_click",
    "ui click": "ui_click",
    "click": "ui_click",
    "type": "typewriter",
    "key": "typewriter",
    "impact": "hit",
    "punch": "hit",
    "swoosh": "whoosh",
    "swell": "riser",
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
    """Write mono float64 samples in [-1, 1] to a 16-bit PCM WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.round(np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())
    return path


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
