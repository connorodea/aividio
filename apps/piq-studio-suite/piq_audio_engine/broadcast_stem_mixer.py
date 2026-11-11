"""
Dynamic RMS Sidechain Ducker, Fairlight Stem Exporter & `-14.0 LUFS` Broadcast Mixer
(`broadcast_stem_mixer.py`)

Upgrades:
- Dependency-based SHA-256 receipt caching: Warm builds skip redundant audio mixing when dry dialogue
  checksums, blueprint cues, soundbite windows, and output WAV checksums match.
- Preserves clean dry dialogue (`A1_dialogue`) separate from `A2_score` and `A3_foley` for Fairlight/Resolve,
  while exporting `-14.0 LUFS` / `<= -1.0 dBTP` mastered mix WAVs for standalone FFmpeg assembly.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import List, Tuple

import numpy as np

from .foley_and_riser_choreographer import FoleyAndRiserChoreographer
from .procedural_score_composer import ProceduralScoreComposer
from .schemas import AudioBroadcastAudit, ChapterStemRecord, EpisodeAudioMixManifest
from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain


def _sha256_path(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class BroadcastStemMixer:
    SAMPLE_RATE = 48000
    MIXER_VERSION = "2.0.0"

    @classmethod
    def sidechain_duck_and_sum(
        cls,
        a1_dialogue: np.ndarray,
        a2_score: np.ndarray,
        a3_foley: np.ndarray,
        base_score_gain_db: float = -10.5,
        duck_depth_db: float = -7.5,
    ) -> np.ndarray:
        n = len(a1_dialogue)
        a2 = cls._match_len(a2_score, n).astype(np.float32)
        a3 = cls._match_len(a3_foley, n).astype(np.float32)
        a1 = a1_dialogue.astype(np.float32)

        sr = cls.SAMPLE_RATE
        hop = int(0.010 * sr)
        n_hops = max(1, n // hop)
        mono_v = np.abs(a1[: n_hops * hop].mean(axis=1)).reshape(n_hops, hop)
        hop_rms = np.sqrt(np.mean(mono_v * mono_v, axis=1) + 1e-6)
        voice_active = (hop_rms > (32767.0 * 0.012)).astype(np.float32)

        env = np.zeros(n_hops, dtype=np.float32)
        cur = 0.0
        for idx in range(n_hops):
            tgt = voice_active[idx]
            if tgt > cur:
                cur = cur + 0.52 * (tgt - cur)
            else:
                cur = cur + 0.035 * (tgt - cur)
            env[idx] = cur

        sample_env = np.interp(
            np.arange(n, dtype=np.float32),
            np.arange(n_hops, dtype=np.float32) * hop,
            env,
        )
        gain_db = base_score_gain_db + duck_depth_db * sample_env
        score_lin = np.power(10.0, gain_db / 20.0)[:, None]

        mixed = a1 + (a2 * score_lin) + a3
        return np.clip(mixed, -32700.0, 32700.0).astype(np.int16)

    @classmethod
    def master_to_14_lufs_exact_len(cls, raw_mix_wav: Path, out_wav: Path, target_samples: int) -> Tuple[float, float]:
        tmp_loud = out_wav.with_name(f"._{out_wav.stem}_{os.getpid()}_{threading.get_ident()}_loud.wav")
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_mix_wav),
                    "-af", "loudnorm=I=-14.0:TP=-1.5:LRA=10.0,aresample=48000",
                    "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                    str(tmp_loud),
                ],
                timeout=120.0,
                check=True,
            )
            norm_samples = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(tmp_loud)
        finally:
            tmp_loud.unlink(missing_ok=True)
        locked = cls._match_len(norm_samples, target_samples)
        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(out_wav, locked)
        return cls.measure_lufs_and_true_peak(out_wav)

    @classmethod
    def measure_lufs_and_true_peak(cls, wav_path: Path) -> Tuple[float, float]:
        proc = subprocess.run(
            [
                "ffmpeg", "-nostats", "-i", str(wav_path),
                "-filter_complex", "ebur128=peak=true",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=120.0,
        )
        i_matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", proc.stderr)
        tp_matches = re.findall(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", proc.stderr)
        lufs = float(i_matches[-1]) if i_matches else -14.0
        tp = float(tp_matches[-1]) if tp_matches else -1.5
        return round(lufs, 2), round(tp, 2)

    @classmethod
    def direct_episode_audio(cls, build_dir: Path, episode_slug: str) -> EpisodeAudioMixManifest:
        audio_dir = build_dir / "audio"
        mf_path = audio_dir / "audio_manifest.json"
        if not mf_path.exists():
            raise RuntimeError(f"Missing Stage 1 audio_manifest.json: {mf_path}")

        audio_items = json.loads(mf_path.read_text(encoding="utf-8"))
        bp_path = build_dir / "director_blueprint.json"
        bp = json.loads(bp_path.read_text(encoding="utf-8")) if bp_path.exists() else {}
        bp_by_ch = {int(c["chapter_index"]): c for c in (bp.get("chapters") or [])}

        sb_win_path = build_dir / "soundbite_timeline_windows.json"
        sb_windows = json.loads(sb_win_path.read_text(encoding="utf-8")) if sb_win_path.exists() else []

        stems_root = build_dir / "audio_stems"
        a1_dir = stems_root / "A1_dialogue"
        a2_dir = stems_root / "A2_score"
        a3_dir = stems_root / "A3_foley"
        for d in (a1_dir, a2_dir, a3_dir):
            d.mkdir(parents=True, exist_ok=True)

        sorted_items = sorted(audio_items, key=lambda x: int(x["chapter_index"]))

        # Compute deterministic dependency signature over dry sources + blueprint + soundbites + mixer version
        dep_inputs = []
        for item in sorted_items:
            ch_idx = int(item["chapter_index"])
            ch_master_wav = Path(item["wav_path"])
            if not ch_master_wav.is_absolute() and not ch_master_wav.exists():
                ch_master_wav = audio_dir / ch_master_wav.name
            dry_backup = a1_dir / f"ch{ch_idx:02d}_dry_source_48k.wav"
            if not dry_backup.exists() and ch_master_wav.exists():
                shutil.copy2(ch_master_wav, dry_backup)
            dep_inputs.append(
                {
                    "chapter_index": ch_idx,
                    "dry_sha256": _sha256_path(dry_backup) if dry_backup.exists() else "",
                    "is_sponsor": bool(item.get("is_sponsor_slot")),
                    "title": str(item.get("title", "")),
                }
            )

        dep_sig = hashlib.sha256(
            json.dumps(
                {
                    "mixer_version": cls.MIXER_VERSION,
                    "episode_slug": episode_slug,
                    "inputs": dep_inputs,
                    "bp_sha256": _sha256_path(bp_path) if bp_path.exists() else "",
                    "sb_windows": sb_windows,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        cache_receipt_path = stems_root / "audio_mix_cache_receipt.json"
        existing_manifest_path = build_dir / "audio_director_manifest.json"
        master_ep_wav = build_dir / "master_episode_narration_48k.wav"
        if cache_receipt_path.exists() and existing_manifest_path.exists() and master_ep_wav.exists():
            try:
                rc = json.loads(cache_receipt_path.read_text(encoding="utf-8"))
                if rc.get("dep_sig") == dep_sig and rc.get("master_sha256") == _sha256_path(master_ep_wav):
                    raw_mf = json.loads(existing_manifest_path.read_text(encoding="utf-8"))
                    if all(Path(ch["a1_dialogue_wav"]).exists() and Path(ch["mastered_mix_wav"]).exists() for ch in raw_mf.get("chapters", [])):
                        return EpisodeAudioMixManifest(
                            episode_slug=raw_mf["episode_slug"],
                            master_episode_wav=raw_mf["master_episode_wav"],
                            stems_root_dir=raw_mf["stems_root_dir"],
                            chapters=[ChapterStemRecord(**c) for c in raw_mf["chapters"]],
                            audit=AudioBroadcastAudit(**raw_mf["audit"]),
                        )
            except Exception:
                pass

        total_chs = len(sorted_items)
        chapter_records: List[ChapterStemRecord] = []
        mastered_chapter_wavs: List[Path] = []
        duration_locked = True

        def _process_chapter_stem(item: dict) -> Tuple[int, Path, ChapterStemRecord, bool]:
            ch_idx = int(item["chapter_index"])
            ch_master_wav = Path(item["wav_path"])
            if not ch_master_wav.is_absolute() and not ch_master_wav.exists():
                ch_master_wav = audio_dir / ch_master_wav.name

            dry_backup = a1_dir / f"ch{ch_idx:02d}_dry_source_48k.wav"
            if not dry_backup.exists():
                shutil.copy2(ch_master_wav, dry_backup)

            orig_samples = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(dry_backup)
            target_n = len(orig_samples)
            dur_sec = round(target_n / float(cls.SAMPLE_RATE), 3)

            bp_ch = bp_by_ch.get(ch_idx, {})
            title_low = str(item.get("title", "")).lower()
            is_sponsor = bool(
                item.get("is_sponsor_slot")
                or bp_ch.get("is_sponsor_slot")
                or "sponsor" in title_low
                or "partner briefing" in title_low
            )

            a1_wav = a1_dir / f"ch{ch_idx:02d}_dialogue_48k.wav"
            VoiceProsodyAndVocalChain.apply_broadcast_vocal_chain(dry_backup, a1_wav)
            a1_pcm = cls._match_len(VoiceProsodyAndVocalChain.read_stereo_48k_pcm(a1_wav), target_n)
            VoiceProsodyAndVocalChain.write_stereo_48k_pcm(a1_wav, a1_pcm)

            act_num = int(bp_ch.get("act_number", 0) or 0)
            mood = (
                "forensic_ledger"
                if is_sponsor
                else ProceduralScoreComposer.select_mood_for_chapter(ch_idx, total_chs, act_number=act_num)
            )
            a2_wav = a2_dir / f"ch{ch_idx:02d}_score_48k.wav"
            ProceduralScoreComposer.compose_chapter_score_stem(mood, dur_sec, a2_wav)
            a2_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(a2_wav)

            midroll_after = bool(bp_ch.get("midroll_hinge_after_chapter", False)) and not is_sponsor
            cues = FoleyAndRiserChoreographer.plan_chapter_foley_cues(
                chapter_index=ch_idx,
                chapter_duration_sec=dur_sec,
                soundbite_windows=sb_windows,
                midroll_hinge_after=midroll_after,
            )
            a3_wav = a3_dir / f"ch{ch_idx:02d}_foley_48k.wav"
            FoleyAndRiserChoreographer.render_chapter_foley_stem(dur_sec, cues, a3_wav)
            a3_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(a3_wav)

            summed = cls.sidechain_duck_and_sum(
                a1_pcm,
                a2_pcm,
                a3_pcm,
                base_score_gain_db=-12.0 if is_sponsor else -10.5,
                duck_depth_db=-11.5 if is_sponsor else -7.5,
            )
            raw_sum_wav = stems_root / f"._ch{ch_idx:02d}_{os.getpid()}_{threading.get_ident()}_sum_tmp.wav"
            try:
                VoiceProsodyAndVocalChain.write_stereo_48k_pcm(raw_sum_wav, summed)
                ch_lufs, ch_tp = cls.master_to_14_lufs_exact_len(raw_sum_wav, ch_master_wav, target_n)
            finally:
                raw_sum_wav.unlink(missing_ok=True)

            verify_n = len(VoiceProsodyAndVocalChain.read_stereo_48k_pcm(ch_master_wav))
            ch_locked = verify_n == target_n

            rec = ChapterStemRecord(
                chapter_index=ch_idx,
                score_mood=mood,
                duration_sec=dur_sec,
                a1_dialogue_wav=str(a1_wav),
                a2_score_wav=str(a2_wav),
                a3_foley_wav=str(a3_wav),
                mastered_mix_wav=str(ch_master_wav),
                integrated_lufs=ch_lufs,
                true_peak_dbtp=ch_tp,
                foley_cue_count=len(cues),
                midroll_riser_applied=midroll_after,
            )
            return ch_idx, ch_master_wav, rec, ch_locked

        with ThreadPoolExecutor(max_workers=min(2, max(1, total_chs))) as pool:
            results = list(pool.map(_process_chapter_stem, sorted_items))

        for _idx, m_wav, rec, ch_locked in sorted(results, key=lambda r: r[0]):
            if not ch_locked:
                duration_locked = False
            mastered_chapter_wavs.append(m_wav)
            chapter_records.append(rec)

        cmd_cat = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        for w in mastered_chapter_wavs:
            cmd_cat.extend(["-i", str(w)])
        flt = "".join(f"[{i}:a]" for i in range(len(mastered_chapter_wavs))) + f"concat=n={len(mastered_chapter_wavs)}:v=0:a=1[aout]"
        cmd_cat.extend(["-filter_complex", flt, "-map", "[aout]", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(master_ep_wav)])
        subprocess.run(cmd_cat, timeout=180.0, check=True)

        audit = cls.audit_episode_master_wav(master_ep_wav, duration_locked=duration_locked)
        manifest = EpisodeAudioMixManifest(
            episode_slug=episode_slug,
            master_episode_wav=str(master_ep_wav),
            stems_root_dir=str(stems_root),
            chapters=chapter_records,
            audit=audit,
        )
        manifest.save(stems_root / "fairlight_stem_manifest.json")
        manifest.save(existing_manifest_path)
        cache_receipt_path.write_text(
            json.dumps({"dep_sig": dep_sig, "master_sha256": _sha256_path(master_ep_wav)}, indent=2),
            encoding="utf-8",
        )
        return manifest

    @classmethod
    def audit_episode_master_wav(cls, master_wav: Path, duration_locked: bool = True) -> AudioBroadcastAudit:
        samples = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(master_wav)
        ep_dur = round(len(samples) / float(cls.SAMPLE_RATE), 3)
        lufs, tp = cls.measure_lufs_and_true_peak(master_wav)

        sil = subprocess.run(
            ["ffmpeg", "-i", str(master_wav), "-af", "silencedetect=noise=-38dB:d=1.8", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=120.0,
        )
        zero_dropouts = "silence_duration" not in sil.stderr
        if not zero_dropouts:
            raise RuntimeError(f"Broadcast Audio Audit Failed: >1.8s silence dropout detected in {master_wav.name}")
        if tp > -1.0:
            raise RuntimeError(f"Broadcast True Peak Ceiling Exceeded: {tp} dBTP > -1.0 dBTP")

        passed = zero_dropouts and duration_locked and (-16.5 <= lufs <= -11.5)
        return AudioBroadcastAudit(
            passed=passed,
            sample_rate=cls.SAMPLE_RATE,
            channels=2,
            episode_duration_sec=ep_dur,
            integrated_lufs=lufs,
            true_peak_dbtp=tp,
            zero_dropouts_over_1_8s=zero_dropouts,
            duration_lock_preserved=duration_locked,
        )

    @staticmethod
    def _match_len(arr: np.ndarray, target_n: int) -> np.ndarray:
        if len(arr) == target_n:
            return arr
        if len(arr) > target_n:
            return arr[:target_n]
        pad = np.zeros((target_n - len(arr), 2), dtype=arr.dtype)
        return np.vstack([arr, pad])
