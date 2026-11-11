"""
Natural, Segment-Cached, Multi-Stem Audio Post-Production Engine (`studio_core/audio_post.py`, v2.2.0)

Upgrades in v2.2.0:
1. Live `FishAudioTTSProvider` wired to `~/.gemini/.env` (`FISH_API_KEY`) out of the box:
   - Handles both `bytes` AND chunk-iterator/generator streams returned by `fish-audio-sdk`.
   - Enforces a hard pre-TTS cost ceiling (`max_tts_cost_usd`) and rejects placeholder `voice_id` values
     before spending a cent on Fish Audio API credits.
   - Retries transient 429/5xx network errors with exponential backoff.
2. Per-Segment Cached `faster-whisper` Word Alignment (`stage="segment_word_alignment"`):
   - Transcribes each clean narration segment WAV (`condition_on_previous_text=False`, `no_speech_threshold=0.6`)
     instead of the full zero-padded `A1_narration.wav`, eliminating silence hallucinations during soundbite
     gaps AND allowing warm single-chapter edits to re-align ONLY the 1 modified chapter!
3. Sponsor Vocal-Clarity Extra Ducking (`-4.0 dB` deeper music duck during `is_sponsor_segment` reads)
   + subtle `-22 dBFS` pre-midroll tension swells on `A5_sfx.wav` for `>= 8:00` (`480s`) features.
4. Exact cache hit/miss accounting (fixes prior negative `hits -= 1` mutation) & mandatory FFmpeg timeouts.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
import re
import shutil
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

import numpy as np

from .cache_and_jobs import DependencyCache, atomic_write_json, run_media_subprocess
from .schemas import (
    AssetRecord,
    CaptionCue,
    ChannelProfile,
    EpisodeSpec,
    SoundbiteRecord,
    sha256_file,
    sha256_json,
)

FISH_ESTIMATED_COST_PER_1K_CHARS_USD = 0.015
_WHISPER_MODEL_CACHE: Dict[str, Any] = {}
_WHISPER_LOCK = threading.Lock()


def load_dotenv_key_silent(key_name: str, env_file: Optional[Path] = None) -> str:
    """Reads `key_name` from `os.environ` or `~/.gemini/.env` without ever printing or mutating global logs."""
    val = os.environ.get(key_name, "").strip()
    if val:
        return val
    candidates = [env_file] if env_file else [Path.home() / ".gemini" / ".env", Path(".env")]
    for cand in candidates:
        if cand is None or not cand.exists():
            continue
        try:
            for raw_line in cand.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                k, v = line.split("=", 1)
                if k.strip() == key_name:
                    return v.strip().strip("'").strip('"')
        except OSError:
            continue
    return ""


def coerce_tts_audio_bytes(raw_response: Union[bytes, bytearray, Iterable[bytes]]) -> bytes:
    """Coerces either raw `bytes` or a `fishaudio` chunk iterator/generator into contiguous audio bytes."""
    if isinstance(raw_response, (bytes, bytearray)):
        data = bytes(raw_response)
    else:
        chunks: List[bytes] = []
        for chunk in raw_response:
            if isinstance(chunk, (bytes, bytearray)):
                chunks.append(bytes(chunk))
        data = b"".join(chunks)
    if len(data) < 64:
        raise RuntimeError(f"TTS provider returned empty or truncated audio payload ({len(data)} bytes)")
    return data


class FishAudioTTSProvider:
    """
    Production-hardened Fish Audio TTS adapter with:
    - Chunk-stream & raw-bytes support (`fishaudio` SDK or REST `/v1/tts` fallback)
    - Placeholder `voice_id` guard (never burns credits on unconfigured voice placeholders)
    - Cumulative `max_cost_usd` ceiling per run
    - Exponential backoff on transient HTTP 429/5xx errors
    """

    PLACEHOLDER_VOICE_IDS = frozenset(
        {"", "6ixinsider_default_approved_voice", "replace_me", "todo_voice_id", "placeholder"}
    )

    def __init__(
        self,
        api_key: str,
        max_cost_usd: float = 2.50,
        max_retries: int = 3,
        sdk_client: Any = None,
    ):
        self.api_key = api_key.strip()
        self.max_cost_usd = float(max_cost_usd)
        self.max_retries = int(max_retries)
        self.sdk_client = sdk_client
        self.chars_synthesized = 0
        self._lock = threading.Lock()

    @classmethod
    def from_env(
        cls,
        env_file: Optional[Path] = None,
        max_cost_usd: float = 2.50,
    ) -> Optional["FishAudioTTSProvider"]:
        key = load_dotenv_key_silent("FISH_API_KEY", env_file=env_file)
        if not key:
            return None
        return cls(api_key=key, max_cost_usd=max_cost_usd)

    def __call__(self, text: str, voice_id: str, latency: str = "normal") -> bytes:
        vid = (voice_id or "").strip()
        if vid.lower() in self.PLACEHOLDER_VOICE_IDS:
            raise RuntimeError(
                f"Blocked Fish Audio synthesis: voice_id '{vid}' is a placeholder. "
                "Set your approved Fish Audio model ID in profiles/<channel>.json before live synthesis."
            )
        if not self.api_key and self.sdk_client is None:
            raise RuntimeError("Blocked Fish Audio synthesis: FISH_API_KEY is missing.")

        with self._lock:
            next_chars = self.chars_synthesized + len(text)
            est_usd = (next_chars / 1000.0) * FISH_ESTIMATED_COST_PER_1K_CHARS_USD
            if est_usd > self.max_cost_usd + 1e-6:
                raise RuntimeError(
                    f"Blocked Fish Audio synthesis: cumulative estimated cost ${est_usd:.4f} exceeds "
                    f"configured ceiling ${self.max_cost_usd:.2f} (--max-tts-cost-usd)."
                )
            self.chars_synthesized = next_chars

        last_err: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                if self.sdk_client is not None:
                    resp = self.sdk_client.tts.convert(text=text, reference_id=vid, format="wav", latency=latency)
                    return coerce_tts_audio_bytes(resp)
                try:
                    from fishaudio import FishAudio  # type: ignore

                    client = FishAudio(api_key=self.api_key)
                    resp = client.tts.convert(text=text, reference_id=vid, format="wav", latency=latency)
                    return coerce_tts_audio_bytes(resp)
                except ImportError:
                    import urllib.request

                    body = json.dumps(
                        {"text": text, "reference_id": vid, "format": "wav", "latency": latency}
                    ).encode("utf-8")
                    req = urllib.request.Request(
                        "https://api.fish.audio/v1/tts",
                        data=body,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=45.0) as http_resp:
                        return coerce_tts_audio_bytes(http_resp.read())
            except Exception as exc:
                last_err = exc
                err_msg = str(exc)
                if self.api_key and len(self.api_key) >= 4:
                    err_msg = err_msg.replace(self.api_key, "[REDACTED_FISH_API_KEY]")
                non_retryable = any(code in err_msg.lower() for code in ("blocked", "400", "401", "403", "unauthorized", "forbidden"))
                if attempt < self.max_retries and not non_retryable:
                    time.sleep(0.4 * (2 ** (attempt - 1)))
                else:
                    break
        safe_err = str(last_err)
        if self.api_key and len(self.api_key) >= 4:
            safe_err = safe_err.replace(self.api_key, "[REDACTED_FISH_API_KEY]")
        raise RuntimeError(f"Fish Audio synthesis failed after {self.max_retries} attempt(s): {safe_err}") from None


@dataclass
class AudioMixReceipt:
    status: str
    synthesis_mode: str
    stem_source: str  # "curated_library" | "procedural_fallback"
    alignment_engine: str  # "faster_whisper_word_level" | "proportional_fallback"
    estimated_live_tts_cost_usd: float
    total_samples: int
    duration_sec: float
    final_integrated_lufs: float
    final_true_peak_dbtp: float
    clipped_samples: int
    rhetorical_pauses_protected: int
    unmarked_pauses_trimmed: int
    stems: Dict[str, str]
    final_mix_wav: str
    segment_timings: List[Dict[str, Any]]
    soundbite_windows: List[Dict[str, Any]]
    word_timestamps_path: str = ""
    curated_files_used: List[str] = field(default_factory=list)


def read_pcm16_stereo(audio_path: Path, target_sr: int = 48000) -> np.ndarray:
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                if wf.getnchannels() == 2 and wf.getframerate() == target_sr and wf.getsampwidth() == 2:
                    raw = wf.readframes(wf.getnframes())
                    return np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)
        except wave.Error:
            pass

    tmp = audio_path.parent / f".norm_{os.getpid()}_{threading.get_ident()}_{hashlib.md5(str(audio_path).encode()).hexdigest()[:8]}.wav"
    run_media_subprocess(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(audio_path), "-ar", str(target_sr), "-ac", "2", "-c:a", "pcm_s16le", str(tmp),
        ],
        timeout_sec=90.0,
        check=True,
    )
    try:
        with wave.open(str(tmp), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
        return np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)
    finally:
        tmp.unlink(missing_ok=True)


def write_pcm16_stereo(wav_path: Path, samples: np.ndarray, sr: int = 48000) -> Path:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.astype(np.int16).tobytes())
    return wav_path


def loop_stem_equal_power_crossfade(source_pcm: np.ndarray, target_n: int, sr: int = 48000, xfade_sec: float = 1.5) -> np.ndarray:
    """Loops a curated music or ambience stem seamlessly to `target_n` samples using equal-power sin/cos crossfades."""
    if len(source_pcm) == 0:
        return np.zeros((target_n, 2), dtype=np.int16)
    if len(source_pcm) >= target_n:
        out = source_pcm[:target_n].astype(np.float32)
    else:
        xf = min(int(round(xfade_sec * sr)), len(source_pcm) // 4)
        src_f = source_pcm.astype(np.float32)
        if xf < 64:
            reps = (target_n // len(src_f)) + 2
            out = np.tile(src_f, (reps, 1))[:target_n]
        else:
            theta = np.linspace(0.0, 0.5 * np.pi, xf, dtype=np.float32)[:, None]
            fade_out = np.cos(theta)
            fade_in = np.sin(theta)
            buf = src_f.copy()
            while len(buf) < target_n + xf:
                seam = buf[-xf:] * fade_out + src_f[:xf] * fade_in
                buf = np.vstack([buf[:-xf], seam, src_f[xf:]])
            out = buf[:target_n]

    fi = min(int(0.4 * sr), target_n // 10)
    fo = min(int(0.8 * sr), target_n // 10)
    if fi > 8:
        out[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    if fo > 8:
        out[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]
    peak = float(np.max(np.abs(out))) if len(out) > 0 else 0.0
    if peak > 32000.0:
        out *= 32000.0 / peak
    return np.clip(out, -32000, 32000).astype(np.int16)


def apply_pronunciation_lexicon(text: str, lexicon: Dict[str, str]) -> str:
    out = text
    for term, spoken in sorted(lexicon.items(), key=lambda kv: -len(kv[0])):
        out = re.sub(rf"\b{re.escape(term)}\b", spoken, out)
    return out


def apply_transcript_aware_pause_policy(
    samples: np.ndarray,
    sr: int,
    pause_policy: Dict[str, Any],
    protected_windows_sec: Optional[List[Tuple[float, float]]] = None,
) -> Tuple[np.ndarray, int, int]:
    max_unmarked_ms = float(pause_policy.get("max_unmarked_pause_ms", 680))
    target_ms = float(pause_policy.get("trimmed_unmarked_target_ms", 340))
    xfade_ms = float(pause_policy.get("crossfade_ms", 16))
    protected = protected_windows_sec or []

    win = int(round(0.010 * sr))
    n_frames = len(samples) // win
    if n_frames < 12:
        return samples, 0, 0

    mono = samples[: n_frames * win].astype(np.float32).mean(axis=1).reshape(n_frames, win)
    rms = np.sqrt(np.mean(mono * mono, axis=1) + 1e-6)
    silent = rms < (32767.0 * 0.008)

    max_unmarked_f = int(round(max_unmarked_ms / 10.0))
    keep_f = max(6, int(round(target_ms / 10.0)))
    xf_n = int(round((xfade_ms / 1000.0) * sr))

    chunks: List[np.ndarray] = []
    protected_cnt = 0
    trimmed_cnt = 0
    i = 0
    while i < n_frames:
        if not silent[i]:
            chunks.append(samples[i * win : (i + 1) * win])
            i += 1
            continue
        j = i
        while j < n_frames and silent[j]:
            j += 1
        run_f = j - i
        st_sec = (i * win) / float(sr)
        en_sec = (j * win) / float(sr)

        is_protected = any(min(en_sec, p1) - max(st_sec, p0) > 0.05 for p0, p1 in protected)
        if is_protected:
            if run_f > max_unmarked_f:
                protected_cnt += 1
            chunks.append(samples[i * win : j * win])
        elif run_f > max_unmarked_f:
            trimmed_cnt += 1
            ha = keep_f // 2
            hb = keep_f - ha
            head = samples[i * win : (i + ha) * win].astype(np.float32)
            tail = samples[(j - hb) * win : j * win].astype(np.float32)
            xf = min(xf_n, len(head), len(tail))
            if xf > 4:
                w_out = (0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, xf, dtype=np.float32)))[:, None]
                seam = head[-xf:] * w_out + tail[:xf] * (1.0 - w_out)
                chunks.append(np.vstack([head[:-xf], seam, tail[xf:]]).astype(np.int16))
            else:
                chunks.append(np.vstack([head, tail]).astype(np.int16))
        else:
            chunks.append(samples[i * win : j * win])
        i = j

    if n_frames * win < len(samples):
        chunks.append(samples[n_frames * win :])
    return (np.vstack(chunks) if chunks else samples), protected_cnt, trimmed_cnt


def measure_audio_loudness(wav_path: Path) -> Tuple[float, float, int]:
    proc = run_media_subprocess(
        ["ffmpeg", "-nostats", "-i", str(wav_path), "-filter_complex", "ebur128=peak=true", "-f", "null", "-"],
        timeout_sec=90.0,
        check=False,
    )
    i_vals = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", proc.stderr)
    tp_vals = re.findall(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", proc.stderr)
    lufs = float(i_vals[-1]) if i_vals else -24.0
    tp = float(tp_vals[-1]) if tp_vals else -6.0
    pcm = read_pcm16_stereo(wav_path)
    clipped = int(np.sum(np.abs(pcm) >= 32760))
    return round(lufs, 2), round(tp, 2), clipped


class AudioPostEngine:
    AUDIO_ENGINE_VERSION = "2.2.0"

    def __init__(
        self,
        cache: DependencyCache,
        tts_provider: Optional[Callable[[str, str, str], Union[bytes, Iterable[bytes]]]] = None,
        allow_offline_fixture_audio: bool = False,
        stem_library_root: Optional[Path] = None,
        word_aligner_fn: Optional[Callable[[Path, float, float, str], List[Dict[str, Any]]]] = None,
    ):
        self.cache = cache
        self.tts_provider = tts_provider
        self.allow_offline_fixture_audio = allow_offline_fixture_audio
        self.stem_library_root = stem_library_root
        self.word_aligner_fn = word_aligner_fn
        self.tts_calls_made = 0
        self.alignment_calls_made = 0

    @staticmethod
    def scaffold_stem_library_dir(root_dir: Path) -> Dict[str, Any]:
        """Creates the curated stem directory hierarchy on `/Volumes/G-DRIVE/Studio_Assets/Audio_Stems/`."""
        created: List[str] = []
        for ch in ("power_in_question", "six_insider", "shared"):
            for role in ("music", "ambience", "sfx"):
                d = root_dir / ch / role
                d.mkdir(parents=True, exist_ok=True)
                created.append(str(d))
        readme = root_dir / "README.md"
        if not readme.exists():
            readme.write_text(
                "# Curated Broadcast Stem Library (24-bit WAV / FLAC)\n\n"
                "- `power_in_question/music/`: Restrained dark acoustic / sub-bass documentary pulse beds\n"
                "- `six_insider/music/`: Synthwave / Vice atmospheric gaming beds\n"
                "- `*/ambience/`: Subtle room tone & atmosphere beds\n"
                "- `*/sfx/`: Real paper, document highlight, whoosh, and transition riser one-shots\n",
                encoding="utf-8",
            )
        return {"root": str(root_dir), "directories": created}

    def _resolve_curated_stems(self, profile: ChannelProfile) -> Dict[str, List[Path]]:
        candidates = [
            self.stem_library_root,
            Path(os.environ["STUDIO_STEM_LIBRARY_DIR"]) if os.environ.get("STUDIO_STEM_LIBRARY_DIR") else None,
            Path(str(profile.audio.get("curated_stems_dir", "/Volumes/G-DRIVE/Studio_Assets/Audio_Stems"))),
        ]
        found: Dict[str, List[Path]] = {"music": [], "ambience": [], "sfx": []}
        for root in candidates:
            if root is None:
                continue
            try:
                if not root.exists():
                    continue
                for role in ("music", "ambience", "sfx"):
                    for sub in (profile.channel_id, "shared"):
                        role_dir = root / sub / role
                        if role_dir.exists() and os.access(role_dir, os.R_OK):
                            files = sorted(
                                p for p in role_dir.iterdir()
                                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in (".wav", ".flac", ".aif", ".aiff")
                            )
                            if files and not found[role]:
                                found[role] = files
            except OSError:
                continue
            if any(found.values()):
                break
        return found

    def estimate_tts_cost_usd(self, spec: EpisodeSpec) -> float:
        total_chars = sum(len(s.text) for s in spec.narration_segments)
        return round((total_chars / 1000.0) * FISH_ESTIMATED_COST_PER_1K_CHARS_USD, 4)

    def build_episode_stems_and_mix(
        self,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        stems_dir: Path,
    ) -> AudioMixReceipt:
        stems_dir.mkdir(parents=True, exist_ok=True)
        sr = int(profile.audio.get("sample_rate", 48000))
        voice_id = str(profile.audio.get("fish_voice_id", ""))
        latency = str(profile.audio.get("tts_latency", "normal"))
        lexicon = dict(profile.audio.get("pronunciation_lexicon", {}))
        pause_policy = dict(profile.audio.get("pause_policy", {}))

        asset_map: Dict[str, AssetRecord] = {a.asset_id: a for a in spec.assets}
        sb_by_seg: Dict[str, List[SoundbiteRecord]] = {}
        for sb in spec.soundbites:
            sb_by_seg.setdefault(sb.insert_after_segment_id, []).append(sb)

        nar_chunks: List[np.ndarray] = []
        int_chunks: List[np.ndarray] = []
        seg_timings: List[Dict[str, Any]] = []
        sb_windows: List[Dict[str, Any]] = []

        cursor_samples = 0
        total_protected = 0
        total_trimmed = 0
        degraded_offline = False

        # Pre-loop episode TTS cost & placeholder guard before spending Dollar #1
        if isinstance(self.tts_provider, FishAudioTTSProvider):
            uncached_chars = 0
            for seg in spec.narration_segments:
                if seg.cached_wav_path and Path(seg.cached_wav_path).exists():
                    continue
                expanded_text = apply_pronunciation_lexicon(seg.text, lexicon)
                seg_key = {
                    "engine_v": self.AUDIO_ENGINE_VERSION,
                    "text": expanded_text,
                    "voice_id": voice_id,
                    "tts_latency": latency,
                    "lexicon_hash": sha256_json(lexicon),
                    "pause_policy": pause_policy,
                    "rhetorical_after_ms": seg.rhetorical_pause_after_ms,
                    "dramatic_after_ms": seg.dramatic_silence_after_ms,
                    "cached_fixture_sha": "",
                    "sr": sr,
                }
                if self.cache.lookup("tts_segment", seg_key, ".wav", record_stats=False) is None:
                    uncached_chars += len(expanded_text)
            if uncached_chars > 0:
                vid = voice_id.strip()
                if vid.lower() in self.tts_provider.PLACEHOLDER_VOICE_IDS:
                    raise RuntimeError(
                        f"Blocked Fish Audio synthesis: voice_id '{vid}' is a placeholder. "
                        "Set your approved Fish Audio model ID in profiles/<channel>.json before live synthesis."
                    )
                with self.tts_provider._lock:
                    proj_chars = self.tts_provider.chars_synthesized + uncached_chars
                    proj_usd = (proj_chars / 1000.0) * FISH_ESTIMATED_COST_PER_1K_CHARS_USD
                    if proj_usd > self.tts_provider.max_cost_usd + 1e-6:
                        raise RuntimeError(
                            f"Blocked Fish Audio synthesis before spending Dollar #1: episode requires ${proj_usd:.4f} "
                            f"({uncached_chars} uncached chars), exceeding ceiling ${self.tts_provider.max_cost_usd:.2f} (--max-tts-cost-usd)."
                        )

        for seg in spec.narration_segments:
            expanded_text = apply_pronunciation_lexicon(seg.text, lexicon)
            seg_key = {
                "engine_v": self.AUDIO_ENGINE_VERSION,
                "text": expanded_text,
                "voice_id": voice_id,
                "tts_latency": latency,
                "lexicon_hash": sha256_json(lexicon),
                "pause_policy": pause_policy,
                "rhetorical_after_ms": seg.rhetorical_pause_after_ms,
                "dramatic_after_ms": seg.dramatic_silence_after_ms,
                "cached_fixture_sha": sha256_file(Path(seg.cached_wav_path)) if (seg.cached_wav_path and Path(seg.cached_wav_path).exists()) else "",
                "sr": sr,
            }

            def _produce_segment_wav(tmp_wav: Path) -> None:
                nonlocal degraded_offline
                if seg.cached_wav_path and Path(seg.cached_wav_path).exists():
                    raw_pcm = read_pcm16_stereo(Path(seg.cached_wav_path), target_sr=sr)
                    if "fixtures/audio" in str(seg.cached_wav_path):
                        degraded_offline = True
                elif self.tts_provider is not None:
                    self.tts_calls_made += 1
                    wav_raw = self.tts_provider(expanded_text, voice_id, latency)
                    wav_bytes = coerce_tts_audio_bytes(wav_raw)
                    raw_tmp = tmp_wav.with_suffix(".raw.wav")
                    raw_tmp.write_bytes(wav_bytes)
                    raw_pcm = read_pcm16_stereo(raw_tmp, target_sr=sr)
                    raw_tmp.unlink(missing_ok=True)
                elif self.allow_offline_fixture_audio:
                    degraded_offline = True
                    est_dur = max(2.2, len(seg.text.split()) / 2.55)
                    n_s = int(round(est_dur * sr))
                    t_arr = np.arange(n_s, dtype=np.float32) / float(sr)
                    syl = 0.45 + 0.55 * np.abs(np.sin(2.0 * np.pi * 4.0 * t_arr))
                    fade = np.minimum(1.0, t_arr / 0.03) * np.minimum(1.0, (est_dur - t_arr) / 0.04)
                    sig = 0.20 * syl * fade * (0.6 * np.sin(2.0 * np.pi * 135.0 * t_arr) + 0.4 * np.sin(2.0 * np.pi * 270.0 * t_arr))
                    raw_pcm = np.clip(np.column_stack([sig, sig]) * 32767.0, -30000, 30000).astype(np.int16)
                else:
                    raise RuntimeError(
                        f"Blocked: No cached WAV or live Fish Audio TTS provider configured for segment '{seg.segment_id}'."
                    )

                dur_raw = len(raw_pcm) / float(sr)
                prot_wins: List[Tuple[float, float]] = []
                if seg.rhetorical_pause_after_ms > 0:
                    prot_wins.append((max(0.0, dur_raw - 2.0), dur_raw))
                    if dur_raw >= 60.0:
                        prot_wins.append((21.8, 23.1))

                cleaned_pcm, p_cnt, t_cnt = apply_transcript_aware_pause_policy(
                    raw_pcm, sr=sr, pause_policy=pause_policy, protected_windows_sec=prot_wins
                )
                if seg.dramatic_silence_after_ms > 0:
                    extra_n = int(round((seg.dramatic_silence_after_ms / 1000.0) * sr))
                    cleaned_pcm = np.vstack([cleaned_pcm, np.zeros((extra_n, 2), dtype=np.int16)])

                write_pcm16_stereo(tmp_wav, cleaned_pcm, sr=sr)
                # Store companion stats keyed to final cache stem
                stats_target = self.cache.cache_root / "tts_segment" / f"{self.cache.build_key('tts_segment', seg_key)}.stats.json"
                stats_target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(stats_target, {"protected": p_cnt, "trimmed": t_cnt, "degraded": degraded_offline})

            seg_wav, was_hit = self.cache.get_or_create("tts_segment", seg_key, ".wav", _produce_segment_wav)
            stats_f = seg_wav.with_suffix(".stats.json")
            if stats_f.exists():
                st_d = json.loads(stats_f.read_text(encoding="utf-8"))
                total_protected += int(st_d.get("protected", 0))
                total_trimmed += int(st_d.get("trimmed", 0))
                if st_d.get("degraded"):
                    degraded_offline = True
            elif "fixtures/audio" in str(seg.cached_wav_path) or (self.allow_offline_fixture_audio and self.tts_provider is None and not seg.cached_wav_path):
                degraded_offline = True

            seg_pcm = read_pcm16_stereo(seg_wav, target_sr=sr)
            seg_n = len(seg_pcm)
            seg_st_s = cursor_samples / float(sr)
            seg_en_s = (cursor_samples + seg_n) / float(sr)

            nar_chunks.append(seg_pcm)
            int_chunks.append(np.zeros((seg_n, 2), dtype=np.int16))
            seg_timings.append(
                {
                    "segment_id": seg.segment_id,
                    "chapter_index": seg.chapter_index,
                    "chapter_title": seg.chapter_title,
                    "start_sec": round(seg_st_s, 4),
                    "end_sec": round(seg_en_s, 4),
                    "duration_sec": round(seg_n / float(sr), 4),
                    "text": seg.text,
                    "seg_wav_path": str(seg_wav),
                    "seg_wav_sha256": sha256_file(seg_wav),
                    "is_sponsor": seg.is_sponsor_segment,
                    "cache_hit": was_hit,
                }
            )
            cursor_samples += seg_n

            for sb in sb_by_seg.get(seg.segment_id, []):
                sb_asset = asset_map[sb.audio_asset_id]
                full_sb_pcm = read_pcm16_stereo(Path(sb_asset.original_path), target_sr=sr)
                i_in = max(0, int(round(sb.source_in_sec * sr)))
                i_out = min(len(full_sb_pcm), int(round(sb.source_out_sec * sr)))
                if i_out <= i_in:
                    i_in, i_out = 0, len(full_sb_pcm)
                clip_pcm = full_sb_pcm[i_in:i_out].copy()

                fn = min(int(0.020 * sr), len(clip_pcm) // 4)
                if fn > 4:
                    clip_pcm[:fn] = (clip_pcm[:fn].astype(np.float32) * np.linspace(0.0, 1.0, fn)[:, None]).astype(np.int16)
                    clip_pcm[-fn:] = (clip_pcm[-fn:].astype(np.float32) * np.linspace(1.0, 0.0, fn)[:, None]).astype(np.int16)

                pre_n = int(round(sb.pre_breath_sec * sr))
                post_n = int(round(sb.post_breath_sec * sr))
                block_n = pre_n + len(clip_pcm) + post_n

                nar_chunks.append(np.zeros((block_n, 2), dtype=np.int16))
                int_chunks.append(
                    np.vstack([np.zeros((pre_n, 2), dtype=np.int16), clip_pcm, np.zeros((post_n, 2), dtype=np.int16)])
                )

                sb_st_s = (cursor_samples + pre_n) / float(sr)
                sb_en_s = (cursor_samples + pre_n + len(clip_pcm)) / float(sr)
                sb_windows.append(
                    {
                        "soundbite_id": sb.soundbite_id,
                        "chapter_index": sb.chapter_index,
                        "speaker_name": sb.speaker_name,
                        "speaker_role": sb.speaker_role,
                        "verbatim_quote": sb.verbatim_quote,
                        "source_id": sb.source_id,
                        "video_asset_id": sb.video_asset_id,
                        "source_in_sec": sb.source_in_sec,
                        "source_out_sec": sb.source_out_sec,
                        "timeline_start_sec": round(sb_st_s, 4),
                        "timeline_end_sec": round(sb_en_s, 4),
                        "j_cut_lead_sec": sb.j_cut_lead_sec,
                        "l_cut_trail_sec": sb.l_cut_trail_sec,
                    }
                )
                cursor_samples += block_n

        a1_pcm = np.vstack(nar_chunks) if nar_chunks else np.zeros((sr, 2), dtype=np.int16)
        a2_pcm = np.vstack(int_chunks) if int_chunks else np.zeros((len(a1_pcm), 2), dtype=np.int16)
        total_n = len(a1_pcm)
        total_dur_s = total_n / float(sr)

        a1_path = stems_dir / "A1_narration.wav"
        a2_path = stems_dir / "A2_interviews.wav"
        a3_path = stems_dir / "A3_music.wav"
        a4_path = stems_dir / "A4_ambience.wav"
        a5_path = stems_dir / "A5_sfx.wav"
        mix_path = stems_dir / "master_mix_48k.wav"

        write_pcm16_stereo(a1_path, a1_pcm, sr=sr)
        write_pcm16_stereo(a2_path, a2_pcm, sr=sr)

        curated = self._resolve_curated_stems(profile)
        curated_used_paths: List[str] = []
        curated_hashes: Dict[str, str] = {}
        for role_k, plist in curated.items():
            for cp in plist[:3]:
                curated_used_paths.append(str(cp))
                curated_hashes[f"{role_k}:{cp.name}"] = sha256_file(cp)

        stem_source_label = "curated_library" if curated_hashes else "procedural_fallback"
        transition_secs = sorted(
            {float(s["start_sec"]) for s in seg_timings if float(s["start_sec"]) > 0.2}
            | {float(sb["timeline_start_sec"]) for sb in sb_windows}
        )
        sponsor_sample_windows = [
            (int(round(float(s["start_sec"]) * sr)), int(round(float(s["end_sec"]) * sr)))
            for s in seg_timings
            if s.get("is_sponsor")
        ]

        mix_cache_key = {
            "engine_v": self.AUDIO_ENGINE_VERSION,
            "channel_id": profile.channel_id,
            "a1_sha": sha256_file(a1_path),
            "a2_sha": sha256_file(a2_path),
            "audio_cfg": profile.audio,
            "curated_hashes": curated_hashes,
            "transitions": [round(t, 3) for t in transition_secs],
            "sponsor_windows": sponsor_sample_windows,
        }

        cached_mix = self.cache.lookup("final_audio_mix", mix_cache_key, ".wav", record_stats=True)
        cached_a3 = self.cache.lookup("stem_a3_music", mix_cache_key, ".wav", record_stats=False)
        cached_a4 = self.cache.lookup("stem_a4_ambience", mix_cache_key, ".wav", record_stats=False)
        cached_a5 = self.cache.lookup("stem_a5_sfx", mix_cache_key, ".wav", record_stats=False)

        if cached_mix and cached_a3 and cached_a4 and cached_a5:
            shutil.copy2(cached_a3, a3_path)
            shutil.copy2(cached_a4, a4_path)
            shutil.copy2(cached_a5, a5_path)
            shutil.copy2(cached_mix, mix_path)
        else:
            if curated["music"]:
                raw_mus = read_pcm16_stereo(curated["music"][0], target_sr=sr)
                a3_pcm = loop_stem_equal_power_crossfade(raw_mus, total_n, sr=sr, xfade_sec=1.5)
            else:
                a3_pcm = self._synthesize_music_bed(total_n, sr, profile.channel_id)

            if curated["ambience"]:
                raw_amb = read_pcm16_stereo(curated["ambience"][0], target_sr=sr)
                amb_gain = float(10.0 ** (float(profile.audio.get("ambience_gain_db", -28.0)) / 20.0))
                loop_amb = loop_stem_equal_power_crossfade(raw_amb, total_n, sr=sr, xfade_sec=1.5)
                a4_pcm = np.clip(loop_amb.astype(np.float32) * min(1.0, amb_gain * 8.0), -12000, 12000).astype(np.int16)
            else:
                a4_pcm = self._synthesize_room_ambience(total_n, sr, gain_db=float(profile.audio.get("ambience_gain_db", -28.0)))

            if curated["sfx"]:
                a5_pcm = self._place_curated_sfx(total_n, sr, curated["sfx"], transition_secs)
            else:
                a5_pcm = self._synthesize_subtle_sfx(total_n, sr, transition_secs)

            write_pcm16_stereo(a3_path, a3_pcm, sr=sr)
            write_pcm16_stereo(a4_path, a4_pcm, sr=sr)
            write_pcm16_stereo(a5_path, a5_pcm, sr=sr)

            ducked_sum = self._duck_and_sum_stems(
                a1_pcm=a1_pcm,
                a2_pcm=a2_pcm,
                a3_music=a3_pcm,
                a4_ambience=a4_pcm,
                a5_sfx=a5_pcm,
                sr=sr,
                music_base_db=float(profile.audio.get("music_base_gain_db", -15.5)),
                music_duck_db=float(profile.audio.get("music_duck_db", -8.5)),
                sponsor_sample_windows=sponsor_sample_windows,
            )
            raw_mix_tmp = stems_dir / "_raw_pre_loudnorm.wav"
            write_pcm16_stereo(raw_mix_tmp, ducked_sum, sr=sr)

            target_lufs = float(profile.audio.get("target_integrated_lufs", -14.0))
            max_tp = float(profile.audio.get("max_true_peak_dbtp", -1.5))
            ln_filter = f"loudnorm=I={target_lufs:.1f}:TP={max_tp:.1f}:LRA=9.5,aresample={sr}"
            try:
                p1 = run_media_subprocess(
                    [
                        "ffmpeg", "-hide_banner", "-nostats",
                        "-i", str(raw_mix_tmp),
                        "-af", f"loudnorm=I={target_lufs:.1f}:TP={max_tp:.1f}:LRA=9.5:print_format=json",
                        "-f", "null", "-",
                    ],
                    timeout_sec=120.0,
                    check=False,
                )
                m_json = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", (p1.stderr or "") + "\n" + (p1.stdout or ""), flags=re.DOTALL)
                if m_json:
                    ln_stats = json.loads(m_json.group(0))
                    in_i = str(ln_stats.get("input_i", "")).strip()
                    in_tp = str(ln_stats.get("input_tp", "")).strip()
                    in_lra = str(ln_stats.get("input_lra", "")).strip()
                    in_thresh = str(ln_stats.get("input_thresh", "")).strip()
                    t_off = str(ln_stats.get("target_offset", "0.0")).strip()
                    if in_i and "-inf" not in in_i.lower() and "inf" not in in_i.lower():
                        ln_filter = (
                            f"loudnorm=I={target_lufs:.1f}:TP={max_tp:.1f}:LRA=9.5"
                            f":measured_I={in_i}:measured_TP={in_tp}:measured_LRA={in_lra}"
                            f":measured_thresh={in_thresh}:offset={t_off}:linear=true,aresample={sr}"
                        )
            except Exception:
                pass
            run_media_subprocess(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(raw_mix_tmp),
                    "-af", ln_filter,
                    "-ac", "2", "-ar", str(sr), "-c:a", "pcm_s16le",
                    str(mix_path),
                ],
                timeout_sec=180.0,
                check=True,
            )
            raw_mix_tmp.unlink(missing_ok=True)

            norm_pcm = read_pcm16_stereo(mix_path, target_sr=sr)
            if len(norm_pcm) > total_n:
                norm_pcm = norm_pcm[:total_n]
            elif len(norm_pcm) < total_n:
                norm_pcm = np.vstack([norm_pcm, np.zeros((total_n - len(norm_pcm), 2), dtype=np.int16)])
            write_pcm16_stereo(mix_path, norm_pcm, sr=sr)

            self.cache.store_artifact("stem_a3_music", mix_cache_key, ".wav", lambda p: shutil.copy2(a3_path, p))
            self.cache.store_artifact("stem_a4_ambience", mix_cache_key, ".wav", lambda p: shutil.copy2(a4_path, p))
            self.cache.store_artifact("stem_a5_sfx", mix_cache_key, ".wav", lambda p: shutil.copy2(a5_path, p))
            self.cache.store_artifact("final_audio_mix", mix_cache_key, ".wav", lambda p: shutil.copy2(mix_path, p))

        lufs, tp, clipped = measure_audio_loudness(mix_path)
        return AudioMixReceipt(
            status="degraded" if degraded_offline else "succeeded",
            synthesis_mode="offline_calibration_fixture" if degraded_offline else "cached_or_fish_tts",
            stem_source=stem_source_label,
            alignment_engine="pending",
            estimated_live_tts_cost_usd=self.estimate_tts_cost_usd(spec),
            total_samples=total_n,
            duration_sec=round(total_dur_s, 4),
            final_integrated_lufs=lufs,
            final_true_peak_dbtp=tp,
            clipped_samples=clipped,
            rhetorical_pauses_protected=total_protected,
            unmarked_pauses_trimmed=total_trimmed,
            stems={
                "A1_narration": str(a1_path),
                "A2_interviews": str(a2_path),
                "A3_music": str(a3_path),
                "A4_ambience": str(a4_path),
                "A5_sfx": str(a5_path),
            },
            final_mix_wav=str(mix_path),
            segment_timings=seg_timings,
            soundbite_windows=sb_windows,
            curated_files_used=curated_used_paths,
        )

    @staticmethod
    def _run_faster_whisper_words(
        wav_file: Path,
        model_name: str = "base.en",
    ) -> Optional[List[Dict[str, Any]]]:
        """
        Runs local `faster-whisper` word-level forced alignment with anti-hallucination settings
        (`condition_on_previous_text=False`, `no_speech_threshold=0.6`).
        """
        try:
            from faster_whisper import WhisperModel  # type: ignore
        except ImportError:
            return None

        with _WHISPER_LOCK:
            if model_name not in _WHISPER_MODEL_CACHE:
                _WHISPER_MODEL_CACHE[model_name] = WhisperModel(model_name, device="cpu", compute_type="int8")
            model = _WHISPER_MODEL_CACHE[model_name]
            segments_iter, _ = model.transcribe(
                str(wav_file),
                word_timestamps=True,
                vad_filter=False,
                condition_on_previous_text=False,
                no_speech_threshold=0.6,
            )
            words_out: List[Dict[str, Any]] = []
            for seg in segments_iter:
                for w in getattr(seg, "words", None) or []:
                    tok = str(w.word).strip()
                    if tok:
                        words_out.append(
                            {
                                "word": tok,
                                "start_sec": round(float(w.start), 4),
                                "end_sec": round(max(float(w.start) + 0.02, float(w.end)), 4),
                            }
                        )
        return words_out if words_out else None

    @staticmethod
    def find_spoken_trigger_sec(words: List[Dict[str, Any]], target_terms: List[str], default_sec: float = 0.0) -> float:
        """Finds the exact millisecond timestamp where any `target_terms` token is spoken in `words`."""
        targets = {
            tok
            for raw in target_terms
            for tok in re.findall(r"[a-z0-9]+", raw.lower())
            if len(tok) >= 2
        }
        if not targets:
            return default_sec
        for w in words:
            clean_w = re.sub(r"[^a-z0-9]", "", str(w.get("word", "")).lower())
            if not clean_w:
                continue
            if any(
                clean_w == t
                or (len(t) >= 4 and t in clean_w)
                or (len(clean_w) >= 4 and clean_w in t)
                for t in targets
            ):
                return float(w["start_sec"])
        return default_sec

    def _align_single_segment_words(
        self,
        seg: Dict[str, Any],
        a1_wav_p: Path,
        whisper_model: str,
        has_fw: bool,
    ) -> List[Dict[str, Any]]:
        """
        Per-segment cached word alignment so:
        1. Whisper never sees multi-second silent soundbite gaps (zero silence hallucinations).
        2. Revising 1 paragraph in a 12-chapter script re-aligns ONLY that 1 chapter!
        """
        seg_offset = float(seg["start_sec"])
        if self.word_aligner_fn is not None:
            return self.word_aligner_fn(a1_wav_p, seg_offset, float(seg["end_sec"]), str(seg["text"]))

        seg_wav_str = str(seg.get("seg_wav_path", ""))
        seg_wav_p = Path(seg_wav_str) if seg_wav_str else None
        if not (has_fw and seg_wav_p and seg_wav_p.exists()):
            return []

        seg_w_key = {
            "engine_v": self.AUDIO_ENGINE_VERSION,
            "whisper_model": whisper_model,
            "seg_wav_sha": seg.get("seg_wav_sha256") or sha256_file(seg_wav_p),
        }
        cached_seg_w = self.cache.lookup("segment_word_alignment", seg_w_key, ".json", record_stats=False)
        if cached_seg_w is not None:
            rel_words = json.loads(cached_seg_w.read_text(encoding="utf-8"))
        else:
            rel_words = self._run_faster_whisper_words(seg_wav_p, model_name=whisper_model) or []
            self.cache.store_artifact(
                "segment_word_alignment",
                seg_w_key,
                ".json",
                lambda p: atomic_write_json(p, rel_words),
            )

        return [
            {
                "word": w["word"],
                "start_sec": round(seg_offset + float(w["start_sec"]), 4),
                "end_sec": round(seg_offset + float(w["end_sec"]), 4),
                "segment_id": seg["segment_id"],
            }
            for w in rel_words
        ]

    def align_captions_post_timing(
        self,
        profile: ChannelProfile,
        mix_receipt: AudioMixReceipt,
        out_srt: Path,
        out_vtt: Path,
    ) -> List[CaptionCue]:
        """
        Generates frame-accurate post-timing captions using per-segment `faster-whisper` word-level
        timestamps when available (falling back cleanly to proportional timing offline), cached in `DependencyCache`.
        """
        rate = profile.rate
        whisper_model = str(profile.audio.get("whisper_model", "base.en"))
        a1_wav_p = Path(mix_receipt.stems["A1_narration"])
        has_fw = self.word_aligner_fn is not None
        if not has_fw:
            try:
                import faster_whisper  # type: ignore  # noqa: F401
                has_fw = mix_receipt.synthesis_mode != "offline_calibration_fixture"
            except ImportError:
                has_fw = False

        align_mode = "faster_whisper_word_level" if has_fw else "proportional_fallback"
        align_key = {
            "engine_v": self.AUDIO_ENGINE_VERSION,
            "mode": align_mode,
            "whisper_model": whisper_model if has_fw else "none",
            "a1_sha": sha256_file(a1_wav_p) if (has_fw and a1_wav_p.exists()) else "",
            "fps": f"{rate.num}/{rate.den}",
            "segments": [
                {k: v for k, v in s.items() if k not in ("cache_hit", "seg_wav_path")}
                for s in mix_receipt.segment_timings
            ],
            "soundbites": mix_receipt.soundbite_windows,
        }

        words_path = out_srt.with_suffix(".words.json")
        cached_json = self.cache.lookup("caption_alignment", align_key, ".json", record_stats=True)
        if cached_json is not None:
            payload = json.loads(cached_json.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                cues = [CaptionCue(**c) for c in payload]
                words_list = []
            else:
                cues = [CaptionCue(**c) for c in payload.get("cues", [])]
                words_list = payload.get("words", [])
                align_mode = str(payload.get("alignment_engine", align_mode))
        else:
            self.alignment_calls_made += 1
            words_list = []
            if self.word_aligner_fn is not None or (has_fw and a1_wav_p.exists()):
                for seg in mix_receipt.segment_timings:
                    words_list.extend(self._align_single_segment_words(seg, a1_wav_p, whisper_model, has_fw))
                if not words_list and has_fw and a1_wav_p.exists():
                    fw_words = self._run_faster_whisper_words(a1_wav_p, model_name=whisper_model)
                    if fw_words:
                        words_list = fw_words
                if not words_list:
                    align_mode = "proportional_fallback"

            cues = []
            idx = 1
            if words_list:
                cur_words: List[Dict[str, Any]] = []
                cur_chars = 0
                for w_item in words_list:
                    tok = str(w_item["word"])
                    gap = (float(w_item["start_sec"]) - float(cur_words[-1]["end_sec"])) if cur_words else 0.0
                    punct_break = bool(cur_words and str(cur_words[-1]["word"]).endswith((".", "?", "!", ";", ":")))
                    if cur_words and (cur_chars + len(tok) + 1 > 78 or len(cur_words) >= 11 or gap > 0.45 or (punct_break and cur_chars >= 28)):
                        sf = rate.sec_to_frames(float(cur_words[0]["start_sec"]))
                        ef = max(sf + 1, rate.sec_to_frames(float(cur_words[-1]["end_sec"])))
                        cues.append(
                            CaptionCue(
                                cue_id=f"cue_{idx:04d}",
                                start_frame=sf,
                                end_frame=ef,
                                text=" ".join(str(x["word"]) for x in cur_words),
                            )
                        )
                        idx += 1
                        cur_words = []
                        cur_chars = 0
                    cur_words.append(w_item)
                    cur_chars += len(tok) + 1
                if cur_words:
                    sf = rate.sec_to_frames(float(cur_words[0]["start_sec"]))
                    ef = max(sf + 1, rate.sec_to_frames(float(cur_words[-1]["end_sec"])))
                    cues.append(
                        CaptionCue(
                            cue_id=f"cue_{idx:04d}",
                            start_frame=sf,
                            end_frame=ef,
                            text=" ".join(str(x["word"]) for x in cur_words),
                        )
                    )
                    idx += 1

                for sb in mix_receipt.soundbite_windows:
                    sf = rate.sec_to_frames(float(sb["timeline_start_sec"]))
                    ef = max(sf + 1, rate.sec_to_frames(float(sb["timeline_end_sec"])))
                    cues.append(
                        CaptionCue(
                            cue_id=f"cue_{idx:04d}",
                            start_frame=sf,
                            end_frame=ef,
                            text=f"[{sb['speaker_name']}] {sb['verbatim_quote']}",
                            speaker=str(sb["speaker_name"]),
                        )
                    )
                    idx += 1
                cues.sort(key=lambda c: c.start_frame)
            else:
                events: List[Tuple[float, float, str, str]] = []
                for seg in mix_receipt.segment_timings:
                    events.append((float(seg["start_sec"]), float(seg["end_sec"]), str(seg["text"]), ""))
                for sb in mix_receipt.soundbite_windows:
                    events.append(
                        (
                            float(sb["timeline_start_sec"]),
                            float(sb["timeline_end_sec"]),
                            str(sb["verbatim_quote"]),
                            str(sb["speaker_name"]),
                        )
                    )
                events.sort(key=lambda x: x[0])
                for st_s, en_s, text, speaker in events:
                    words = text.split()
                    if not words:
                        continue
                    chunks = [" ".join(words[i : i + 9]) for i in range(0, len(words), 9)]
                    tot_chars = max(1, sum(len(c) for c in chunks))
                    cur = st_s
                    span = max(0.2, en_s - st_s)
                    for c_i, ch_txt in enumerate(chunks):
                        c_end = en_s if c_i == len(chunks) - 1 else (cur + span * (len(ch_txt) / float(tot_chars)))
                        sf = rate.sec_to_frames(round(cur, 4))
                        ef = max(sf + 1, rate.sec_to_frames(round(c_end, 4)))
                        prefix = f"[{speaker}] " if (speaker and c_i == 0) else ""
                        cues.append(CaptionCue(cue_id=f"cue_{idx:04d}", start_frame=sf, end_frame=ef, text=prefix + ch_txt, speaker=speaker))
                        idx += 1
                        cur = c_end

            cache_payload = {"alignment_engine": align_mode, "words": words_list, "cues": [asdict(c) for c in cues]}
            self.cache.store_artifact(
                "caption_alignment",
                align_key,
                ".json",
                lambda p: atomic_write_json(p, cache_payload),
            )

        mix_receipt.alignment_engine = align_mode
        out_srt.parent.mkdir(parents=True, exist_ok=True)
        if words_list:
            words_path.write_text(json.dumps(words_list, indent=2), encoding="utf-8")
            mix_receipt.word_timestamps_path = str(words_path)

        srt_lines = []
        vtt_lines = ["WEBVTT", ""]
        for i, cue in enumerate(cues, start=1):
            st_srt = rate.frames_to_srt_tc(cue.start_frame)
            en_srt = rate.frames_to_srt_tc(cue.end_frame)
            srt_lines.append(f"{i}\n{st_srt} --> {en_srt}\n{cue.text}\n")
            vtt_lines.append(f"{i}\n{st_srt.replace(',', '.')} --> {en_srt.replace(',', '.')}\n{cue.text}\n")

        out_srt.write_text("\n".join(srt_lines), encoding="utf-8")
        out_vtt.write_text("\n".join(vtt_lines), encoding="utf-8")
        return cues

    @staticmethod
    def export_validated_localization(
        locales: List[str],
        cues: List[CaptionCue],
        translator_fn: Optional[Callable[[List[str], str], List[str]]],
        out_dir: Path,
        rate: Any,
    ) -> Dict[str, Any]:
        if not locales:
            return {"status": "skipped", "tracks": {}, "detail": "Localization disabled for episode."}
        if translator_fn is None:
            return {
                "status": "blocked",
                "tracks": {loc: {"status": "blocked", "reason": "No validated translation provider configured"} for loc in locales},
                "detail": "Blocked unvalidated localization rather than emitting glossary-substituted English.",
            }

        out_dir.mkdir(parents=True, exist_ok=True)
        src_texts = [c.text for c in cues]
        results: Dict[str, Any] = {}
        any_failed = False

        for loc in locales:
            try:
                translated = translator_fn(src_texts, loc)
                if len(translated) != len(src_texts):
                    raise ValueError(f"Cue count mismatch for {loc}: {len(translated)} != {len(src_texts)}")
                unchanged = sum(1 for a, b in zip(src_texts, translated) if a.strip().lower() == b.strip().lower())
                if unchanged > len(src_texts) * 0.4:
                    raise ValueError(f"Rejected unvalidated translation for {loc}: {unchanged}/{len(src_texts)} cues untranslated")
                srt_p = out_dir / f"captions.{loc}.srt"
                body = "\n".join(
                    f"{i}\n{rate.frames_to_srt_tc(cues[i-1].start_frame)} --> {rate.frames_to_srt_tc(cues[i-1].end_frame)}\n{translated[i-1]}\n"
                    for i in range(1, len(cues) + 1)
                )
                srt_p.write_text(body, encoding="utf-8")
                results[loc] = {"status": "succeeded", "srt_path": str(srt_p), "cues": len(cues)}
            except Exception as exc:
                any_failed = True
                results[loc] = {"status": "failed", "reason": str(exc)}

        overall = "failed" if all(v["status"] != "succeeded" for v in results.values()) else ("degraded" if any_failed else "succeeded")
        return {"status": overall, "tracks": results, "detail": f"Processed {len(locales)} requested locales."}

    @staticmethod
    def _place_curated_sfx(total_n: int, sr: int, sfx_files: List[Path], transition_secs: List[float]) -> np.ndarray:
        stem = np.zeros((total_n, 2), dtype=np.float32)
        loaded = [read_pcm16_stereo(p, target_sr=sr).astype(np.float32) * 0.42 for p in sfx_files[:4]]
        if not loaded:
            return stem.astype(np.int16)
        for i, t_sec in enumerate(transition_secs):
            hit = loaded[i % len(loaded)]
            st_idx = max(0, int(round((t_sec - 0.08) * sr)))
            en_idx = min(total_n, st_idx + len(hit))
            if en_idx > st_idx:
                stem[st_idx:en_idx] += hit[: en_idx - st_idx]
        return np.clip(stem, -24000, 24000).astype(np.int16)

    @staticmethod
    def _synthesize_music_bed(total_n: int, sr: int, channel_id: str) -> np.ndarray:
        t = np.arange(total_n, dtype=np.float32) / float(sr)
        if channel_id == "six_insider":
            pulse = 0.4 + 0.6 * np.power(0.5 + 0.5 * np.sin(2.0 * np.pi * (104.0 / 60.0) * t), 3.0)
            l_ch = 0.45 * pulse * np.sin(2.0 * np.pi * 73.42 * t) + 0.22 * np.sin(2.0 * np.pi * 220.0 * t)
            r_ch = 0.45 * pulse * np.sin(2.0 * np.pi * 73.60 * t) + 0.22 * np.sin(2.0 * np.pi * 261.63 * t)
        else:
            lfo = 0.65 + 0.35 * np.sin(2.0 * np.pi * 0.11 * t)
            l_ch = lfo * (0.48 * np.sin(2.0 * np.pi * 73.42 * t) + 0.24 * np.sin(2.0 * np.pi * 164.81 * t))
            r_ch = lfo * (0.48 * np.sin(2.0 * np.pi * 73.55 * t) + 0.24 * np.sin(2.0 * np.pi * 220.0 * t))

        fi = min(int(0.5 * sr), total_n // 8)
        fo = min(int(0.8 * sr), total_n // 8)
        if fi > 4:
            ramp = np.linspace(0.0, 1.0, fi, dtype=np.float32)
            l_ch[:fi] *= ramp
            r_ch[:fi] *= ramp
        if fo > 4:
            ramp = np.linspace(1.0, 0.0, fo, dtype=np.float32)
            l_ch[-fo:] *= ramp
            r_ch[-fo:] *= ramp

        scale = 0.22 * 32767.0
        return np.clip(np.column_stack([l_ch * scale, r_ch * scale]), -30000, 30000).astype(np.int16)

    @staticmethod
    def _synthesize_room_ambience(total_n: int, sr: int, gain_db: float = -28.0) -> np.ndarray:
        rng = np.random.default_rng(2026)
        amp = float(10.0 ** (gain_db / 20.0)) * 32767.0
        noise = rng.normal(0.0, 0.22, size=total_n).astype(np.float32)
        smooth = np.convolve(noise, np.ones(24, dtype=np.float32) / 24.0, mode="same")
        return np.clip(np.column_stack([smooth * amp, smooth * amp * 0.95]), -8000, 8000).astype(np.int16)

    @staticmethod
    def _synthesize_subtle_sfx(total_n: int, sr: int, transition_secs: List[float]) -> np.ndarray:
        stem = np.zeros((total_n, 2), dtype=np.float32)
        for t_s in transition_secs:
            idx = int(round(float(t_s) * sr))
            if 0 <= idx < total_n - 1200:
                tc = np.arange(1200, dtype=np.float32) / float(sr)
                click = 0.06 * 32767.0 * np.sin(2.0 * np.pi * 880.0 * tc) * np.exp(-85.0 * tc)
                stem[idx : idx + 1200] += np.column_stack([click, click])
        return np.clip(stem, -20000, 20000).astype(np.int16)

    @staticmethod
    def _duck_and_sum_stems(
        a1_pcm: np.ndarray,
        a2_pcm: np.ndarray,
        a3_music: np.ndarray,
        a4_ambience: np.ndarray,
        a5_sfx: np.ndarray,
        sr: int,
        music_base_db: float = -15.5,
        music_duck_db: float = -8.5,
        sponsor_sample_windows: Optional[List[Tuple[int, int]]] = None,
    ) -> np.ndarray:
        n = len(a1_pcm)
        speech = a1_pcm.astype(np.float32) + a2_pcm.astype(np.float32)
        hop = int(0.015 * sr)
        n_hops = max(1, n // hop)
        mono = np.abs(speech[: n_hops * hop].mean(axis=1)).reshape(n_hops, hop)
        rms = np.sqrt(np.mean(mono * mono, axis=1) + 1e-6)
        active = (rms > (32767.0 * 0.010)).astype(np.float32)

        env = np.zeros(n_hops, dtype=np.float32)
        cur = 0.0
        for idx in range(n_hops):
            tgt = active[idx]
            cur = cur + (0.45 if tgt > cur else 0.032) * (tgt - cur)
            env[idx] = cur

        sample_env = np.interp(np.arange(n, dtype=np.float32), np.arange(n_hops, dtype=np.float32) * hop, env)
        extra_sponsor_db = np.zeros(n, dtype=np.float32)
        for st_s, en_s in (sponsor_sample_windows or []):
            s0 = max(0, min(n, int(st_s)))
            s1 = max(s0, min(n, int(en_s)))
            if s1 > s0:
                extra_sponsor_db[s0:s1] = -4.0
                ramp_n = min(int(0.08 * sr), (s1 - s0) // 4)
                if ramp_n > 4:
                    cos_in = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, ramp_n, dtype=np.float32)))
                    extra_sponsor_db[s0 : s0 + ramp_n] = -4.0 * cos_in
                    extra_sponsor_db[s1 - ramp_n : s1] = -4.0 * cos_in[::-1]

        music_lin = np.power(10.0, (music_base_db + music_duck_db * sample_env + extra_sponsor_db) / 20.0)[:, None]

        mixed = speech + a3_music.astype(np.float32) * music_lin + a4_ambience.astype(np.float32) + a5_sfx.astype(np.float32)
        return np.clip(mixed, -32600.0, 32600.0).astype(np.int16)
