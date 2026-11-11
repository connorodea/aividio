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
from typing import Dict, Optional

import numpy as np

from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain

SCORE_MOODS = (
    "cold_open_pulse",
    "forensic_ledger",
    "contradiction_tension",
    "systemic_escalation",
    "sober_resolution",
)

_TWO_PI = 2.0 * math.pi


class ProceduralScoreComposer:
    SAMPLE_RATE = 48000
    BLOCK_SAMPLES = 48000 * 4  # 4.0s chunked IEEE-754 float64 phase-continuous synthesis
    EQUAL_POWER_XFADE_SEC = 1.5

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

    @staticmethod
    def _osc_sin(
        freq_hz: float,
        k_f64: np.ndarray,
        sr: int,
        phase_state: Dict[str, float],
        key: str,
        phase_offset: float = 0.0,
    ) -> np.ndarray:
        """IEEE-754 binary64 modulo-2pi phase-continuous sine oscillator across arbitrary stem lengths."""
        phi0 = float(phase_state.get(key, 0.0))
        dphi = (_TWO_PI * float(freq_hz)) / float(sr)
        inst_phase = np.mod(phi0 + phase_offset + k_f64 * dphi, _TWO_PI)
        phase_state[key] = math.fmod(phi0 + float(len(k_f64)) * dphi, _TWO_PI)
        return np.sin(inst_phase)

    @classmethod
    def loop_stem_equal_power(
        cls,
        source_pcm: np.ndarray,
        target_n: int,
        sr: int = SAMPLE_RATE,
        xfade_sec: float = EQUAL_POWER_XFADE_SEC,
    ) -> np.ndarray:
        """Loops a stereo stem to exact `target_n` samples using `1.5s` equal-power sin/cos crossfades."""
        if target_n <= 0:
            return np.zeros((0, 2), dtype=np.int16)
        if len(source_pcm) == 0:
            return np.zeros((target_n, 2), dtype=np.int16)

        src_2d = source_pcm if source_pcm.ndim == 2 else np.column_stack([source_pcm, source_pcm])
        if len(src_2d) >= target_n:
            out = src_2d[:target_n].astype(np.float32, copy=True)
        else:
            src_f = src_2d.astype(np.float32)
            src_len = len(src_f)
            xf = min(int(round(float(xfade_sec) * sr)), src_len // 3)
            if xf < 64:
                reps = (target_n // src_len) + 2
                out = np.tile(src_f, (reps, 1))[:target_n].copy()
            else:
                theta = np.linspace(0.0, 0.5 * math.pi, xf, dtype=np.float64)[:, None]
                fade_out_w = np.cos(theta).astype(np.float32)
                fade_in_w = np.sin(theta).astype(np.float32)
                seam = src_f[-xf:] * fade_out_w + src_f[:xf] * fade_in_w

                out = np.empty((target_n, 2), dtype=np.float32)
                head_n = min(target_n, src_len - xf)
                out[:head_n] = src_f[:head_n]
                cursor = head_n
                mid_body = src_f[xf : src_len - xf]
                mid_len = len(mid_body)
                while cursor < target_n:
                    s_end = min(target_n, cursor + xf)
                    out[cursor:s_end] = seam[: s_end - cursor]
                    cursor = s_end
                    if cursor >= target_n:
                        break
                    if mid_len > 0:
                        b_end = min(target_n, cursor + mid_len)
                        out[cursor:b_end] = mid_body[: b_end - cursor]
                        cursor = b_end

        fi = min(int(round(0.40 * sr)), target_n // 10)
        fo = min(int(round(0.60 * sr)), target_n // 10)
        if fi > 8:
            c_in = (0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, fi, dtype=np.float32))))[:, None]
            out[:fi] *= c_in
        if fo > 8:
            c_out = (0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, fo, dtype=np.float32))))[:, None]
            out[-fo:] *= c_out

        ceiling = float(32767.0 * (10.0 ** (-1.5 / 20.0)))
        peak = float(np.max(np.abs(out))) if len(out) > 0 else 0.0
        if peak > ceiling:
            out *= np.float32(ceiling / peak)
        return np.round(out).astype(np.int16)

    @classmethod
    def synthesize_phase_continuous_raw_stereo(
        cls,
        mood: str,
        total_samples: int,
        sr: int = SAMPLE_RATE,
        phase_state: Optional[Dict[str, float]] = None,
    ) -> np.ndarray:
        """Synthesizes IEEE-754 float64 phase-continuous stereo score samples without phase drift."""
        n = max(1, int(total_samples))
        state: Dict[str, float] = phase_state if phase_state is not None else {}
        left_all = np.empty(n, dtype=np.float32)
        right_all = np.empty(n, dtype=np.float32)
        dur_sec = max(1.0, float(n) / float(sr))

        for i0 in range(0, n, cls.BLOCK_SAMPLES):
            i1 = min(n, i0 + cls.BLOCK_SAMPLES)
            m = i1 - i0
            k = np.arange(m, dtype=np.float64)

            if mood == "cold_open_pulse":
                bpm_hz = 92.0 / 60.0
                s_env = cls._osc_sin(bpm_hz, k, sr, state, "cop_bpm_env", phase_offset=-0.5 * math.pi)
                pulse_env = np.power(0.5 + 0.5 * s_env, 4.0)
                sub_l = 0.52 * cls._osc_sin(73.42, k, sr, state, "cop_sub_l") * (0.45 + 0.55 * pulse_env)
                sub_r = 0.52 * cls._osc_sin(73.60, k, sr, state, "cop_sub_r") * (0.45 + 0.55 * pulse_env)
                pad_l = (
                    0.22 * cls._osc_sin(146.83, k, sr, state, "cop_pad_l1")
                    + 0.14 * cls._osc_sin(220.0, k, sr, state, "cop_pad_l2")
                )
                pad_r = (
                    0.22 * cls._osc_sin(147.10, k, sr, state, "cop_pad_r1")
                    + 0.14 * cls._osc_sin(174.61, k, sr, state, "cop_pad_r2")
                )
                tick_beat = cls._osc_sin(bpm_hz, k, sr, state, "cop_tick_gate")
                tick_env = np.power(np.maximum(0.0, tick_beat), 36.0)
                tick = 0.06 * tick_env * cls._osc_sin(4200.0, k, sr, state, "cop_tick_car")
                l_blk = sub_l + pad_l + tick
                r_blk = sub_r + pad_r + tick * 0.7

            elif mood == "forensic_ledger":
                step_hz = (76.0 / 60.0) * 2.0
                arp_gate = np.power(np.maximum(0.0, cls._osc_sin(step_hz, k, sr, state, "fl_arp")), 8.0)
                slow_lfo = 0.5 + 0.5 * cls._osc_sin(0.12, k, sr, state, "fl_lfo")
                bass = (
                    0.45 * cls._osc_sin(73.42, k, sr, state, "fl_b1")
                    + 0.20 * cls._osc_sin(110.0, k, sr, state, "fl_b2")
                )
                glass_l = 0.24 * arp_gate * (
                    cls._osc_sin(293.66, k, sr, state, "fl_gl1") * slow_lfo
                    + cls._osc_sin(329.63, k, sr, state, "fl_gl2") * (1.0 - slow_lfo)
                )
                glass_r = 0.24 * arp_gate * (
                    cls._osc_sin(349.23, k, sr, state, "fl_gr1") * slow_lfo
                    + cls._osc_sin(440.0, k, sr, state, "fl_gr2") * (1.0 - slow_lfo)
                )
                l_blk = bass + glass_l
                r_blk = bass * 0.98 + glass_r

            elif mood == "contradiction_tension":
                hb_hz = 68.0 / 60.0
                hb_env = np.power(np.maximum(0.0, cls._osc_sin(hb_hz, k, sr, state, "ct_hb")), 14.0)
                sub = (
                    0.56 * hb_env * cls._osc_sin(55.0, k, sr, state, "ct_sub1")
                    + 0.30 * cls._osc_sin(73.42, k, sr, state, "ct_sub2")
                )
                diss_l = (
                    0.20 * cls._osc_sin(146.83, k, sr, state, "ct_dl1")
                    + 0.16 * cls._osc_sin(155.56, k, sr, state, "ct_dl2")
                )
                diss_r = (
                    0.20 * cls._osc_sin(155.80, k, sr, state, "ct_dr1")
                    + 0.16 * cls._osc_sin(220.0, k, sr, state, "ct_dr2")
                )
                l_blk = sub + diss_l
                r_blk = sub + diss_r

            elif mood == "systemic_escalation":
                drv_hz = (108.0 / 60.0) * 2.0
                drv_env = 0.35 + 0.65 * np.power(np.maximum(0.0, cls._osc_sin(drv_hz, k, sr, state, "se_drv")), 6.0)
                t_abs = (float(i0) + k) / float(sr)
                swell = 0.70 + 0.30 * np.clip(t_abs / dur_sec, 0.0, 1.0)
                bass = 0.50 * drv_env * cls._osc_sin(73.42, k, sr, state, "se_bass")
                harm_l = (
                    0.24 * swell * cls._osc_sin(220.0, k, sr, state, "se_hl1")
                    + 0.12 * cls._osc_sin(440.0, k, sr, state, "se_hl2")
                )
                harm_r = (
                    0.24 * swell * cls._osc_sin(293.66, k, sr, state, "se_hr1")
                    + 0.12 * cls._osc_sin(349.23, k, sr, state, "se_hr2")
                )
                l_blk = bass + harm_l
                r_blk = bass + harm_r

            else:  # "sober_resolution"
                lfo = 0.65 + 0.35 * cls._osc_sin(0.09, k, sr, state, "sr_lfo")
                l_blk = lfo * (
                    0.42 * cls._osc_sin(73.42, k, sr, state, "sr_l1")
                    + 0.25 * cls._osc_sin(164.81, k, sr, state, "sr_l2")
                    + 0.18 * cls._osc_sin(220.0, k, sr, state, "sr_l3")
                )
                r_blk = lfo * (
                    0.42 * cls._osc_sin(73.55, k, sr, state, "sr_r1")
                    + 0.25 * cls._osc_sin(220.30, k, sr, state, "sr_r2")
                    + 0.18 * cls._osc_sin(293.66, k, sr, state, "sr_r3")
                )

            left_all[i0:i1] = l_blk.astype(np.float32)
            right_all[i0:i1] = r_blk.astype(np.float32)

        return np.column_stack([left_all, right_all])

    @classmethod
    def compose_chapter_score_stem(
        cls,
        mood: str,
        duration_sec: float,
        out_wav: Path,
        curated_stem_wav: Optional[Path] = None,
        phase_state: Optional[Dict[str, float]] = None,
    ) -> Path:
        """
        Synthesizes (or `1.5s` equal-power loops a curated stem into) an exact `duration_sec`
        48kHz stereo score stem (`A2`) and carves a `-5.5 dB` vocal pocket (`300 Hz - 3.4 kHz`).
        """
        sr = cls.SAMPLE_RATE
        n = max(sr, int(round(duration_sec * sr)))

        used_curated = False
        if curated_stem_wav is not None:
            try:
                if curated_stem_wav.is_file():
                    src_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(curated_stem_wav)
                    if len(src_pcm) >= sr:
                        raw_stereo = cls.loop_stem_equal_power(src_pcm, n, sr=sr, xfade_sec=cls.EQUAL_POWER_XFADE_SEC)
                        used_curated = True
            except OSError:
                used_curated = False

        if not used_curated:
            stereo_f = cls.synthesize_phase_continuous_raw_stereo(mood, n, sr=sr, phase_state=phase_state)

            # Smooth raised-cosine 0.45s chapter fade-in and 0.60s fade-out (zero slope click)
            fi = min(int(round(0.45 * sr)), n // 6)
            fo = min(int(round(0.60 * sr)), n // 6)
            if fi > 4:
                ramp_in = (0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, fi, dtype=np.float32))))[:, None]
                stereo_f[:fi] *= ramp_in
            if fo > 4:
                ramp_out = (0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, fo, dtype=np.float32))))[:, None]
                stereo_f[-fo:] *= ramp_out

            # Scale nominal stem peak to ~ -12 dBFS before carving the 300 Hz - 3.4 kHz vocal pocket
            peak = max(1e-4, float(np.max(np.abs(stereo_f))))
            scale = np.float32((0.24 * 32767.0) / peak)
            raw_stereo = np.round(stereo_f * scale).astype(np.int16)

        raw_tmp = out_wav.with_name(f"._{out_wav.stem}_{os.getpid()}_{threading.get_ident()}_raw.wav")
        eq_tmp = out_wav.with_name(f"._{out_wav.stem}_{os.getpid()}_{threading.get_ident()}_eq.wav")
        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(raw_tmp, raw_stereo)
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_tmp),
                    "-af", "equalizer=f=1250:t=q:w=0.65:g=-5.5,lowpass=f=9500",
                    "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                    str(eq_tmp),
                ],
                timeout=90.0,
                check=True,
            )
            eq_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(eq_tmp)
            if len(eq_pcm) > n:
                eq_pcm = eq_pcm[:n]
            elif len(eq_pcm) < n:
                eq_pcm = np.vstack([eq_pcm, np.zeros((n - len(eq_pcm), 2), dtype=np.int16)])
            VoiceProsodyAndVocalChain.write_stereo_48k_pcm(out_wav, eq_pcm)
        finally:
            raw_tmp.unlink(missing_ok=True)
            eq_tmp.unlink(missing_ok=True)
        return out_wav
