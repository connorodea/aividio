"""
Restraint-First Documentary `A5_Subtle_Foley` & Pre-Midroll Open-Loop Riser Choreographer
(`foley_and_riser_choreographer.py`)

Synthesizes restrained, broadcast-grade `48kHz` stereo documentary foley stems (`A5_Subtle_Foley`)
with word-trigger-locked low-level tactile accents (`-24` to `-28 dBFS`, zero loud whoosh spam)
and `1.8s` cosine-tapered pre-midroll tension swells ending cleanly on the open-loop cut:
1. `banner_sub_drop`   (`0.02s` chapter head): Restrained `-24.5 dBFS` warm low settle + soft paper edge.
2. `dossier_stamp`     (first evidence beat / spoken trigger): `-25.2 dBFS` muted archival press + parchment fiber.
3. `paper_rustle`      (word-trigger-locked): `-26.0 dBFS` subtle archival page/filing brush (replaces whoosh spam).
4. `microfilm_advance` (word-trigger-locked): `-26.5 dBFS` delicate optical microfilm transport detent.
5. `ui_tactile_tick` / `relay_click`: `-27.0 dBFS` micro-switch accent on spoken numeric/citation triggers.
6. `tape_click`        (`[ARCHIVAL_SOUNDBITE]` boundaries): `-26.5 dBFS` magnetic-latch engage/disengage tick.
7. `midroll_riser`     (`midroll_hinge_after == True`): `1.8s` cosine-tapered tension swell ending cleanly
                       on the open-loop cut with zero tail bleed.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .schemas import FoleyCueEvent
from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain

_WORD_CLEAN_RE = re.compile(r"[^a-z0-9$%]+")


class FoleyAndRiserChoreographer:
    SAMPLE_RATE = 48000
    BUS_ROLE = "A5_Subtle_Foley"
    TACTILE_GAIN_MIN_DB = -28.0
    TACTILE_GAIN_MAX_DB = -24.0
    PRE_MIDROLL_SWELL_SEC = 1.8
    MIN_ACCENT_GAP_SEC = 4.2

    _EVIDENCE_TRIGGER_TOKENS = frozenset(
        {
            "filing",
            "filings",
            "sec",
            "edgar",
            "footnote",
            "ledger",
            "ledgers",
            "exhibit",
            "document",
            "documents",
            "page",
            "court",
            "audit",
            "memo",
            "contract",
            "billion",
            "million",
            "percent",
            "confirmed",
            "record",
            "records",
            "report",
            "balance",
            "disclosure",
            "subpoena",
            "deposition",
            "transcript",
        }
    )
    _TACTILE_CYCLE = ("paper_rustle", "microfilm_advance", "ui_tactile_tick", "relay_click")

    @classmethod
    def _extract_spoken_words(cls, word_timestamps: Optional[Sequence[Dict]]) -> List[Tuple[str, float, float]]:
        if not word_timestamps:
            return []
        parsed: List[Tuple[str, float, float]] = []
        for entry in word_timestamps:
            if not isinstance(entry, dict):
                continue
            raw_w = str(entry.get("word") or entry.get("text") or entry.get("token") or "").strip().lower()
            if not raw_w:
                continue
            st_raw = entry.get("start", entry.get("start_sec", entry.get("t0")))
            if st_raw is None:
                continue
            st = float(st_raw)
            en_raw = entry.get("end", entry.get("end_sec", entry.get("t1", st + 0.18)))
            en = max(st, float(en_raw))
            cleaned = _WORD_CLEAN_RE.sub("", raw_w)
            if cleaned:
                parsed.append((cleaned, st, en))
        parsed.sort(key=lambda x: x[1])
        return parsed

    @classmethod
    def plan_chapter_foley_cues(
        cls,
        chapter_index: int,
        chapter_duration_sec: float,
        soundbite_windows: List[Dict],
        midroll_hinge_after: bool = False,
        word_timestamps: Optional[List[Dict]] = None,
        trigger_terms: Optional[List[str]] = None,
        open_loop_cut_sec: Optional[float] = None,
    ) -> List[FoleyCueEvent]:
        """Plans restraint-first `A5_Subtle_Foley` tactile accents (`-24` to `-28 dBFS`, zero whoosh spam)."""
        num_cuts = max(6, math.ceil(chapter_duration_sec / 5.0))
        cut_dur = chapter_duration_sec / float(num_cuts)
        cues: List[FoleyCueEvent] = []
        spoken = cls._extract_spoken_words(word_timestamps)

        # Active soundbite ranges in this chapter (tactile body cues stay clear of archival voices)
        sb_ranges: List[Tuple[float, float]] = []
        for sb in soundbite_windows:
            if int(sb.get("chapter_index", -1)) == chapter_index:
                st = max(0.05, float(sb.get("soundbite_start_sec", 0.0)) - 0.04)
                en = min(chapter_duration_sec - 0.08, float(sb.get("soundbite_end_sec", 0.0)) + 0.02)
                sb_ranges.append((st, en))
                cues.append(FoleyCueEvent(round(st, 3), "tape_click", 0.024, -26.5))
                if en > st + 0.3:
                    cues.append(FoleyCueEvent(round(en, 3), "tape_click", 0.024, -26.5))

        # Pre-compute 1.8s cosine-tapered pre-midroll swell window ending cleanly on the open-loop cut
        swell_window: Optional[Tuple[float, float]] = None
        if midroll_hinge_after and chapter_duration_sec >= 4.0:
            r_dur = round(min(cls.PRE_MIDROLL_SWELL_SEC, chapter_duration_sec * 0.35), 3)
            if open_loop_cut_sec is not None:
                cut_sec = min(chapter_duration_sec, max(r_dur + 0.15, float(open_loop_cut_sec)))
            elif spoken:
                last_word_end = spoken[-1][2]
                cut_sec = min(chapter_duration_sec - 0.02, max(r_dur + 0.20, last_word_end))
            else:
                cut_sec = max(r_dur + 0.20, chapter_duration_sec - 0.04)
            r_start = round(max(0.40, cut_sec - r_dur), 3)
            actual_dur = round(max(0.25, cut_sec - r_start), 3)
            swell_window = (r_start - 0.15, cut_sec + 0.05)
            cues.append(FoleyCueEvent(r_start, "midroll_riser", actual_dur, -24.0))

        def _is_clear(ts: float) -> bool:
            if ts < 0.35 or ts > chapter_duration_sec - 0.45:
                return False
            if swell_window and swell_window[0] <= ts <= swell_window[1]:
                return False
            return not any((s0 - 0.12) <= ts <= (s1 + 0.12) for s0, s1 in sb_ranges)

        # Beat 1: Chapter head restrained tactile settle (-24.5 dBFS)
        b1_end = min(3.8, cut_dur)
        cues.append(FoleyCueEvent(0.02, "banner_sub_drop", 0.48, -24.5))

        # Custom trigger token set
        custom_tokens = set(cls._EVIDENCE_TRIGGER_TOKENS)
        for term in trigger_terms or []:
            for tok in _WORD_CLEAN_RE.sub(" ", str(term).lower()).split():
                if len(tok) >= 3:
                    custom_tokens.add(tok)

        trigger_hits: List[float] = []
        for tok, st, _en in spoken:
            is_match = (
                tok in custom_tokens
                or "$" in tok
                or "%" in tok
                or any(ch.isdigit() for ch in tok)
            )
            if is_match and _is_clear(st):
                trigger_hits.append(st)

        # Beat 2: Dossier tactile press (locked to first early spoken trigger when available)
        b2_start = round(b1_end, 3)
        early_hits = [t for t in trigger_hits if 1.2 <= t <= max(3.6, chapter_duration_sec * 0.38)]
        if early_hits:
            b2_start = round(early_hits[0], 3)
        if b2_start + 0.5 < chapter_duration_sec:
            cues.append(FoleyCueEvent(b2_start, "dossier_stamp", 0.26, -25.2))

        last_accent_t = max(0.5, b2_start)
        accent_idx = 0

        if trigger_hits:
            for hit_t in trigger_hits:
                if hit_t - last_accent_t < cls.MIN_ACCENT_GAP_SEC or not _is_clear(hit_t):
                    continue
                ctype = cls._TACTILE_CYCLE[accent_idx % len(cls._TACTILE_CYCLE)]
                dur_map = {
                    "paper_rustle": 0.18,
                    "microfilm_advance": 0.11,
                    "ui_tactile_tick": 0.045,
                    "relay_click": 0.055,
                }
                gain_map = {
                    "paper_rustle": -25.8,
                    "microfilm_advance": -26.4,
                    "ui_tactile_tick": -27.2,
                    "relay_click": -26.8,
                }
                cues.append(FoleyCueEvent(round(hit_t, 3), ctype, dur_map[ctype], gain_map[ctype]))
                last_accent_t = hit_t
                accent_idx += 1
        else:
            # Restraint-first sparse BeatPlanner tactile fallback (zero split_whoosh spam)
            curr = max(b2_start + cls.MIN_ACCENT_GAP_SEC, min(b2_start + cut_dur * 1.5, chapter_duration_sec * 0.35))
            while curr + 0.5 < chapter_duration_sec - 1.0:
                if _is_clear(curr) and (curr - last_accent_t) >= cls.MIN_ACCENT_GAP_SEC:
                    ctype = cls._TACTILE_CYCLE[accent_idx % len(cls._TACTILE_CYCLE)]
                    dur = 0.18 if ctype == "paper_rustle" else (0.11 if ctype == "microfilm_advance" else 0.05)
                    gain = -26.0 if ctype == "paper_rustle" else -27.0
                    cues.append(FoleyCueEvent(round(curr, 3), ctype, dur, gain))
                    last_accent_t = curr
                    accent_idx += 1
                curr += max(cut_dur, cls.MIN_ACCENT_GAP_SEC)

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

            clamped_db = float(min(cls.TACTILE_GAIN_MAX_DB, max(cls.TACTILE_GAIN_MIN_DB, float(cue.gain_db))))
            lin_gain = float(10.0 ** (clamped_db / 20.0)) * 32767.0
            tc = np.arange(n_c, dtype=np.float64) / float(sr)

            if cue.cue_type == "banner_sub_drop":
                # Restrained warm 44 Hz -> 28 Hz documentary settle + subtle archival paper fiber
                phase = 2.0 * math.pi * (28.0 * tc + (16.0 / 4.0) * (1.0 - np.exp(-4.0 * tc)))
                attack = 0.5 * (1.0 - np.cos(np.pi * np.minimum(1.0, tc / 0.016)))
                env = np.exp(-5.2 * tc) * attack
                sub = 0.82 * np.sin(phase) * env
                fiber = rng.normal(0.0, 0.14, size=n_c) * np.exp(-22.0 * tc) * attack
                raw_sig = np.column_stack([sub + fiber, sub + fiber * 0.90]).astype(np.float32)

            elif cue.cue_type == "dossier_stamp":
                attack = 0.5 * (1.0 - np.cos(np.pi * np.minimum(1.0, tc / 0.006)))
                thud = 0.72 * np.sin(2.0 * math.pi * 92.0 * tc) * np.exp(-18.0 * tc) * attack
                fiber = 0.28 * rng.normal(0.0, 1.0, size=n_c) * np.exp(-48.0 * tc) * attack
                raw_sig = np.column_stack([thud + fiber, thud + fiber * 0.92]).astype(np.float32)

            elif cue.cue_type in ("paper_rustle", "split_whoosh"):
                # Tactile parchment/filing brush (never a loud stereo whoosh)
                u = np.clip(tc / max(0.04, float(n_c) / float(sr)), 0.0, 1.0)
                env = 0.5 * (1.0 - np.cos(2.0 * math.pi * u))
                white = rng.normal(0.0, 1.0, size=n_c).astype(np.float32)
                lp_fast = np.convolve(white, np.ones(6, dtype=np.float32) / 6.0, mode="same")
                lp_slow = np.convolve(white, np.ones(28, dtype=np.float32) / 28.0, mode="same")
                textured = (lp_fast - lp_slow) * env.astype(np.float32)
                raw_sig = np.column_stack([textured, textured * np.float32(0.94)])

            elif cue.cue_type == "microfilm_advance":
                attack = 0.5 * (1.0 - np.cos(np.pi * np.minimum(1.0, tc / 0.003)))
                t2 = np.maximum(0.0, tc - 0.038)
                detent_1 = np.sin(2.0 * math.pi * 1420.0 * tc) * np.exp(-130.0 * tc) * attack
                detent_2 = 0.65 * np.sin(2.0 * math.pi * 2380.0 * t2) * np.exp(-150.0 * t2) * (tc >= 0.038)
                sig_m = (detent_1 + detent_2).astype(np.float32)
                raw_sig = np.column_stack([sig_m, sig_m * np.float32(0.96)])

            elif cue.cue_type in ("ui_tactile_tick", "relay_click", "tape_click"):
                attack = 0.5 * (1.0 - np.cos(np.pi * np.minimum(1.0, tc / 0.002)))
                click = (
                    0.65 * np.sin(2.0 * math.pi * 1760.0 * tc)
                    + 0.35 * np.sin(2.0 * math.pi * 640.0 * tc)
                ) * np.exp(-115.0 * tc) * attack
                c32 = click.astype(np.float32)
                raw_sig = np.column_stack([c32, c32])

            else:  # "midroll_riser": 1.8s cosine-tapered tension swell ending cleanly on open-loop cut
                dur_actual = max(1.0 / float(sr), float(n_c) / float(sr))
                u = np.clip(tc / dur_actual, 0.0, 1.0)
                swell_in = 0.5 * (1.0 - np.cos(math.pi * np.power(u, 1.35)))
                tail_n = max(8, min(int(round(0.065 * sr)), n_c // 5))
                taper = np.ones(n_c, dtype=np.float64)
                u_tail = np.linspace(0.0, 1.0, tail_n, dtype=np.float64)
                taper[-tail_n:] = 0.5 * (1.0 + np.cos(math.pi * u_tail))
                env = swell_in * taper

                f_low = 73.42 * (1.0 + 0.50 * u)
                f_fifth = 146.83 * (1.0 + 0.50 * u)
                ph_low = 2.0 * math.pi * np.cumsum(f_low, dtype=np.float64) / float(sr)
                ph_fifth = 2.0 * math.pi * np.cumsum(f_fifth, dtype=np.float64) / float(sr)
                riser_l = (0.68 * np.sin(ph_low) + 0.32 * np.sin(ph_fifth + 0.25)) * env
                riser_r = (0.68 * np.sin(ph_low + 0.30) + 0.32 * np.sin(ph_fifth)) * env
                raw_sig = np.column_stack([riser_l, riser_r]).astype(np.float32)
                raw_sig[-1] = 0.0

            # Taper final 2ms on non-riser cues to guarantee zero boundary click
            if cue.cue_type != "midroll_riser" and n_c > 32:
                declick_n = min(96, n_c // 4)
                declick = (0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, declick_n, dtype=np.float32))))[:, None]
                raw_sig[-declick_n:] *= declick

            raw_peak = max(1e-6, float(np.max(np.abs(raw_sig))))
            sig = (raw_sig / np.float32(raw_peak)) * np.float32(lin_gain)
            stem[st_idx : st_idx + n_c] += sig

        # Enforce restraint-first ceiling (-24.0 dBFS max peak, 0 clipped samples)
        max_lin_ceiling = float(10.0 ** (cls.TACTILE_GAIN_MAX_DB / 20.0)) * 32767.0
        stem_peak = float(np.max(np.abs(stem))) if len(stem) > 0 else 0.0
        if stem_peak > max_lin_ceiling:
            stem *= np.float32(max_lin_ceiling / stem_peak)

        pcm = np.round(stem).astype(np.int16)
        return VoiceProsodyAndVocalChain.write_stereo_48k_pcm(out_wav, pcm)
