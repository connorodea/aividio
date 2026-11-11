"""
PIQ Audio Gate (v2 — Parallel Whisper Alignment, B-Roll Prefetch, & >450ms Silence Compressor)

Enforces:
1. Strict .docx narration parsing (stops at PICTURE / B-ROLL headers) + ROI 1 `sponsor_read` detection.
2. SHA-256 disk caching ($0 re-run cost).
3. ROI 3 Automated Dead-Air Gate (`> 450ms -> 250ms` silence compression) prior to loudness mastering.
4. Upgrade 4 Concurrent Execution (`concurrent.futures.ThreadPoolExecutor`):
   - As soon as Chapter N's TTS audio finishes, launches its Whisper word-timestamp alignment AND
     its Internet Archive / C-SPAN video B-roll prefetching in parallel background threads while
     Chapter N+1's TTS synthesizes!
   - Reuses aligned Whisper segments to write the standalone `.srt` in `<0.01s` (zero duplicate Whisper pass).
5. 48kHz stereo PCM loudnorm -14 LUFS mastering and filter-complex concat.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from docx import Document

DEFAULT_VOICE_ID = "e686ae649ee44f219a108aacba206c1a"


def re_chap_header(txt: str) -> bool:
    return bool(re.match(r"^\d{2}\s*/\s*", txt))


def parse_docx_chapters(docx_path: Path) -> list[dict]:
    """Unified wrapper delegating to studio_core.schemas.parse_docx_unified."""
    from studio_core.schemas import parse_docx_unified
    return parse_docx_unified(docx_path)


def _legacy_parse_docx_chapters_unused(docx_path: Path) -> list[dict]:
    doc = Document(str(docx_path))
    chapters = []
    current_chapter = None
    collecting_narration = False

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue

        lower = txt.lower()
        if lower.startswith("chapter ") or lower.startswith("scene ") or re_chap_header(txt):
            if current_chapter and current_chapter["narration_lines"]:
                chapters.append(current_chapter)
            current_chapter = {
                "chapter_index": len(chapters) + 1,
                "title": txt,
                "narration_lines": [],
                "broll_notes": [],
            }
            collecting_narration = True
            continue

        if any(h in lower for h in ["picture / b-roll", "picture/b-roll", "b-roll:", "visual:", "on-screen text", "visual notes"]):
            collecting_narration = False
            if current_chapter:
                current_chapter["broll_notes"].append(txt)
            continue

        if current_chapter:
            if collecting_narration:
                current_chapter["narration_lines"].append(txt)
            else:
                current_chapter["broll_notes"].append(txt)

    if current_chapter and current_chapter["narration_lines"]:
        chapters.append(current_chapter)

    result = []
    for c in chapters:
        full_text = " ".join(c["narration_lines"]).strip()
        text_hash = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
        broll_joined = " ".join(c["broll_notes"])
        title_low = c["title"].lower()
        is_sponsor = (
            "sponsor" in title_low
            or "partner briefing" in title_low
            or "[sponsor_slot]" in broll_joined.lower()
        )
        result.append(
            {
                "chapter_index": c["chapter_index"],
                "title": c["title"],
                "narration": full_text,
                "word_count": len(full_text.split()),
                "sha256": text_hash,
                "broll_notes": broll_joined,
                "is_sponsor_slot": is_sponsor,
            }
        )
    return result


_AUDIO_GATE_WHISPER_CACHE: Dict[str, Any] = {}
_AUDIO_GATE_WHISPER_LOCK = __import__("threading").Lock()


class AudioGate:
    def __init__(
        self,
        whisper_size: str = "base.en",
        whisper_model: Any = None,
        tts_fn: Optional[Callable[[str], bytes]] = None,
        broll_prefetch_fn: Optional[Callable[[dict, Path], List[str]]] = None,
    ):
        self._tts_fn = tts_fn
        self._broll_prefetch_fn = broll_prefetch_fn
        if whisper_model is not None:
            self.model = whisper_model
        else:
            with _AUDIO_GATE_WHISPER_LOCK:
                if whisper_size not in _AUDIO_GATE_WHISPER_CACHE:
                    from faster_whisper import WhisperModel

                    try:
                        _AUDIO_GATE_WHISPER_CACHE[whisper_size] = WhisperModel(
                            whisper_size, device="cpu", compute_type="int8", cpu_threads=4, num_workers=2, local_files_only=True
                        )
                    except Exception:
                        _AUDIO_GATE_WHISPER_CACHE[whisper_size] = WhisperModel(
                            whisper_size, device="cpu", compute_type="int8", cpu_threads=4, num_workers=2
                        )
                self.model = _AUDIO_GATE_WHISPER_CACHE[whisper_size]

    @staticmethod
    def _load_fish_api_key() -> str:
        for ef in [Path.home() / ".gemini" / ".env", Path.home() / ".zshrc", Path.cwd() / ".env"]:
            try:
                if not ef.exists():
                    continue
                lines = ef.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for line in lines:
                    if "FISH_API_KEY" in line and "=" in line and not line.strip().startswith("#"):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        return ""

    @staticmethod
    def _probe_duration(wav_path: Path) -> float:
        ffp = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(wav_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return float(ffp.stdout.strip())

    def _synthesize_and_master_chapter_wav(
        self,
        idx: int,
        text: str,
        audio_dir: Path,
        fish_client: Any,
    ) -> Tuple[Path, float, int]:
        from piq_audio_engine import VoiceProsodyAndVocalChain

        raw_wav = audio_dir / f"ch{idx:02d}_raw.wav"
        tight_wav = audio_dir / f"ch{idx:02d}_tight.wav"
        mastered_wav = audio_dir / f"ch{idx:02d}_mastered.wav"

        if self._tts_fn is not None:
            audio_bytes = self._tts_fn(text)
        else:
            from fishaudio.types import TTSConfig

            audio_bytes = fish_client.tts.convert(
                text=text,
                reference_id=DEFAULT_VOICE_ID,
                config=TTSConfig(format="wav", latency="normal"),
            )
        raw_wav.write_bytes(audio_bytes)

        # ROI 3: Compress dead pauses > 450ms down to 250ms while preserving natural breath cadence
        _tight_dur, trims_made = VoiceProsodyAndVocalChain.tighten_excessive_pauses_48k(
            raw_wav, tight_wav, max_pause_sec=0.45, target_breath_sec=0.25
        )

        # Master to 48kHz stereo PCM -14 LUFS
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(tight_wav),
                "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
                "-ac", "2", "-c:a", "pcm_s16le",
                str(mastered_wav),
            ],
            check=True,
        )
        tight_wav.unlink(missing_ok=True)
        dur = self._probe_duration(mastered_wav)
        return mastered_wav, dur, trims_made

    def _whisper_align_chapter(
        self,
        ch: dict,
        text: str,
        cur_hash: str,
        mastered_wav: Path,
        dur: float,
        audio_dir: Path,
        trims_made: int = 0,
    ) -> Tuple[dict, List[Tuple[float, float, str]]]:
        idx = ch["chapter_index"]
        script_words = len(text.strip().split())
        segs_iter, _ = self.model.transcribe(str(mastered_wav), language="en", word_timestamps=True)
        segs = list(segs_iter)
        spoken_words = sum(len(s.text.strip().split()) for s in segs)

        words_data = [
            {"word": w.word.strip(), "start": round(w.start, 3), "end": round(w.end, 3)}
            for s in segs
            for w in (s.words or [])
        ]
        words_file = audio_dir / f"ch{idx:02d}_words.json"
        words_file.write_text(json.dumps(words_data, indent=2), encoding="utf-8")

        srt_cues = [(float(s.start), float(s.end), s.text.strip()) for s in segs if s.text.strip()]
        ch_info = {
            "chapter_index": idx,
            "title": ch["title"],
            "narration": text,
            "sha256": cur_hash,
            "wav_path": str(mastered_wav),
            "duration": dur,
            "script_words": script_words,
            "spoken_words": spoken_words,
            "words_json": str(words_file),
            "silence_trims_450ms": trims_made,
            "is_sponsor_slot": bool(ch.get("is_sponsor_slot", False)),
            "verified_passed": (dur >= 20.0 and spoken_words >= int(0.85 * script_words)),
        }
        return ch_info, srt_cues

    def _prefetch_chapter_broll(self, ch: dict, build_dir: Path) -> List[str]:
        """
        Upgrade 4 Parallel B-Roll Prefetcher:
        Scrapes Internet Archive Moving Image Archive & C-SPAN / primary video URLs for `ch`
        while Whisper word alignment and downstream TTS chapters are still running!
        """
        if self._broll_prefetch_fn is not None:
            return self._broll_prefetch_fn(ch, build_dir)

        cache_dir = build_dir / "archival_source_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        idx = int(ch["chapter_index"])
        pf_json = cache_dir / f"ch{idx:02d}_prefetch.json"
        if pf_json.exists():
            try:
                return json.loads(pf_json.read_text(encoding="utf-8")).get("cached_clips", [])
            except Exception:
                pass

        from piq_broll_engine.archive_video_harvester import MultiArchiveVideoHarvester
        from piq_broll_engine.schemas import ArchivalVideoCandidate
        from piq_broll_engine.semantic_slot_matcher import SemanticStage2Populator

        harvester = MultiArchiveVideoHarvester(cache_dir)
        cached_paths: List[str] = []

        # 1. Scrape explicit C-SPAN / hearing / broadcast URLs mentioned in broll_notes
        broll_notes = str(ch.get("broll_notes", ""))
        urls = re.findall(r"https?://[^\s|\"'>]+", broll_notes)
        for u_idx, url in enumerate(urls[:2]):
            cand = ArchivalVideoCandidate(
                candidate_id=f"pf_ch{idx:02d}_url{u_idx}",
                provider="cspan_or_direct_url",
                title=f"CH {idx:02d} Primary Lead",
                page_url=url,
                download_url=url,
                tags=ch["title"].lower().split()[:4],
            )
            dl = harvester.download_candidate_to_cache(cand)
            if dl:
                cached_paths.append(str(dl))

        # 2. Query Internet Archive / Wikimedia / Shared Vault for the chapter's core theme
        query = SemanticStage2Populator._extract_archival_search_query(broll_notes, ch.get("narration", "")[:240])
        for cand in harvester.search_all_archives(query, per_source_limit=2)[:3]:
            dl = harvester.download_candidate_to_cache(cand)
            if dl:
                cached_paths.append(str(dl))
            if len(cached_paths) >= 3:
                break

        pf_json.write_text(
            json.dumps({"chapter_index": idx, "query": query, "cached_clips": cached_paths}, indent=2),
            encoding="utf-8",
        )
        return cached_paths

    def run_stage_1(
        self,
        docx_path: Path,
        build_dir: Path,
        prefetch_broll: bool = True,
        max_workers: int = 6,
    ) -> dict:
        """
        Executes Stage 1 Audio Gate with SHA-256 caching, ROI 3 `>450ms -> 250ms` silence compression,
        and Upgrade 4 parallel `ThreadPoolExecutor` Whisper alignment + B-roll prefetching.
        """
        print("\n" + "=" * 70)
        print("STAGE 1: PARALLEL AUDIO GATE, >450ms SILENCE TRIMMER & B-ROLL PREFETCH")
        print("=" * 70)

        audio_dir = build_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        manifest_file = audio_dir / "audio_manifest.json"

        cache_data = {}
        if manifest_file.exists():
            try:
                cache_data = {item["chapter_index"]: item for item in json.loads(manifest_file.read_text(encoding="utf-8"))}
            except Exception:
                pass

        chapters = parse_docx_chapters(docx_path)
        print(f"Parsed {len(chapters)} chapters from {docx_path.name}")

        fish_key = self._load_fish_api_key()
        fish_client = None

        from piq_audio_engine import VoiceProsodyAndVocalChain

        align_futures: Dict[int, Future] = {}
        prefetch_futures: Dict[int, Future] = {}
        cached_results: Dict[int, dict] = {}
        chapter_texts: Dict[int, Tuple[dict, str, str]] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            if fish_client is None and self._tts_fn is None:
                from fishaudio import FishAudio

                fish_client = FishAudio(api_key=fish_key)

            def _synth_and_align_chapter(ch_obj: dict, text_str: str, hash_str: str) -> Tuple[dict, List[Tuple[float, float, str]]]:
                c_idx = ch_obj["chapter_index"]
                m_wav, dur_s, trims_n = self._synthesize_and_master_chapter_wav(c_idx, text_str, audio_dir, fish_client)
                return self._whisper_align_chapter(ch_obj, text_str, hash_str, m_wav, dur_s, audio_dir, trims_n)

            for ch in chapters:
                idx = ch["chapter_index"]
                text = VoiceProsodyAndVocalChain.sculpt_narration_for_fish_tts(ch["narration"])
                cur_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                script_words = len(text.strip().split())
                chapter_texts[idx] = (ch, text, cur_hash)

                mastered_wav = audio_dir / f"ch{idx:02d}_mastered.wav"
                cached_item = cache_data.get(idx)

                # Launch B-roll prefetch immediately for cached chapters too if enabled
                if prefetch_broll:
                    prefetch_futures[idx] = pool.submit(self._prefetch_chapter_broll, ch, build_dir)

                if (
                    cached_item
                    and cached_item.get("sha256") == cur_hash
                    and mastered_wav.exists()
                    and mastered_wav.stat().st_size > 10000
                    and cached_item.get("verified_passed")
                ):
                    cached_item["is_sponsor_slot"] = bool(ch.get("is_sponsor_slot", False))
                    print(
                        f"  ⚡ CH {idx:02d} SHA-256 CACHE HIT ($0 API Cost): "
                        f"{cached_item['duration']:.2f}s | {cached_item['spoken_words']}/{script_words} words"
                    )
                    cached_results[idx] = cached_item
                    continue

                print(f"  🎙️ Synthesizing CH {idx:02d} ({script_words} words)...")
                # Upgrade 4: Dispatch TTS synthesis + pause tightening + Whisper alignment concurrently across chapters!
                align_futures[idx] = pool.submit(_synth_and_align_chapter, ch, text, cur_hash)

            # Collect parallel Whisper alignment futures (with retry fallback if any take failed verification)
            srt_cues_by_ch: Dict[int, List[Tuple[float, float, str]]] = {}
            full_manifest: List[dict] = []
            mastered_wavs: List[Path] = []

            for ch in chapters:
                idx = ch["chapter_index"]
                if idx in cached_results:
                    item = cached_results[idx]
                    full_manifest.append(item)
                    mastered_wavs.append(Path(item["wav_path"]))
                    continue

                ch_info, ch_cues = align_futures[idx].result()
                if not ch_info["verified_passed"]:
                    # Retry up to 2 additional attempts if initial parallel take fell short
                    ch_orig, text, cur_hash = chapter_texts[idx]
                    for attempt in range(2, 4):
                        print(f"  ⚠️ Attempt {attempt - 1} short for CH {idx:02d}; retrying after 3s...")
                        time.sleep(3.0)
                        m_wav, dur, trims = self._synthesize_and_master_chapter_wav(idx, text, audio_dir, fish_client)
                        ch_info, ch_cues = self._whisper_align_chapter(
                            ch_orig, text, cur_hash, m_wav, dur, audio_dir, trims
                        )
                        if ch_info["verified_passed"]:
                            break

                if not ch_info["verified_passed"]:
                    raise RuntimeError(f"❌ Audio Gate failed for Chapter {idx:02d} after 3 attempts.")

                print(
                    f"  ✅ CH {idx:02d} PASSED GATE: {ch_info['duration']:.2f}s | "
                    f"{ch_info['spoken_words']}/{ch_info['script_words']} words "
                    f"(trimmed {ch_info.get('silence_trims_450ms', 0)} pauses >450ms)"
                )
                srt_cues_by_ch[idx] = ch_cues
                full_manifest.append(ch_info)
                mastered_wavs.append(Path(ch_info["wav_path"]))

            # Ensure parallel B-roll prefetches finish cleanly before exiting Stage 1
            prefetched_total = 0
            for idx, pf_fut in prefetch_futures.items():
                try:
                    prefetched_total += len(pf_fut.result(timeout=45.0))
                except Exception:
                    pass
            if prefetch_broll:
                print(f"  🎞️ Parallel Stage 1 B-Roll Prefetcher staged {prefetched_total} archival source clips.")

        manifest_file.write_text(json.dumps(full_manifest, indent=2), encoding="utf-8")

        master_concat_wav = build_dir / "master_episode_narration_48k.wav"
        print(f"\nConcatenating {len(mastered_wavs)} chapters into {master_concat_wav.name}...")
        cmd_concat = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        for w in mastered_wavs:
            cmd_concat.extend(["-i", str(w)])
        filter_str = "".join(f"[{i}:a]" for i in range(len(mastered_wavs))) + f"concat=n={len(mastered_wavs)}:v=0:a=1[aout]"
        cmd_concat.extend(
            [
                "-filter_complex", filter_str,
                "-map", "[aout]",
                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                str(master_concat_wav),
            ]
        )
        subprocess.run(cmd_concat, check=True)

        srt_file = build_dir / "PowerInQuestion_Full_Episode_YouTube_CC.srt"
        self.export_episode_srt(mastered_wavs, srt_file, precomputed_cues=srt_cues_by_ch, manifest_items=full_manifest)

        return {
            "chapters": full_manifest,
            "master_wav": master_concat_wav,
            "srt_file": srt_file,
            "prefetched_broll_count": prefetched_total,
        }

    def export_episode_srt(
        self,
        wav_list: list[Path],
        out_srt: Path,
        precomputed_cues: Optional[Dict[int, List[Tuple[float, float, str]]]] = None,
        manifest_items: Optional[List[dict]] = None,
    ):
        cues = []
        cue_idx = 1
        timeline_sec = 0.0

        for pos, w in enumerate(wav_list):
            ch_idx = int(manifest_items[pos]["chapter_index"]) if (manifest_items and pos < len(manifest_items)) else (pos + 1)
            dur = float(manifest_items[pos]["duration"]) if (manifest_items and pos < len(manifest_items)) else self._probe_duration(w)

            if precomputed_cues and ch_idx in precomputed_cues:
                seg_tuples = precomputed_cues[ch_idx]
            else:
                segments, _ = self.model.transcribe(str(w), language="en")
                seg_tuples = [(float(seg.start), float(seg.end), seg.text.strip()) for seg in segments if seg.text.strip()]

            for st_rel, en_rel, txt in seg_tuples:
                st = timeline_sec + st_rel
                en = timeline_sec + en_rel
                cues.append(f"{cue_idx}\n{fmt_tc(st)} --> {fmt_tc(en)}\n{txt}\n")
                cue_idx += 1
            timeline_sec += dur

        out_srt.write_text("\n".join(cues), encoding="utf-8")
        print(f"  📄 Standalone episode CC exported: {out_srt.name} ({cue_idx - 1} cues)")


def fmt_tc(sec: float) -> str:
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int((sec - int(sec)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
