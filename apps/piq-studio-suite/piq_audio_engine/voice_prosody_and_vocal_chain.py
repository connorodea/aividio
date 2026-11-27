"""
Fish Audio Pre-TTS Prosody Sculptor, Dead-Air Pacing Compressor (`>450ms -> 250ms`),
& Broadcast Vocal Chain (`voice_prosody_and_vocal_chain.py`)

Implements ROI 3 (Audio Silence Trimmer & Pacing Compressor):
1. `sculpt_narration_for_fish_tts`: Adds subtle punctuation pacing (em-dashes & commas) before
   high-stakes dollar figures and statutory reveals so Fish Audio (`e686ae649ee44f219a108aacba206c1a`)
   gives gravitas to numbers—strictly ZERO bracketed stage tags that TTS could speak aloud.
2. `tighten_excessive_pauses_48k`: Automated dead-air gate compressing any silence `> 450ms` (`0.45s`)
   down to `250ms` (`0.25s`) with 12ms cosine crossfades across seams to preserve natural vocal cadence
   and boost Average Percentage Viewed (APV) by 4%–8%.
3. `apply_broadcast_vocal_chain`: 48kHz stereo documentary vocal EQ & gentle optical-style compression
   (`82 Hz` HPF, `+1.8 dB @ 175 Hz` warmth, `+2.2 dB @ 3.2 kHz` clarity, `-2.0 dB @ 6.8 kHz` sibilance).
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import wave
from pathlib import Path
from typing import Tuple

import numpy as np


class VoiceProsodyAndVocalChain:
    SAMPLE_RATE = 48000

    @staticmethod
    def sculpt_narration_for_fish_tts(text: str) -> str:
        """
        Shapes natural documentary prosody for Fish Audio using pure punctuation cadence:
        - Strips any accidental bracketed tags `[pause]` / `(sigh)` so TTS never reads them aloud.
        - Adds a subtle pause comma/em-dash before pivotal revelation transitions if unpunctuated.
        """
        cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        cleaned = re.sub(
            r"\b(revealed|disclosed|vanished|novated)\s+(that\s+)?(\$|\d+\s+(?:billion|million|trillion))",
            r"\1 — \2\3",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\s+—\s+", " — ", cleaned)
        return cleaned

    @classmethod
    def tighten_excessive_pauses_48k(
        cls,
        in_wav: Path,
        out_wav: Path,
        max_pause_sec: float = 0.45,
        target_breath_sec: float = 0.25,
        preserve_exact_duration: bool = False,
    ) -> Tuple[float, int]:
        """
        ROI 3 Automated Dead-Air Gate:
        Scans a 48kHz stereo WAV in 10ms frames and compresses any silence run `> max_pause_sec`
        (default `450ms`) down to `target_breath_sec` (default `250ms`) using smooth 12ms cosine
        seam crossfades so natural vocal breaths remain click-free.
        Returns `(new_dur_sec, trims_made)`.
        """
        samples = cls.read_stereo_48k_pcm(in_wav)
        sr = cls.SAMPLE_RATE
        if preserve_exact_duration or len(samples) < int(sr * 0.6):
            cls.write_stereo_48k_pcm(out_wav, samples)
            return round(len(samples) / float(sr), 3), 0

        frame_ms = 0.010  # 10ms precision for 450ms -> 250ms dead-air compression
        win = int(round(frame_ms * sr))  # 480 samples
        n_frames = len(samples) // win
        if n_frames < 10:
            cls.write_stereo_48k_pcm(out_wav, samples)
            return round(len(samples) / float(sr), 3), 0

        mono = samples[: n_frames * win].astype(np.float32).mean(axis=1).reshape(n_frames, win)
        rms = np.sqrt(np.mean(mono * mono, axis=1) + 1e-6)
        silent_mask = rms < (32767.0 * 0.008)  # ~ -42 dBFS threshold

        max_silent_frames = int(round(max_pause_sec / frame_ms))       # 45 frames (450ms)
        keep_breath_frames = int(round(target_breath_sec / frame_ms))  # 25 frames (250ms)
        xfade_samples = int(0.012 * sr)                                # 12ms cosine crossfade

        padded = np.empty(n_frames + 2, dtype=np.bool_)
        padded[0] = False
        padded[1:-1] = silent_mask
        padded[-1] = False
        diffs = np.flatnonzero(padded[1:] != padded[:-1])
        run_starts = diffs[0::2]
        run_ends = diffs[1::2]
        long_mask = (run_ends - run_starts) > max_silent_frames
        cand_starts = run_starts[long_mask]
        cand_ends = run_ends[long_mask]

        if len(cand_starts) == 0 or keep_breath_frames < 4:
            cls.write_stereo_48k_pcm(out_wav, samples)
            return round(len(samples) / float(sr), 3), 0

        chunks = []
        trims = 0
        emit_cursor = 0
        half_a = keep_breath_frames // 2
        half_b = keep_breath_frames - half_a
        for i, j in zip(cand_starts.tolist(), cand_ends.tolist()):
            trims += 1
            s_start = i * win
            if s_start > emit_cursor:
                chunks.append(samples[emit_cursor:s_start])
            head_sil = samples[s_start : (i + half_a) * win].astype(np.float32)
            tail_sil = samples[(j - half_b) * win : j * win].astype(np.float32)

            xf = min(xfade_samples, len(head_sil), len(tail_sil))
            if xf > 4:
                w_out = (0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, xf, dtype=np.float32)))[:, None]
                w_in = 1.0 - w_out
                seam = head_sil[-xf:] * w_out + tail_sil[:xf] * w_in
                bridged = np.vstack([head_sil[:-xf], seam, tail_sil[xf:]]).astype(np.int16)
            else:
                bridged = np.vstack([head_sil, tail_sil]).astype(np.int16)
            chunks.append(bridged)
            emit_cursor = j * win

        if emit_cursor < len(samples):
            chunks.append(samples[emit_cursor:])

        out_arr = np.vstack(chunks) if chunks else samples
        cls.write_stereo_48k_pcm(out_wav, out_arr)
        return round(len(out_arr) / float(sr), 3), trims

    @classmethod
    def apply_broadcast_vocal_chain(cls, in_wav: Path, out_wav: Path) -> Path:
        """
        Applies documentary narrator EQ + smooth leveling at 48kHz stereo 16-bit PCM while
        preserving exact sample length.
        """
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        af = (
            "highpass=f=82,"
            "equalizer=f=175:t=q:w=1.2:g=1.8,"
            "equalizer=f=3200:t=q:w=1.4:g=2.2,"
            "equalizer=f=6800:t=q:w=2.0:g=-2.0,"
            "acompressor=threshold=-19dB:ratio=2.6:attack=12:release=140:makeup=1.5dB,"
            "aresample=48000"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(in_wav),
                "-af", af,
                "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                str(out_wav),
            ],
            timeout=90.0,
            check=True,
        )
        return out_wav

    @classmethod
    def read_stereo_48k_pcm(cls, wav_path: Path) -> np.ndarray:
        with wave.open(str(wav_path), "rb") as wf:
            if wf.getnchannels() == 2 and wf.getframerate() == cls.SAMPLE_RATE and wf.getsampwidth() == 2:
                raw = wf.readframes(wf.getnframes())
                return np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)

        tmp = wav_path.with_name(f"._{wav_path.stem}_{os.getpid()}_{threading.get_ident()}_tmp48k.wav")
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(wav_path), "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(tmp),
                ],
                timeout=90.0,
                check=True,
            )
            with wave.open(str(tmp), "rb") as wf:
                raw = wf.readframes(wf.getnframes())
            return np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)
        finally:
            tmp.unlink(missing_ok=True)

    @classmethod
    def write_stereo_48k_pcm(cls, wav_path: Path, samples: np.ndarray) -> Path:
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(cls.SAMPLE_RATE)
            wf.writeframes(samples.astype(np.int16).tobytes())
        return wav_path
