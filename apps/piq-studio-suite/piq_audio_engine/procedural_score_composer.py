"""
5-Mood Act-Aware Procedural Investigative Score Composer (`procedural_score_composer.py`)

Synthesizes lush, 100% Content-ID-free `48kHz` stereo documentary score stems (`A2`)
mapped to each chapter's narrative Act, with a built-in `300 Hz - 3.4 kHz` spectral
vocal-presence pocket so spoken dialogue cuts through cleanly on all playback devices:
1. `cold_open_pulse`       — Act 1: 92 BPM muted sub-bass ostinato + dark D-minor pad + subtle clockwork pulse.
2. `forensic_ledger`       — Act 2: Minimalist glass/Rhodes D-minor-add9 arpeggiated pulse + warm sub-bed.
3. `contradiction_tension` — Act 3: Suspended minor-second tension cluster (Eb/D) + 68 BPM heartbeat pulse.
4. `systemic_escalation`   — Act 4: Driving 108 BPM filtered bass pulse + rising upper-fifth shimmer.
5. `sober_resolution`      — Act 5: Warm Dsus2 ambient pad + slow harmonic decay.
"""
from __future__ import annotations

import math
import os
import subprocess
import threading
from pathlib import Path

import numpy as np

from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain

SCORE_MOODS = (
    "cold_open_pulse",
    "forensic_ledger",
    "contradiction_tension",
    "systemic_escalation",
    "sober_resolution",
)


