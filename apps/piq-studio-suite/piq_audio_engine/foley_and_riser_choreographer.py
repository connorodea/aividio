"""
Frame-Accurate `BeatPlanner` Foley & Mid-Roll Cliffhanger Riser Choreographer
(`foley_and_riser_choreographer.py`)

Synthesizes restrained, editorial-grade `48kHz` stereo sound-design stems (`A3`) locked to
the exact millisecond of `piq_engine`'s `BeatPlanner` `V3` overlays, archival soundbites,
and [YouTube Mid-Roll Ad Break](https://support.google.com/youtube/answer/6175006?hl=en) cliffhangers:
1. `banner_sub_drop`  (`0.00s` on `chapter_banner`): Warm `44 Hz -> 26 Hz` sub-boom + brushed transient.
2. `dossier_stamp`    (`pip_dossier_stamp`): Tactile mechanical stamp thud (`95 Hz` punch + crisp paper snap).
3. `split_whoosh`     (`split_screen_5050`): Smooth stereo filtered air pan (`Left -> Right`).
4. `relay_click`      (`lower_left_sweep`, `progressive_cards`, `source_badge`): Subtle `-22 dBFS` microfiche click.
5. `tape_click`       (`[ARCHIVAL_SOUNDBITE]` boundaries): `18ms` magnetic-tape engage/disengage click.
6. `midroll_riser`    (`midroll_hinge_after_chapter == True`): `3.2s` rising harmonic swell cutting cleanly
                      `0.12s` before chapter end to propel viewers across the mid-roll ad break!
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np

from .schemas import FoleyCueEvent
from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain


class FoleyAndRiserChoreographer:
    SAMPLE_RATE = 48000

    @classmethod
    def plan_chapter_foley_cues(
        cls,
        chapter_index: int,
        chapter_duration_sec: float,
        soundbite_windows: List[Dict],
        midroll_hinge_after: bool = False,
    ) -> List[FoleyCueEvent]:
        """Replicates `BeatPlanner.plan_chapter_beats()` exact timing so foley locks 1:1 to `V3` graphics."""
        num_cuts = max(6, math.ceil(chapter_duration_sec / 5.0))
        cut_dur = chapter_duration_sec / float(num_cuts)
        cues: List[FoleyCueEvent] = []

        # Beat 1: Chapter banner wipe at 0.00s
        b1_end = min(3.8, cut_dur)
        cues.append(FoleyCueEvent(0.02, "banner_sub_drop", 1.35, -14.5))

        # Beat 2: PiP dossier stamp
        b2_start = round(b1_end, 3)
        b2_end = min(b2_start + cut_dur * 1.5, chapter_duration_sec * 0.35)
        if b2_start + 0.6 < chapter_duration_sec:
            cues.append(FoleyCueEvent(b2_start, "dossier_stamp", 0.42, -16.0))

        # Intermediate V3 beats
        templates = ["lower_left_sweep", "split_screen_5050", "progressive_cards", "source_badge"]
        curr = b2_end
        rem = num_cuts - 2
        for i in range(rem):
            tpl = templates[i % len(templates)]
            if curr + 0.5 < chapter_duration_sec - 1.0:
                if tpl == "split_screen_5050":
                    cues.append(FoleyCueEvent(round(curr, 3), "split_whoosh", 0.55, -18.5))
                else:
                    cues.append(FoleyCueEvent(round(curr, 3), "relay_click", 0.08, -22.0))
            curr += cut_dur

        # Soundbite magnetic-tape engage/disengage clicks
        for sb in soundbite_windows:
            if int(sb.get("chapter_index", -1)) == chapter_index:
                st = max(0.05, float(sb.get("soundbite_start_sec", 0.0)) - 0.04)
                en = min(chapter_duration_sec - 0.08, float(sb.get("soundbite_end_sec", 0.0)) + 0.02)
                cues.append(FoleyCueEvent(round(st, 3), "tape_click", 0.03, -19.0))
                if en > st + 0.3:
                    cues.append(FoleyCueEvent(round(en, 3), "tape_click", 0.03, -19.0))

        # Mid-roll cliffhanger tension swell over final 3.2s (cuts 0.12s before end!)
        if midroll_hinge_after and chapter_duration_sec >= 6.0:
            r_dur = min(3.2, chapter_duration_sec * 0.35)
            r_start = round(chapter_duration_sec - r_dur - 0.12, 3)
            cues.append(FoleyCueEvent(max(0.5, r_start), "midroll_riser", round(r_dur, 3), -14.0))

        cues.sort(key=lambda c: c.timestamp_sec)
        return cues

    @classmethod
    def render_chapter_foley_stem(
        cls,
        duration_sec: float,
        cues: List[FoleyCueEvent],
        out_wav: Path,
    ) -> Path:
        sr = cls.SAMPLE_RATE
        total_n = max(sr, int(round(duration_sec * sr)))
        stem = np.zeros((total_n, 2), dtype=np.float32)
        rng = np.random.default_rng(101)

        for cue in cues:
            st_idx = max(0, min(total_n - 1, int(round(cue.timestamp_sec * sr))))
            n_c = max(16, min(total_n - st_idx, int(round(cue.duration_sec * sr))))
            if n_c < 16:
                continue
            lin_gain = float(10.0 ** (cue.gain_db / 20.0)) * 32767.0
            tc = np.arange(n_c, dtype=np.float32) / float(sr)

            if cue.cue_type == "banner_sub_drop":
                # Exponential pitch drop 46 Hz -> 26 Hz + subtle stereo air shimmer
                phase = 2.0 * np.pi * (26.0 * tc + (20.0 / 3.2) * (1.0 - np.exp(-3.2 * tc)))
                env = np.exp(-2.6 * tc) * np.minimum(1.0, tc / 0.012)
                sub = np.sin(phase) * env
                air = rng.normal(0.0, 0.12, size=n_c).astype(np.float32) * np.exp(-9.0 * tc)
                sig = np.column_stack([sub + air, sub + air * 0.85]) * lin_gain

            elif cue.cue_type == "dossier_stamp":
                env = np.exp(-14.0 * tc) * np.minimum(1.0, tc / 0.004)
                thud = 0.75 * np.sin(2.0 * np.pi * 96.0 * tc) * env
                snap = 0.35 * rng.normal(0.0, 1.0, size=n_c).astype(np.float32) * np.exp(-38.0 * tc)
                sig = np.column_stack([thud + snap, thud + snap * 0.92]) * lin_gain

            elif cue.cue_type == "split_whoosh":
                u = tc / float(max(0.05, cue.duration_sec))
                bell = np.sin(np.pi * np.clip(u, 0.0, 1.0)) ** 1.6
                noise = rng.normal(0.0, 0.35, size=n_c).astype(np.float32)
                # Smooth moving-average band-shaping + L->R stereo pan
                kernel = np.ones(18, dtype=np.float32) / 18.0
                shaped = np.convolve(noise, kernel, mode="same") * bell * 2.4
                pan_r = np.clip(u, 0.0, 1.0)
                pan_l = 1.0 - pan_r
                sig = np.column_stack([shaped * pan_l, shaped * pan_r]) * lin_gain

            elif cue.cue_type in ("relay_click", "tape_click"):
                env = np.exp(-95.0 * tc)
                click = (0.65 * np.sin(2.0 * np.pi * 1850.0 * tc) + 0.35 * np.sin(2.0 * np.pi * 620.0 * tc)) * env
                sig = np.column_stack([click, click]) * lin_gain

            else:  # "midroll_riser"
                u = np.clip(tc / float(max(0.1, cue.duration_sec)), 0.0, 1.0)
                env = (u ** 2.2) * np.minimum(1.0, (1.0 - u) * 28.0)  # Razor cut at end!
                # Rising octave sweep 110 Hz -> 220 Hz + 220 Hz -> 440 Hz
                f_inst = 110.0 * (1.0 + u)
                ph = 2.0 * np.pi * np.cumsum(f_inst) / float(sr)
                riser_l = (0.65 * np.sin(ph) + 0.35 * np.sin(2.0 * ph + 0.3)) * env
                riser_r = (0.65 * np.sin(ph + 0.4) + 0.35 * np.sin(2.0 * ph)) * env
                sig = np.column_stack([riser_l, riser_r]) * lin_gain

            stem[st_idx : st_idx + n_c] += sig

        clipped = np.clip(stem, -31000.0, 31000.0).astype(np.int16)
        return VoiceProsodyAndVocalChain.write_stereo_48k_pcm(out_wav, clipped)
