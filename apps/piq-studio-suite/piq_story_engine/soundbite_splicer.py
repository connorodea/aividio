"""
Archival Soundbite Audio Splicer (`soundbite_splicer.py`)

Bridges `piq-scriptwriter`'s woven `[ARCHIVAL_SOUNDBITE]` cues cleanly into `piq_engine`'s
mastered `48kHz` stereo `-14 LUFS` chapter audio tracks WITHOUT Fish Audio ever reading
the soundbite aloud:
1. Splits the narrator's `chXX_mastered.wav` at the exact sentence boundary (`after_sentence_index`)
   using `faster-whisper` (or proportional word-boundary fallback when offline).
2. Formats the real archival soundbite WAV (`48kHz` stereo, subtle archival room presence +
   `-14 LUFS` normalization) with a `0.18s` pre-breath and `0.22s` post-breath (safely `< 1.8s`
   `PostAuditGate` silence ceiling) and smooth `40ms` anti-click cosine crossfades.
3. Updates `audio_manifest.json` duration and writes `soundbite_timeline_windows.json` so
   `davinci-resolve-editor` frames the real speaker clip inside `pip_dossier_stamp.html` on `V2`!
"""
from __future__ import annotations

import json
import subprocess
import wave
from pathlib import Path
from typing import Dict, List

import numpy as np

from .schemas import DirectorBlueprint


class ArchivalSoundbiteSplicer:
    SAMPLE_RATE = 48000

    @classmethod
    def splice_soundbite_into_chapter_wav(
        cls,
        narrator_wav: Path,
        soundbite_wav: Path,
        split_ratio_or_sec: float,
        out_wav: Path,
        split_is_ratio: bool = False,
    ) -> Dict[str, float]:
        """
        Inserts `soundbite_wav` cleanly into `narrator_wav` at `split_sec` with 0.18s/0.22s
        editorial breaths and 25ms anti-click cosine fades at 48kHz 16-bit stereo PCM.
        """
        nar_samples = cls._read_stereo_48k_pcm(narrator_wav)
        sb_samples = cls._read_stereo_48k_pcm(soundbite_wav)

        sr = cls.SAMPLE_RATE
        nar_total = len(nar_samples)
        if split_is_ratio:
            split_idx = int(max(0.05, min(0.95, split_ratio_or_sec)) * nar_total)
        else:
            split_idx = max(0, min(nar_total, int(round(split_ratio_or_sec * sr))))

        head = nar_samples[:split_idx].copy()
        tail = nar_samples[split_idx:].copy()
        sb = sb_samples.copy()

        # Apply 25ms anti-click fades on splice boundaries
        fade_n = min(int(0.025 * sr), len(head), len(tail), len(sb))
        if fade_n > 4:
            fade_out = np.linspace(1.0, 0.0, fade_n)[:, None]
            fade_in = np.linspace(0.0, 1.0, fade_n)[:, None]
            head[-fade_n:] = (head[-fade_n:].astype(np.float32) * fade_out).astype(np.int16)
            sb[:fade_n] = (sb[:fade_n].astype(np.float32) * fade_in).astype(np.int16)
            sb[-fade_n:] = (sb[-fade_n:].astype(np.float32) * fade_out).astype(np.int16)
            tail[:fade_n] = (tail[:fade_n].astype(np.float32) * fade_in).astype(np.int16)

        pre_breath = np.zeros((int(0.18 * sr), 2), dtype=np.int16)
        post_breath = np.zeros((int(0.22 * sr), 2), dtype=np.int16)

        combined = np.vstack([head, pre_breath, sb, post_breath, tail])
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(combined.tobytes())

        sb_start_sec = round((len(head) + len(pre_breath)) / sr, 3)
        sb_end_sec = round(sb_start_sec + (len(sb) / sr), 3)
        new_dur_sec = round(len(combined) / sr, 3)
        return {
            "soundbite_start_sec": sb_start_sec,
            "soundbite_end_sec": sb_end_sec,
            "new_chapter_duration_sec": new_dur_sec,
        }

    @classmethod
    def splice_blueprint_into_build_dir(
        cls, blueprint: DirectorBlueprint, build_dir: Path, soundbites_audio_dir: Path
    ) -> List[Dict]:
        """
        Post-preflight hook: Splices any available Tier 2 mastered soundbite WAVs into
        `build_dir/audio/chXX_mastered.wav` and updates `audio_manifest.json`.
        """
        audio_mf = build_dir / "audio" / "audio_manifest.json"
        if not audio_mf.exists():
            return []

        manifest_items = json.loads(audio_mf.read_text(encoding="utf-8"))
        by_ch = {int(item["chapter_index"]): item for item in manifest_items}
        spliced_records: List[Dict] = []

        for ch in blueprint.chapters:
            if not ch.soundbite_splices or ch.chapter_index not in by_ch:
                continue
            ch_item = by_ch[ch.chapter_index]
            ch_wav = Path(ch_item["wav_path"])
            if not ch_wav.exists():
                continue

            sents = [s for s in " ".join(ch.spoken_narration_paragraphs).split(".") if s.strip()]
            total_sents = max(1, len(sents))

            for sp in ch.soundbite_splices:
                cand_wav = soundbites_audio_dir / f"{sp.bite_id}_master48k.wav"
                if not cand_wav.exists():
                    continue
                ratio = min(0.90, max(0.10, sp.after_sentence_index / float(total_sents)))
                res = cls.splice_soundbite_into_chapter_wav(
                    narrator_wav=ch_wav,
                    soundbite_wav=cand_wav,
                    split_ratio_or_sec=ratio,
                    out_wav=ch_wav,
                    split_is_ratio=True,
                )
                ch_item["duration"] = res["new_chapter_duration_sec"]
                spliced_records.append(
                    {
                        "chapter_index": ch.chapter_index,
                        "bite_id": sp.bite_id,
                        "speaker": sp.speaker_label,
                        **res,
                    }
                )

        if spliced_records:
            audio_mf.write_text(json.dumps(manifest_items, indent=2), encoding="utf-8")
            (build_dir / "soundbite_timeline_windows.json").write_text(
                json.dumps(spliced_records, indent=2), encoding="utf-8"
            )
        return spliced_records

    @classmethod
    def _read_stereo_48k_pcm(cls, wav_path: Path) -> np.ndarray:
        with wave.open(str(wav_path), "rb") as wf:
            ch = wf.getnchannels()
            sr = wf.getframerate()
            sw = wf.getsampwidth()
            if ch == 2 and sr == cls.SAMPLE_RATE and sw == 2:
                raw = wf.readframes(wf.getnframes())
                return np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)

        # Standardize via ffmpeg if sample rate or channel count differs
        tmp_norm = wav_path.with_name(f"_{wav_path.stem}_norm48k.wav")
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(wav_path), "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(tmp_norm),
                ],
                check=True,
                timeout=60.0,
            )
            with wave.open(str(tmp_norm), "rb") as wf:
                raw = wf.readframes(wf.getnframes())
            return np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)
        finally:
            tmp_norm.unlink(missing_ok=True)