class ProceduralScoreComposer:
    SAMPLE_RATE = 48000

    @staticmethod
    def select_mood_for_chapter(chapter_index: int, total_chapters: int, act_number: int = 0) -> str:
        if chapter_index == 1 or act_number == 1:
            return "cold_open_pulse"
        if act_number == 2:
            return "forensic_ledger"
        if act_number == 3:
            return "contradiction_tension"
        if act_number == 4:
            return "systemic_escalation"
        if act_number >= 5 or chapter_index == total_chapters:
            return "sober_resolution"

        # Proportional progression fallback when `act_number` is unspecified
        ratio = chapter_index / float(max(1, total_chapters))
        if ratio <= 0.35:
            return "forensic_ledger"
        if ratio <= 0.65:
            return "contradiction_tension"
        if ratio < 0.92:
            return "systemic_escalation"
        return "sober_resolution"

    @classmethod
    def compose_chapter_score_stem(
        cls,
        mood: str,
        duration_sec: float,
        out_wav: Path,
    ) -> Path:
        """
        Synthesizes an exact `duration_sec` 48kHz stereo score stem (`A2`) and carves a
        `-5.5 dB` vocal pocket at `300 Hz - 3.4 kHz` via FFmpeg parametric EQ.
        """
        sr = cls.SAMPLE_RATE
        n = max(sr, int(round(duration_sec * sr)))
        t = np.arange(n, dtype=np.float32) / float(sr)

        # D2=73.42 Hz, A2=110.0 Hz, D3=146.83 Hz, E3=164.81 Hz, F3=174.61 Hz, Bb2=116.54 Hz, Eb3=155.56 Hz
        if mood == "cold_open_pulse":
            bpm_hz = 92.0 / 60.0
            pulse_env = np.power(0.5 + 0.5 * np.sin(2.0 * np.pi * bpm_hz * t - math.pi / 2.0), 4.0)
            sub_l = 0.52 * np.sin(2.0 * np.pi * 73.42 * t) * (0.45 + 0.55 * pulse_env)
            sub_r = 0.52 * np.sin(2.0 * np.pi * 73.60 * t) * (0.45 + 0.55 * pulse_env)
            pad_l = 0.22 * np.sin(2.0 * np.pi * 146.83 * t) + 0.14 * np.sin(2.0 * np.pi * 220.0 * t)
            pad_r = 0.22 * np.sin(2.0 * np.pi * 147.10 * t) + 0.14 * np.sin(2.0 * np.pi * 174.61 * t)
            # Subtle high clockwork tick on beat
            tick_env = np.power(np.maximum(0.0, np.sin(2.0 * np.pi * bpm_hz * t)), 36.0)
            tick = 0.08 * tick_env * np.sin(2.0 * np.pi * 4200.0 * t)
            left = sub_l + pad_l + tick
            right = sub_r + pad_r + tick * 0.7

        elif mood == "forensic_ledger":
            # Minimalist glass/Rhodes D-minor-add9 pulse (76 BPM eighth-note shimmer)
            step_hz = (76.0 / 60.0) * 2.0
            arp_gate = np.power(np.maximum(0.0, np.sin(2.0 * np.pi * step_hz * t)), 8.0)
            slow_lfo = 0.5 + 0.5 * np.sin(2.0 * np.pi * 0.12 * t)
            bass = 0.45 * np.sin(2.0 * np.pi * 73.42 * t) + 0.20 * np.sin(2.0 * np.pi * 110.0 * t)
            glass_l = 0.24 * arp_gate * (
                np.sin(2.0 * np.pi * 293.66 * t) * slow_lfo + np.sin(2.0 * np.pi * 329.63 * t) * (1.0 - slow_lfo)
            )
            glass_r = 0.24 * arp_gate * (
                np.sin(2.0 * np.pi * 349.23 * t) * slow_lfo + np.sin(2.0 * np.pi * 440.0 * t) * (1.0 - slow_lfo)
            )
            left = bass + glass_l
            right = bass * 0.98 + glass_r

        elif mood == "contradiction_tension":
            # Dark minor-second tension cluster (D + Eb dissonance) + 68 BPM heartbeat pulse
            hb_hz = 68.0 / 60.0
            hb_env = np.power(np.maximum(0.0, np.sin(2.0 * np.pi * hb_hz * t)), 14.0)
            sub = 0.56 * hb_env * np.sin(2.0 * np.pi * 55.0 * t) + 0.30 * np.sin(2.0 * np.pi * 73.42 * t)
            diss_l = 0.20 * np.sin(2.0 * np.pi * 146.83 * t) + 0.16 * np.sin(2.0 * np.pi * 155.56 * t)
            diss_r = 0.20 * np.sin(2.0 * np.pi * 155.80 * t) + 0.16 * np.sin(2.0 * np.pi * 220.0 * t)
            left = sub + diss_l
            right = sub + diss_r

        elif mood == "systemic_escalation":
            # Driving 108 BPM eighth-note pulse + rising harmonic tension
            drv_hz = (108.0 / 60.0) * 2.0
            drv_env = 0.35 + 0.65 * np.power(np.maximum(0.0, np.sin(2.0 * np.pi * drv_hz * t)), 6.0)
            swell = 0.70 + 0.30 * (t / float(max(1.0, duration_sec)))
            bass = 0.50 * drv_env * np.sin(2.0 * np.pi * 73.42 * t)
            harm_l = 0.24 * swell * np.sin(2.0 * np.pi * 220.0 * t) + 0.12 * np.sin(2.0 * np.pi * 440.0 * t)
            harm_r = 0.24 * swell * np.sin(2.0 * np.pi * 293.66 * t) + 0.12 * np.sin(2.0 * np.pi * 349.23 * t)
            left = bass + harm_l
            right = bass + harm_r

        else:  # "sober_resolution"
            lfo = 0.65 + 0.35 * np.sin(2.0 * np.pi * 0.09 * t)
            left = lfo * (
                0.42 * np.sin(2.0 * np.pi * 73.42 * t)
                + 0.25 * np.sin(2.0 * np.pi * 164.81 * t)
                + 0.18 * np.sin(2.0 * np.pi * 220.0 * t)
            )
            right = lfo * (
                0.42 * np.sin(2.0 * np.pi * 73.55 * t)
                + 0.25 * np.sin(2.0 * np.pi * 220.3 * t)
                + 0.18 * np.sin(2.0 * np.pi * 293.66 * t)
            )

        # Smooth 0.45s chapter fade-in and 0.60s fade-out
        fi = min(int(0.45 * sr), n // 6)
        fo = min(int(0.60 * sr), n // 6)
        if fi > 4:
            ramp_in = np.linspace(0.0, 1.0, fi, dtype=np.float32)
            left[:fi] *= ramp_in
            right[:fi] *= ramp_in
        if fo > 4:
            ramp_out = np.linspace(1.0, 0.0, fo, dtype=np.float32)
            left[-fo:] *= ramp_out
            right[-fo:] *= ramp_out

        # Scale nominal stem peak to ~ -12 dBFS before carving the 300 Hz - 3.4 kHz vocal pocket
        peak = max(1e-4, float(max(np.max(np.abs(left)), np.max(np.abs(right)))))
        scale = (0.24 * 32767.0) / peak
        raw_stereo = np.column_stack([left * scale, right * scale]).astype(np.int16)

        raw_tmp = out_wav.with_name(f"._{out_wav.stem}_{os.getpid()}_{threading.get_ident()}_raw.wav")
        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(raw_tmp, raw_stereo)
        try:
            # Carve -5.5 dB vocal intelligibility pocket centered at 1.2 kHz (300 Hz - 3.4 kHz)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_tmp),
                    "-af", "equalizer=f=1250:t=q:w=0.65:g=-5.5,lowpass=f=9500",
                    "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                    str(out_wav),
                ],
                timeout=90.0,
                check=True,
            )
        finally:
            raw_tmp.unlink(missing_ok=True)
        return out_wav
