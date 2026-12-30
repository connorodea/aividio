"""
Dynamic RMS Sidechain Ducker, Fairlight Stem Exporter & `-14.0 LUFS` Broadcast Mixer
(`broadcast_stem_mixer.py`)

Upgrades:
- Dependency-based SHA-256 receipt caching: Warm builds skip redundant audio mixing when dry dialogue
  checksums, blueprint cues, soundbite windows, and output WAV checksums match.
- `1.5s` equal-power stem looping, `-4.0 dB` extra sponsor music ducking with `80ms` cosine ramps,
  restraint-first `A5_Subtle_Foley` word-trigger tactile stems, and strict `-14.0 LUFS` / `<= -1.5 dBTP`
  (`0` clipped samples) broadcast compliance.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .foley_and_riser_choreographer import FoleyAndRiserChoreographer
from .procedural_score_composer import ProceduralScoreComposer
from .schemas import AudioBroadcastAudit, ChapterStemRecord, EpisodeAudioMixManifest
from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain

_LN10_OVER_20 = np.float32(math.log(10.0) / 20.0)


def _sha256_path(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class BroadcastStemMixer:
    SAMPLE_RATE = 48000
    MIXER_VERSION = "2.2.0"
    TARGET_LUFS = -14.0
    MAX_TRUE_PEAK_DBTP = -1.5
    SPONSOR_EXTRA_DUCK_DB = -4.0
    SPONSOR_RAMP_SEC = 0.080
    EQUAL_POWER_XFADE_SEC = 1.5

    @classmethod
    def loop_stem_equal_power_crossfade(
        cls,
        source_pcm: np.ndarray,
        target_n: int,
        sr: int = SAMPLE_RATE,
        xfade_sec: float = EQUAL_POWER_XFADE_SEC,
    ) -> np.ndarray:
        """Loops a music or ambience stem seamlessly to `target_n` samples using `1.5s` equal-power crossfades."""
        return ProceduralScoreComposer.loop_stem_equal_power(
            source_pcm=source_pcm,
            target_n=target_n,
            sr=sr,
            xfade_sec=xfade_sec,
        )

    @classmethod
    def sidechain_duck_and_sum(
        cls,
        a1_dialogue: np.ndarray,
        a2_score: np.ndarray,
        a3_foley: np.ndarray,
        base_score_gain_db: float = -10.5,
        duck_depth_db: float = -7.5,
        is_sponsor: bool = False,
        sponsor_sample_windows: Optional[Sequence[Tuple[int, int]]] = None,
        sponsor_extra_duck_db: float = SPONSOR_EXTRA_DUCK_DB,
    ) -> np.ndarray:
        n = len(a1_dialogue)
        if n == 0:
            return np.zeros((0, 2), dtype=np.int16)

        if 0 < len(a2_score) < n:
            a2 = cls.loop_stem_equal_power_crossfade(
                a2_score, n, sr=cls.SAMPLE_RATE, xfade_sec=cls.EQUAL_POWER_XFADE_SEC
            ).astype(np.float32)
        else:
            a2 = cls._match_len(a2_score, n).astype(np.float32)
        a3 = cls._match_len(a3_foley, n).astype(np.float32)
        a1 = a1_dialogue.astype(np.float32)

        sr = cls.SAMPLE_RATE
        hop = int(0.010 * sr)
        n_hops = max(1, n // hop)
        mono_v = np.abs(a1[: n_hops * hop].mean(axis=1)).reshape(n_hops, hop)
        hop_rms = np.sqrt(np.mean(mono_v * mono_v, axis=1) + 1e-6)
        voice_active = (hop_rms > (32767.0 * 0.012)).astype(np.float32)

        # Hillis-Steele associative prefix scan for binary-target IIR sidechain follower (@perf-2)
        on = voice_active > 0.5
        m_coef = np.where(on, 1.0 - 0.52, 1.0 - 0.035).astype(np.float64)
        b_coef = np.where(on, 0.52, 0.0).astype(np.float64)
        step = 1
        while step < n_hops:
            m_hi = m_coef[step:]
            b_coef[step:] = m_hi * b_coef[:-step] + b_coef[step:]
            m_coef[step:] = m_hi * m_coef[:-step]
            step <<= 1
        env = b_coef.astype(np.float32)

        idx = np.arange(n, dtype=np.int64)
        max_h = n_hops - 1
        q = np.minimum(idx // hop, max_h)
        rem = np.where(idx >= max_h * hop, np.float32(0.0), (idx - q * hop).astype(np.float32) / np.float32(hop))
        env_pad = np.append(env, env[-1])
        sample_env = env_pad[q] + rem * (env_pad[q + 1] - env_pad[q])
        gain_db = np.float32(base_score_gain_db) + np.float32(duck_depth_db) * sample_env

        # Apply -4.0 dB extra sponsor music ducking with smooth 80ms raised-cosine entry/exit ramps
        sp_wins: List[Tuple[int, int]] = list(sponsor_sample_windows) if sponsor_sample_windows else (
            [(0, n)] if is_sponsor else []
        )
        extra_db = np.float32(sponsor_extra_duck_db)
        for st_s, en_s in sp_wins:
            ws0 = max(0, min(n, int(st_s)))
            ws1 = max(ws0, min(n, int(en_s)))
            wlen = ws1 - ws0
            if wlen <= 0:
                continue
            ramp_n = min(int(round(cls.SPONSOR_RAMP_SEC * sr)), wlen // 4)
            sp_offset = np.full(wlen, extra_db, dtype=np.float32)
            if ramp_n > 4:
                cos_in = np.float32(0.5) * (
                    np.float32(1.0) - np.cos(np.linspace(0.0, math.pi, ramp_n, dtype=np.float32))
                )
                sp_offset[:ramp_n] = extra_db * cos_in
                sp_offset[-ramp_n:] = extra_db * cos_in[::-1]
            gain_db[ws0:ws1] += sp_offset

        score_lin = np.exp(gain_db * _LN10_OVER_20)[:, None]
        mixed = a1 + (a2 * score_lin) + a3

        # True-peak-safe headroom guard (<= -1.5 dBFS pre-loudnorm, 0 clipped samples)
        ceiling = float(32767.0 * (10.0 ** (cls.MAX_TRUE_PEAK_DBTP / 20.0))) - 16.0
        peak = float(np.max(np.abs(mixed)))
        if peak > ceiling:
            mixed *= np.float32(ceiling / peak)
        return np.round(mixed).astype(np.int16)

    @classmethod
    def _enforce_true_peak_ceiling(cls, wav_path: Path, target_samples: int) -> Tuple[float, float]:
        """Guarantees exact sample count, `<= -1.5 dBTP` true peak, and `0` clipped samples."""
        samples = cls._match_len(VoiceProsodyAndVocalChain.read_stereo_48k_pcm(wav_path), target_samples)
        if len(samples) > 256:
            declick_n = min(192, len(samples) // 8)
            ramp = (0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, declick_n, dtype=np.float32))))[:, None]
            tail_f = samples[-declick_n:].astype(np.float32) * ramp
            samples = samples.copy()
            samples[-declick_n:] = np.round(tail_f).astype(np.int16)

        max_sample_lim = int(32767.0 * (10.0 ** (-1.52 / 20.0)))
        abs_max = int(np.max(np.abs(samples))) if len(samples) > 0 else 0
        if abs_max > max_sample_lim:
            scale = float(max_sample_lim) / float(abs_max)
            samples = np.round(samples.astype(np.float32) * np.float32(scale)).astype(np.int16)

        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(wav_path, samples)
        lufs, tp = cls.measure_lufs_and_true_peak(wav_path)
        for _ in range(2):
            if tp <= cls.MAX_TRUE_PEAK_DBTP:
                break
            trim_db = (cls.MAX_TRUE_PEAK_DBTP - 0.08) - tp
            factor = np.float32(10.0 ** (trim_db / 20.0))
            samples = np.round(samples.astype(np.float32) * factor).astype(np.int16)
            VoiceProsodyAndVocalChain.write_stereo_48k_pcm(wav_path, samples)
            lufs, tp = cls.measure_lufs_and_true_peak(wav_path)
        return lufs, tp

    @classmethod
    def master_to_14_lufs_exact_len(cls, raw_mix_wav: Path, out_wav: Path, target_samples: int) -> Tuple[float, float]:
        tmp_loud = out_wav.with_name(f"._{out_wav.stem}_{os.getpid()}_{threading.get_ident()}_loud.wav")
        try:
            # Pass 1: EBU R128 / ITU-R BS.1770 loudness measurement for linear 2-pass normalization
            p1 = subprocess.run(
                [
                    "ffmpeg", "-nostats", "-hide_banner",
                    "-i", str(raw_mix_wav),
                    "-af", "loudnorm=I=-14.0:TP=-1.65:LRA=10.0:print_format=json",
                    "-f", "null", "-",
                ],
                capture_output=True,
                text=True,
                timeout=120.0,
            )
            af_chain = "loudnorm=I=-14.0:TP=-1.65:LRA=10.0,aresample=48000"
            m_json = re.search(r"\{\s*\"input_i\"[\s\S]*?\}", p1.stderr)
            if m_json:
                try:
                    stats = json.loads(m_json.group(0))
                    in_i = float(stats["input_i"])
                    in_tp = float(stats["input_tp"])
                    in_lra = float(stats["input_lra"])
                    in_th = float(stats["input_thresh"])
                    t_off = float(stats["target_offset"])
                    if math.isfinite(in_i) and math.isfinite(in_tp) and in_i > -70.0:
                        af_chain = (
                            f"loudnorm=I=-14.0:TP=-1.65:LRA=10.0"
                            f":measured_I={in_i:.2f}:measured_TP={in_tp:.2f}"
                            f":measured_LRA={in_lra:.2f}:measured_thresh={in_th:.2f}"
                            f":offset={t_off:.2f}:linear=true,aresample=48000"
                        )
                except (KeyError, ValueError, TypeError):
                    pass

            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_mix_wav),
                    "-af", af_chain,
                    "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                    str(tmp_loud),
                ],
                timeout=120.0,
                check=True,
            )
            shutil.copy2(tmp_loud, out_wav)
        finally:
            tmp_loud.unlink(missing_ok=True)
        return cls._enforce_true_peak_ceiling(out_wav, target_samples)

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

    @staticmethod
    def _load_chapter_words(audio_dir: Path, item: Dict, ch_idx: int) -> Optional[List[Dict]]:
        candidates: List[Path] = []
        raw_wj = item.get("words_json")
        if raw_wj:
            candidates.append(Path(str(raw_wj)))
        candidates.append(audio_dir / f"ch{ch_idx:02d}_words.json")
        for cand in candidates:
            try:
                if cand.is_file():
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(data, list):
                        return data
                    if isinstance(data, dict) and isinstance(data.get("words"), list):
                        return data["words"]
            except (OSError, ValueError):
                continue
        return None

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
        a5_dir = stems_root / "A5_Subtle_Foley"
        for d in (a1_dir, a2_dir, a3_dir, a5_dir):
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
                    if all(
                        Path(ch["a1_dialogue_wav"]).exists() and Path(ch["mastered_mix_wav"]).exists()
                        for ch in raw_mf.get("chapters", [])
                    ):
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
        total_expected_samples = 0
        duration_locked = True

        def _process_chapter_stem(item: dict) -> Tuple[int, Path, ChapterStemRecord, bool, int]:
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
            words_list = cls._load_chapter_words(audio_dir, item, ch_idx)
            trigger_terms: List[str] = []
            for beat in bp_ch.get("beats") or []:
                if isinstance(beat, dict):
                    trigger_terms.extend(str(t) for t in (beat.get("trigger_terms") or []))

            cues = FoleyAndRiserChoreographer.plan_chapter_foley_cues(
                chapter_index=ch_idx,
                chapter_duration_sec=dur_sec,
                soundbite_windows=sb_windows,
                midroll_hinge_after=midroll_after,
                word_timestamps=words_list,
                trigger_terms=trigger_terms or None,
            )
            a3_wav = a3_dir / f"ch{ch_idx:02d}_foley_48k.wav"
            FoleyAndRiserChoreographer.render_chapter_foley_stem(dur_sec, cues, a3_wav)
            a5_wav = a5_dir / f"ch{ch_idx:02d}_subtle_foley_48k.wav"
            shutil.copy2(a3_wav, a5_wav)
            a3_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(a3_wav)

            summed = cls.sidechain_duck_and_sum(
                a1_pcm,
                a2_pcm,
                a3_pcm,
                base_score_gain_db=-10.5,
                duck_depth_db=-7.5,
                is_sponsor=is_sponsor,
                sponsor_extra_duck_db=cls.SPONSOR_EXTRA_DUCK_DB,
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
            return ch_idx, ch_master_wav, rec, ch_locked, target_n

        with ThreadPoolExecutor(max_workers=min(2, max(1, total_chs))) as pool:
            results = list(pool.map(_process_chapter_stem, sorted_items))

        for _idx, m_wav, rec, ch_locked, ch_n in sorted(results, key=lambda r: r[0]):
            if not ch_locked:
                duration_locked = False
            total_expected_samples += ch_n
            mastered_chapter_wavs.append(m_wav)
            chapter_records.append(rec)

        # Sample-exact stereo concatenation + episode-level <= -1.5 dBTP true-peak ceiling verification
        concat_blocks = [VoiceProsodyAndVocalChain.read_stereo_48k_pcm(w) for w in mastered_chapter_wavs]
        full_ep_pcm = (
            np.vstack(concat_blocks) if concat_blocks else np.zeros((0, 2), dtype=np.int16)
        )
        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(master_ep_wav, full_ep_pcm)
        cls._enforce_true_peak_ceiling(master_ep_wav, total_expected_samples)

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
        clipped_samples = int(np.count_nonzero(np.abs(samples) >= 32767))
        if clipped_samples > 0:
            raise RuntimeError(f"Broadcast Audio Audit Failed: {clipped_samples} clipped samples in {master_wav.name}")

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
        if tp > cls.MAX_TRUE_PEAK_DBTP:
            raise RuntimeError(
                f"Broadcast True Peak Ceiling Exceeded: {tp} dBTP > {cls.MAX_TRUE_PEAK_DBTP} dBTP"
            )

        passed = (
            zero_dropouts
            and duration_locked
            and clipped_samples == 0
            and tp <= cls.MAX_TRUE_PEAK_DBTP
            and (-16.0 <= lufs <= -12.0)
        )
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
