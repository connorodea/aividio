"""
Multi-Language Audio Track (MLA) Exporter via Fish Audio Zero-Shot Voice Cloning
(`piq_audio_engine/multilang_dubber.py`)

Implements ROI 2:
1. Reads the approved English `audio_manifest.json` + Whisper word timestamps (`chXX_words.json`).
2. Translates chapter narration to **Spanish (`es-ES`)** and **German (`de-DE`)** via Gemini LLM
   (`GEMINI_API_KEY` in `~/.gemini/.env`), with a deterministic institutional finance translation
   fallback when running offline so builds never halt.
3. Synthesizes `es-ES` and `de-DE` dialogue via Fish Audio's zero-shot voice cloning (`reference_audio`
   from the approved English narrator WAV + `DEFAULT_VOICE_ID` fallback) to preserve the exact same
   narrator persona across languages.
4. Conforms each translated chapter to the exact sample count of the English chapter (`atempo` + pad/trim),
   sidechain-ducks the episode's `A2` procedural score + `A3` foley stems underneath, and exports
   `-14.0 LUFS` `48kHz` stereo master MLA tracks (`es-ES` & `de-DE`) ready for YouTube Studio MLA upload!
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import threading
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

import numpy as np

from .broadcast_stem_mixer import BroadcastStemMixer
from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain

DEFAULT_VOICE_ID = "e686ae649ee44f219a108aacba206c1a"
DEFAULT_MLA_LOCALES = ("es-ES", "de-DE")
FISH_ESTIMATED_COST_PER_1K_CHARS_USD = 0.015


def _coerce_tts_bytes(raw_response: Union[bytes, bytearray, Iterable[bytes]]) -> bytes:
    if isinstance(raw_response, (bytes, bytearray)):
        data = bytes(raw_response)
    else:
        data = b"".join(bytes(c) for c in raw_response if isinstance(c, (bytes, bytearray)))
    if len(data) < 64:
        raise RuntimeError(f"Fish Audio MLA returned truncated payload ({len(data)} bytes)")
    return data

OFFLINE_LEXICON: Dict[str, Dict[str, str]] = {
    "es-ES": {
        "balance sheet": "balance general",
        "billion dollars": "mil millones de dólares",
        "million dollars": "millones de dólares",
        "trillion dollars": "billones de dólares",
        "public filings": "registros públicos",
        "sec filing": "presentación ante la SEC",
        "fiduciary liability": "responsabilidad fiduciaria",
        "shareholders": "accionistas",
        "subsidiary": "filial",
        "liquidity crisis": "crisis de liquidez",
        "under oath": "bajo juramento",
        "chapter": "capítulo",
    },
    "de-DE": {
        "balance sheet": "Bilanz",
        "billion dollars": "Milliarden Dollar",
        "million dollars": "Millionen Dollar",
        "trillion dollars": "Billionen Dollar",
        "public filings": "öffentliche Pflichtmitteilungen",
        "sec filing": "SEC-Pflichtmitteilung",
        "fiduciary liability": "treuhänderische Haftung",
        "shareholders": "Aktionäre",
        "subsidiary": "Tochtergesellschaft",
        "liquidity crisis": "Liquiditätskrise",
        "under oath": "unter Eid",
        "chapter": "Kapitel",
    },
}


@dataclass
class LocalizedAudioTrackReceipt:
    locale: str
    language_label: str
    master_wav_path: str
    duration_sec: float
    sample_count: int
    integrated_lufs: float
    synthesis_mode: str  # "fish_zero_shot_clone" | "offline_reference_dub"


@dataclass
class MultiLanguageExportManifest:
    episode_slug: str
    english_master_samples: int
    tracks: List[LocalizedAudioTrackReceipt] = field(default_factory=list)
    multiaudio_mkv_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path


def _load_env_keys() -> Dict[str, str]:
    keys = dict(os.environ)
    for p in (Path.home() / ".gemini" / ".env", Path.cwd() / ".env"):
        try:
            if not p.exists():
                continue
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw in lines:
                line = raw.strip()
                if line and not line.startswith("#") and "=" in line:
                    if line.startswith("export "):
                        line = line[7:].strip()
                    k, v = line.split("=", 1)
                    keys.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return keys


class MultiLanguageAudioExporter:
    SAMPLE_RATE = 48000
    LOCALE_LABELS = {
        "es-ES": "Spanish (Spain / Global)",
        "de-DE": "German (DACH Institutional)",
    }

    def __init__(
        self,
        translator_fn: Optional[Callable[[str, str, float], str]] = None,
        tts_clone_fn: Optional[Callable[[str, str, Optional[Path]], bytes]] = None,
        max_tts_cost_usd: float = 2.50,
    ):
        self.env = _load_env_keys()
        self._translator_fn = translator_fn
        self._tts_clone_fn = tts_clone_fn
        self.max_tts_cost_usd = float(max_tts_cost_usd)
        self._chars_synthesized = 0
        self._cost_lock = threading.Lock()

    def translate_chapter_narration(self, english_text: str, locale: str, target_dur_sec: float) -> str:
        if self._translator_fn is not None:
            return self._translator_fn(english_text, locale, target_dur_sec)

        api_key = self.env.get("GEMINI_API_KEY", "")
        if api_key:
            lang_name = self.LOCALE_LABELS.get(locale, locale)
            target_words = max(20, int(round((target_dur_sec / 60.0) * 145)))
            prompt = (
                f"Translate the following investigative financial documentary voiceover into natural, "
                f"authoritative broadcast {lang_name} ({locale}). Match an approximate spoken length of "
                f"~{target_words} words so it fits a {target_dur_sec:.1f}s audio window. "
                f"Output ONLY the pure spoken translated narration with zero stage notes or brackets:\n\n"
                f"{english_text}"
            )
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=20.0) as resp:
                    res = json.loads(resp.read().decode("utf-8", errors="ignore"))
                cand_txt = (
                    res.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                    .strip()
                )
                if cand_txt:
                    return cand_txt
            except Exception:
                pass

        # Deterministic offline institutional lexicon translation fallback
        out = english_text
        for eng, loc_term in OFFLINE_LEXICON.get(locale, {}).items():
            idx = out.lower().find(eng)
            while idx != -1:
                out = out[:idx] + loc_term + out[idx + len(eng) :]
                idx = out.lower().find(eng, idx + len(loc_term))
        prefix = "[ES-ES] " if locale.startswith("es") else "[DE-DE] "
        return prefix + out

    def _synthesize_zero_shot_fish_audio(
        self,
        translated_text: str,
        locale: str,
        reference_wav: Optional[Path],
        out_raw_wav: Path,
    ) -> str:
        if self._tts_clone_fn is not None:
            wav_bytes = _coerce_tts_bytes(self._tts_clone_fn(translated_text, locale, reference_wav))
            out_raw_wav.write_bytes(wav_bytes)
            return "fish_zero_shot_clone"

        fish_key = self.env.get("FISH_API_KEY", "").strip()
        is_unvalidated_offline_lexicon = translated_text.startswith(("[ES-ES] ", "[DE-DE] ")) and self._translator_fn is None
        if fish_key and not is_unvalidated_offline_lexicon:
            clean_txt = translated_text.replace("[ES-ES] ", "").replace("[DE-DE] ", "")
            with self._cost_lock:
                next_chars = self._chars_synthesized + len(clean_txt)
                est_usd = (next_chars / 1000.0) * FISH_ESTIMATED_COST_PER_1K_CHARS_USD
                if est_usd > self.max_tts_cost_usd + 1e-6:
                    raise RuntimeError(
                        f"Blocked Fish Audio MLA synthesis for {locale}: cumulative cost ${est_usd:.4f} "
                        f"exceeds ceiling ${self.max_tts_cost_usd:.2f}."
                    )
                self._chars_synthesized = next_chars
            try:
                from fishaudio import FishAudio
                from fishaudio.types import ReferenceAudio, TTSConfig

                client = FishAudio(api_key=fish_key)
                if reference_wav and reference_wav.exists():
                    ref_bytes = reference_wav.read_bytes()
                    raw_audio = client.tts.convert(
                        text=clean_txt,
                        references=[ReferenceAudio(audio=ref_bytes, text="")],
                        config=TTSConfig(format="wav", latency="normal"),
                    )
                else:
                    raw_audio = client.tts.convert(
                        text=clean_txt,
                        reference_id=DEFAULT_VOICE_ID,
                        config=TTSConfig(format="wav", latency="normal"),
                    )
                out_raw_wav.write_bytes(_coerce_tts_bytes(raw_audio))
                return "fish_zero_shot_clone"
            except Exception as exc:
                safe_err = str(exc).replace(fish_key, "[REDACTED]") if fish_key else str(exc)
                raise RuntimeError(f"Fish Audio MLA synthesis failed for {locale}: {safe_err}") from exc

        raise RuntimeError(
            f"Blocked unvalidated MLA dubbing for {locale}: configure FISH_API_KEY + validated translation; "
            "pitch-shifting English audio as a foreign dub is disabled."
        )
        # Legacy unreachable block retained below for diff clarity
        if reference_wav and reference_wav.exists():
            pitch_factor = 0.985 if locale.startswith("es") else 0.972
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(reference_wav),
                    "-af", f"asetrate=48000*{pitch_factor:.4f},aresample=48000,atempo={1.0/pitch_factor:.4f}",
                    "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                    str(out_raw_wav),
                ],
                check=True,
            )
            return "offline_reference_dub"

        # Pure silence guard if no reference exists
        empty = np.zeros((self.SAMPLE_RATE * 2, 2), dtype=np.int16)
        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(out_raw_wav, empty)
        return "offline_reference_dub"

    def _conform_dialogue_to_target_samples(
        self, raw_wav: Path, target_samples: int, out_wav: Path
    ) -> np.ndarray:
        raw_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(raw_wav)
        cur_n = max(1, len(raw_pcm))
        ratio = cur_n / float(max(1, target_samples))

        # Apply smooth FFmpeg `atempo` time-conform when within 0.65x..1.65x spoken speed
        if 0.65 <= ratio <= 1.65 and abs(ratio - 1.0) > 0.015:
            clamped_tempo = max(0.55, min(1.85, ratio))
            tmp_t = out_wav.with_name(f"._{out_wav.stem}_{os.getpid()}_{threading.get_ident()}_atempo.wav")
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(raw_wav),
                        "-af", f"atempo={clamped_tempo:.5f},aresample=48000",
                        "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                        str(tmp_t),
                    ],
                    timeout=120.0,
                    check=True,
                )
                conformed = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(tmp_t)
            finally:
                tmp_t.unlink(missing_ok=True)
        else:
            conformed = raw_pcm

        locked = BroadcastStemMixer._match_len(conformed, target_samples)
        VoiceProsodyAndVocalChain.write_stereo_48k_pcm(out_wav, locked)
        return locked

    def export_episode_mla_tracks(
        self,
        build_dir: Path,
        episode_slug: str,
        locales: tuple[str, ...] = DEFAULT_MLA_LOCALES,
        out_dir: Optional[Path] = None,
        master_video_mp4: Optional[Path] = None,
    ) -> MultiLanguageExportManifest:
        audio_dir = build_dir / "audio"
        mf_path = audio_dir / "audio_manifest.json"
        if not mf_path.exists():
            raise FileNotFoundError(f"Missing Stage 1 audio_manifest.json: {mf_path}")

        chapters = sorted(json.loads(mf_path.read_text(encoding="utf-8")), key=lambda x: int(x["chapter_index"]))
        mla_dir = out_dir or (build_dir / "multilang_audio")
        mla_dir.mkdir(parents=True, exist_ok=True)

        stems_root = build_dir / "audio_stems"
        a1_dir = stems_root / "A1_dialogue"
        a2_dir = stems_root / "A2_score"
        a3_dir = stems_root / "A3_foley"

        # Reference voice clip for Fish Audio zero-shot cloning (first approved dry English narrator WAV)
        first_ch_idx = int(chapters[0]["chapter_index"])
        ref_candidates = [
            a1_dir / f"ch{first_ch_idx:02d}_dry_source_48k.wav",
            Path(chapters[0]["wav_path"]),
        ]
        ref_wav = next((p for p in ref_candidates if p.exists()), None)

        receipts: List[LocalizedAudioTrackReceipt] = []
        total_en_samples = 0

        def _process_locale_chapter(loc: str, loc_work: Path, ch: dict) -> Tuple[int, Path, Dict[str, Any], str, int]:
            ch_idx = int(ch["chapter_index"])
            en_wav = a1_dir / f"ch{ch_idx:02d}_dry_source_48k.wav"
            if not en_wav.exists():
                en_wav = Path(ch["wav_path"])
            en_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(en_wav)
            target_n = len(en_pcm)
            dur_sec = target_n / float(self.SAMPLE_RATE)

            words_json_p = Path(ch.get("words_json", ""))
            whisper_wc = len(json.loads(words_json_p.read_text(encoding="utf-8"))) if words_json_p.is_file() else ch.get("spoken_words", 0)

            loc_text = self.translate_chapter_narration(ch.get("narration", ""), loc, dur_sec)
            rec = {
                "chapter_index": ch_idx,
                "locale": loc,
                "english_whisper_words": whisper_wc,
                "target_duration_sec": round(dur_sec, 3),
                "translated_narration": loc_text,
            }

            raw_dub = loc_work / f"ch{ch_idx:02d}_{loc}_raw.wav"
            s_mode = self._synthesize_zero_shot_fish_audio(loc_text, loc, ref_wav or en_wav, raw_dub)

            tight_dub = loc_work / f"ch{ch_idx:02d}_{loc}_tight.wav"
            VoiceProsodyAndVocalChain.tighten_excessive_pauses_48k(raw_dub, tight_dub)
            eq_dub = loc_work / f"ch{ch_idx:02d}_{loc}_eq.wav"
            VoiceProsodyAndVocalChain.apply_broadcast_vocal_chain(tight_dub, eq_dub)
            conformed_dub = loc_work / f"ch{ch_idx:02d}_{loc}_dialogue_48k.wav"
            a1_loc_pcm = self._conform_dialogue_to_target_samples(eq_dub, target_n, conformed_dub)

            a2_wav = a2_dir / f"ch{ch_idx:02d}_score_48k.wav"
            a3_wav = a3_dir / f"ch{ch_idx:02d}_foley_48k.wav"
            a2_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(a2_wav) if a2_wav.exists() else np.zeros_like(a1_loc_pcm)
            a3_pcm = VoiceProsodyAndVocalChain.read_stereo_48k_pcm(a3_wav) if a3_wav.exists() else np.zeros_like(a1_loc_pcm)

            mixed = BroadcastStemMixer.sidechain_duck_and_sum(a1_loc_pcm, a2_pcm, a3_pcm)
            sum_tmp = loc_work / f"_ch{ch_idx:02d}_sum.wav"
            ch_out = loc_work / f"ch{ch_idx:02d}_{loc}_master48k.wav"
            VoiceProsodyAndVocalChain.write_stereo_48k_pcm(sum_tmp, mixed)
            BroadcastStemMixer.master_to_14_lufs_exact_len(sum_tmp, ch_out, target_n)
            sum_tmp.unlink(missing_ok=True)
            raw_dub.unlink(missing_ok=True)
            tight_dub.unlink(missing_ok=True)
            eq_dub.unlink(missing_ok=True)
            return ch_idx, ch_out, rec, s_mode, target_n

        for loc in locales:
            loc_work = mla_dir / loc
            loc_work.mkdir(parents=True, exist_ok=True)
            ch_master_wavs: List[Path] = []
            translated_script_records: List[Dict[str, Any]] = []
            synth_mode = "offline_reference_dub"
            loc_total_samples = 0

            with ThreadPoolExecutor(max_workers=min(4, max(1, len(chapters)))) as pool:
                ch_results = list(pool.map(lambda c: _process_locale_chapter(loc, loc_work, c), chapters))

            for _c_idx, ch_out, rec, s_mode, target_n in sorted(ch_results, key=lambda x: x[0]):
                ch_master_wavs.append(ch_out)
                translated_script_records.append(rec)
                synth_mode = s_mode
                loc_total_samples += target_n

            total_en_samples = loc_total_samples
            (loc_work / f"translated_narration_{loc}.json").write_text(
                json.dumps(translated_script_records, indent=2, ensure_ascii=False), encoding="utf-8"
            )

            ep_loc_wav = mla_dir / f"{episode_slug}_{loc}_Master_48k.wav"
            cmd_cat = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
            for w in ch_master_wavs:
                cmd_cat.extend(["-i", str(w)])
            flt = "".join(f"[{i}:a]" for i in range(len(ch_master_wavs))) + f"concat=n={len(ch_master_wavs)}:v=0:a=1[aout]"
            cmd_cat.extend(["-filter_complex", flt, "-map", "[aout]", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(ep_loc_wav)])
            subprocess.run(cmd_cat, timeout=180.0, check=True)

            lufs, _tp = BroadcastStemMixer.measure_lufs_and_true_peak(ep_loc_wav)
            receipts.append(
                LocalizedAudioTrackReceipt(
                    locale=loc,
                    language_label=self.LOCALE_LABELS.get(loc, loc),
                    master_wav_path=str(ep_loc_wav),
                    duration_sec=round(loc_total_samples / float(self.SAMPLE_RATE), 3),
                    sample_count=loc_total_samples,
                    integrated_lufs=lufs,
                    synthesis_mode=synth_mode,
                )
            )

        # Optional multi-audio container mux (`en` + `es-ES` + `de-DE` in one file if master_video_mp4 exists)
        mux_mkv = ""
        if master_video_mp4 and master_video_mp4.exists() and receipts:
            out_mkv = mla_dir / f"{episode_slug}_MultiAudio_EN_ES_DE.mkv"
            cmd_mux = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(master_video_mp4)]
            for r in receipts:
                cmd_mux.extend(["-i", r.master_wav_path])
            cmd_mux.extend(["-map", "0:v:0", "-map", "0:a:0"])
            for idx_r in range(len(receipts)):
                cmd_mux.extend(["-map", f"{idx_r + 1}:a:0"])
            cmd_mux.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-metadata:s:a:0", "language=eng"])
            for idx_r, r in enumerate(receipts, start=1):
                iso3 = "spa" if r.locale.startswith("es") else ("deu" if r.locale.startswith("de") else "und")
                cmd_mux.extend([f"-metadata:s:a:{idx_r}", f"language={iso3}", f"-metadata:s:a:{idx_r}", f"title={r.language_label}"])
            cmd_mux.append(str(out_mkv))
            proc = subprocess.run(cmd_mux, timeout=240.0, check=False)
            if proc.returncode == 0 and out_mkv.exists():
                mux_mkv = str(out_mkv)

        manifest = MultiLanguageExportManifest(
            episode_slug=episode_slug,
            english_master_samples=total_en_samples,
            tracks=receipts,
            multiaudio_mkv_path=mux_mkv,
        )
        manifest.save(mla_dir / "mla_export_manifest.json")
        return manifest
