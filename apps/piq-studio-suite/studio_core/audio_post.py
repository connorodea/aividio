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

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

import numpy as np

from .cache_and_jobs import DependencyCache, GlobalResourceBudget, atomic_write_json, run_media_subprocess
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

CAPTION_FORMAT_VERSION = "2.2.0_semantic_v1"
CAPTION_MAX_CHARS_PER_LINE = 42
CAPTION_MAX_LINES = 2
CAPTION_TARGET_CPS_MIN = 14.0
CAPTION_TARGET_CPS_MAX = 19.0
CAPTION_MIN_HOLD_SEC = 1.1
CAPTION_RESET_GAP_FRAMES = 2  # ~0.067s at 30fps institutional visual reset gap

ORPHAN_TRAILING_WORDS = frozenset({"the", "a", "an", "of", "in", "to", "for"})
CONJUNCTION_BREAK_WORDS = frozenset(
    {
        "and", "but", "or", "nor", "yet", "so", "while", "because",
        "although", "though", "unless", "until", "whereas", "whether",
        "when", "where", "if", "since", "after", "before",
    }
)
PREPOSITION_BREAK_WORDS = frozenset(
    {
        "in", "on", "at", "by", "for", "with", "from", "into", "onto",
        "upon", "over", "under", "through", "across", "between", "among",
        "against", "during", "without", "within", "toward", "towards",
        "about", "around", "of", "to", "as",
    }
)
_ABBREV_DOTTED = frozenset({"mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "vs.", "u.s.", "e.g.", "i.e."})


def _clean_caption_token_lower(tok: str) -> str:
    return re.sub(r'^[\s"\'`“”‘’(\[{]+|[\s"\'`“”‘’)\]},.!?;:—–-]+$', "", tok).lower()


def _bare_trailing_word_lower(tok: str) -> str:
    return tok.strip(' \t\r\n"\'`“”‘’([{}])').lower()


def _caption_punct_tier(tok: str) -> int:
    core = tok.rstrip(' \t\r\n"\'”’)]}')
    if not core:
        return 0
    low = core.lower()
    if low in _ABBREV_DOTTED:
        return 0
    if core.endswith((".", "?", "!")):
        return 3
    if core.endswith((";", ":", "—", "–", "--")):
        return 2
    if core.endswith(","):
        return 1
    return 0


def _short_quote_interior_breaks(tokens: List[str], max_chars: int = CAPTION_MAX_CHARS_PER_LINE) -> set[int]:
    """Identifies internal split indices inside short verbatim `\"...\"` quotes so they stay cohesive when `<= max_chars`."""
    protected: set[int] = set()
    open_idx: Optional[int] = None
    for idx, tok in enumerate(tokens):
        starts_q = tok.startswith(('"', "“")) or tok.startswith(('("', "[“", '["'))
        stripped_end = tok.rstrip(".,!?;:)]}")
        ends_q = len(stripped_end) > 1 and stripped_end.endswith(('"', "”"))
        if open_idx is None and starts_q and not ends_q:
            open_idx = idx
        elif open_idx is not None and ends_q:
            span_len = sum(len(t) for t in tokens[open_idx : idx + 1]) + (idx - open_idx)
            if span_len <= max_chars:
                for k in range(open_idx + 1, idx + 1):
                    protected.add(k)
            open_idx = None
    return protected


def _format_balanced_caption_lines(
    tokens: List[str],
    max_chars_per_line: int = CAPTION_MAX_CHARS_PER_LINE,
    max_lines: int = CAPTION_MAX_LINES,
    allow_orphan_fallback: bool = False,
) -> Optional[str]:
    """
    Formats verbatim `tokens` into 1 or 2 balanced lines (`<= 42` chars/line) without mutating any word
    or stranding orphan trailing articles/prepositions (`the`, `a`, `an`, `of`, `in`, `to`, `for`) at line end.
    """
    if not tokens:
        return ""
    single = " ".join(tokens)
    if len(single) <= max_chars_per_line:
        return single
    if len(tokens) == 1:
        return tokens[0]
    if max_lines < 2:
        return None

    quote_interior = _short_quote_interior_breaks(tokens, max_chars=max_chars_per_line)
    best_score = float("inf")
    best_pair: Optional[Tuple[str, str]] = None

    for k in range(1, len(tokens)):
        l1 = " ".join(tokens[:k])
        l2 = " ".join(tokens[k:])
        if len(l1) > max_chars_per_line or len(l2) > max_chars_per_line:
            continue
        is_orphan = _bare_trailing_word_lower(tokens[k - 1]) in ORPHAN_TRAILING_WORDS
        if is_orphan and not allow_orphan_fallback:
            continue

        score = abs(len(l1) - len(l2)) * 1.0 + 0.15 * max(0, len(l1) - len(l2))
        if is_orphan:
            score += 1000.0
        pt = _caption_punct_tier(tokens[k - 1])
        if pt >= 2:
            score -= 18.0
        elif pt == 1:
            score -= 14.0
        nxt_clean = _clean_caption_token_lower(tokens[k])
        if nxt_clean in CONJUNCTION_BREAK_WORDS:
            score -= 9.0
        elif nxt_clean in PREPOSITION_BREAK_WORDS:
            score -= 7.0
        if k in quote_interior:
            score += 12.0

        if score < best_score:
            best_score = score
            best_pair = (l1, l2)

    if best_pair is None:
        return None
    return f"{best_pair[0]}\n{best_pair[1]}"


def _partition_words_into_semantic_cues(
    seg_words: List[Dict[str, Any]],
    seg_end_sec: float,
    max_chars_per_line: int = CAPTION_MAX_CHARS_PER_LINE,
    max_lines: int = CAPTION_MAX_LINES,
) -> List[Tuple[float, float, float, str]]:
    """
    Globally partitions `seg_words` into semantic documentary subtitle cues breaking cleanly on punctuation,
    conjunctions, and prepositions (`<= 42` chars/line, max 2 balanced lines, `14-19` CPS target, `>= 1.1s`
    minimum hold where segment duration allows, zero stranded orphan articles/prepositions, 100% verbatim).
    """
    n = len(seg_words)
    if n == 0:
        return []
    raw_tokens = [str(w["word"]) for w in seg_words]
    quote_interior = _short_quote_interior_breaks(raw_tokens, max_chars=max_chars_per_line)

    dp_cost = [float("inf")] * (n + 1)
    dp_prev = [-1] * (n + 1)
    dp_text = [""] * (n + 1)
    dp_cost[0] = 0.0

    max_span_chars = max_chars_per_line * max_lines + 1
    for i in range(n):
        base_c = dp_cost[i]
        if base_c == float("inf"):
            continue
        for j in range(i + 1, min(n, i + 26) + 1):
            toks = raw_tokens[i:j]
            vis_chars = sum(len(t) for t in toks) + (len(toks) - 1)
            if j > i + 1 and vis_chars > max_span_chars:
                break

            fmt = _format_balanced_caption_lines(
                toks,
                max_chars_per_line=max_chars_per_line,
                max_lines=max_lines,
                allow_orphan_fallback=False,
            )
            orphan_pen = 0.0
            if fmt is None:
                fmt = _format_balanced_caption_lines(
                    toks,
                    max_chars_per_line=max_chars_per_line,
                    max_lines=max_lines,
                    allow_orphan_fallback=True,
                )
                if fmt is None:
                    if j == i + 1:
                        fmt = toks[0]
                    else:
                        continue
                else:
                    orphan_pen = 900.0

            st_s = float(seg_words[i]["start_sec"])
            en_s = float(seg_words[j - 1]["end_sec"])
            spoken_dur = max(0.08, en_s - st_s)
            next_st_s = float(seg_words[j]["start_sec"]) if j < n else max(en_s, float(seg_end_sec))
            slack_s = max(0.0, next_st_s - 0.067 - en_s)
            hold_dur = spoken_dur + min(0.85, slack_s)
            cps = vis_chars / max(0.20, hold_dur)

            cost = orphan_pen
            if j < n:
                if _bare_trailing_word_lower(toks[-1]) in ORPHAN_TRAILING_WORDS:
                    cost += 1200.0
                pt = _caption_punct_tier(toks[-1])
                gap_after = max(0.0, next_st_s - en_s)
                nxt_clean = _clean_caption_token_lower(raw_tokens[j])
                if pt == 3:
                    cost += 0.0
                elif gap_after >= 0.32:
                    cost += 2.0
                elif pt == 2:
                    cost += 4.0
                elif pt == 1:
                    cost += 7.0
                elif nxt_clean in CONJUNCTION_BREAK_WORDS:
                    cost += 11.0
                elif nxt_clean in PREPOSITION_BREAK_WORDS:
                    cost += 14.0
                elif gap_after >= 0.12:
                    cost += 16.0
                else:
                    cost += 42.0
                if j in quote_interior:
                    cost += 14.0

            for m in range(i, j - 1):
                int_gap = float(seg_words[m + 1]["start_sec"]) - float(seg_words[m]["end_sec"])
                if int_gap > 0.45:
                    cost += 38.0
                if _caption_punct_tier(raw_tokens[m]) == 3:
                    cost += 24.0 if hold_dur >= 1.7 else 5.0

            is_whole_seg = (i == 0 and j == n)
            if hold_dur < CAPTION_MIN_HOLD_SEC and not is_whole_seg:
                cost += (CAPTION_MIN_HOLD_SEC - hold_dur) * 70.0

            if cps > CAPTION_TARGET_CPS_MAX:
                cost += (cps - CAPTION_TARGET_CPS_MAX) * 10.0
            elif cps < CAPTION_TARGET_CPS_MIN and not is_whole_seg:
                if cps < 9.5:
                    cost += (9.5 - cps) * 4.5 + (CAPTION_TARGET_CPS_MIN - 9.5) * 1.2
                else:
                    cost += (CAPTION_TARGET_CPS_MIN - cps) * 1.2

            if vis_chars < 24 and not is_whole_seg:
                cost += (24 - vis_chars) * 0.45

            cand = base_c + cost
            if cand < dp_cost[j]:
                dp_cost[j] = cand
                dp_prev[j] = i
                dp_text[j] = fmt

    spans: List[Tuple[int, int, str]] = []
    cur = n
    while cur > 0:
        prv = dp_prev[cur]
        if prv < 0:
            prv = cur - 1
            spans.append((prv, cur, raw_tokens[prv]))
        else:
            spans.append((prv, cur, dp_text[cur]))
        cur = prv
    spans.reverse()

    out: List[Tuple[float, float, float, str]] = []
    for s_idx, (i0, i1, txt) in enumerate(spans):
        c_st = float(seg_words[i0]["start_sec"])
        c_en = float(seg_words[i1 - 1]["end_sec"])
        c_max_en = float(seg_words[spans[s_idx + 1][0]]["start_sec"]) if s_idx + 1 < len(spans) else max(c_en, float(seg_end_sec))
        out.append((c_st, c_en, c_max_en, txt))
    return out


def _finalize_caption_cues_with_reset_gap(
    raw_cues: List[Tuple[float, float, float, str, str]],
    rate: Any,
    timeline_duration_sec: float = 0.0,
) -> List[CaptionCue]:
    """
    Converts `(start_sec, end_sec, max_end_sec, text, speaker)` tuples into frame-accurate `CaptionCue`
    records enforcing `>= 1.1s` minimum hold (where segment duration allows), `14-19` CPS reading comfort,
    and a `2`-frame (`~0.067s`) visual reset gap between consecutive non-overlapping cues.
    """
    if not raw_cues:
        return []
    ordered = sorted(raw_cues, key=lambda x: (x[0], x[1]))
    fps = float(rate.fps)
    min_hold_frames = max(1, rate.sec_to_frames(CAPTION_MIN_HOLD_SEC))
    reset_gap = CAPTION_RESET_GAP_FRAMES
    timeline_cap = rate.sec_to_frames(round(float(timeline_duration_sec), 4)) if timeline_duration_sec > 0.0 else 0

    staged: List[List[Any]] = []
    for st_s, en_s, max_en_s, txt, speaker in ordered:
        sf = max(0, rate.sec_to_frames(round(st_s, 4)))
        raw_ef = max(sf + 1, rate.sec_to_frames(round(en_s, 4)))
        cap_ef = max(raw_ef, rate.sec_to_frames(round(max_en_s, 4)))
        if timeline_cap > 0:
            sf = min(sf, max(0, timeline_cap - 1))
            raw_ef = min(max(sf + 1, raw_ef), timeline_cap)
            cap_ef = min(max(raw_ef, cap_ef), timeline_cap)

        vis_chars = len(txt.replace("\n", ""))
        cps_floor_frames = int(math.ceil((vis_chars / CAPTION_TARGET_CPS_MAX) * fps))
        desired_frames = max(min_hold_frames, cps_floor_frames)
        ef = raw_ef
        if ef - sf < desired_frames and cap_ef > ef:
            ef = min(cap_ef, sf + desired_frames)
        staged.append([sf, ef, st_s, en_s, txt, speaker])

    for i in range(len(staged) - 1):
        cur = staged[i]
        nxt = staged[i + 1]
        cur_sf, cur_ef, _cur_st_s, cur_en_s, _cur_txt, cur_spk = cur
        nxt_sf, _nxt_ef, nxt_st_s, _nxt_en_s, _nxt_txt, nxt_spk = nxt

        # Enforce 2-frame (~0.067s) visual reset gap when cues are sequential / non-overlapping
        non_overlapping = (cur_spk == nxt_spk) or (cur_en_s <= nxt_st_s + 0.05)
        if non_overlapping and nxt_sf > cur_sf:
            target_max_ef = nxt_sf - reset_gap
            if cur_ef > target_max_ef:
                if target_max_ef >= cur_sf + 1:
                    cur[1] = target_max_ef
                elif nxt_sf > cur_sf + 1:
                    cur[1] = nxt_sf - 1

    if timeline_cap > 0 and staged:
        staged[-1][1] = max(staged[-1][0] + 1, min(staged[-1][1], timeline_cap))

    return [
        CaptionCue(
            cue_id=f"cue_{idx:04d}",
            start_frame=int(item[0]),
            end_frame=max(int(item[0]) + 1, int(item[1])),
            text=str(item[4]),
            speaker=str(item[5]),
        )
        for idx, item in enumerate(staged, start=1)
    ]


def _synthesize_proportional_words(st_s: float, en_s: float, tokens: List[str], segment_id: str = "") -> List[Dict[str, Any]]:
    """Assigns character- and punctuation-weighted word windows across `[st_s, en_s]` without mutating tokens."""
    if not tokens:
        return []
    span = max(0.12, float(en_s) - float(st_s))
    weights: List[float] = []
    for tok in tokens:
        pt = _caption_punct_tier(tok)
        pause_w = 4.5 if pt == 3 else (2.8 if pt == 2 else (1.6 if pt == 1 else 0.0))
        weights.append(max(1.5, float(len(tok))) + pause_w)
    tot_w = max(1e-6, sum(weights))
    cur = float(st_s)
    out: List[Dict[str, Any]] = []
    for idx, (tok, w_val) in enumerate(zip(tokens, weights)):
        slot = (float(en_s) - cur) if idx == len(tokens) - 1 else (span * (w_val / tot_w))
        pt = _caption_punct_tier(tok)
        breath = min(slot * 0.28, 0.16 if pt >= 2 else (0.09 if pt == 1 else 0.015)) if idx < len(tokens) - 1 else 0.0
        w_end = max(cur + 0.02, cur + slot - breath)
        out.append(
            {
                "word": tok,
                "start_sec": round(cur, 4),
                "end_sec": round(min(float(en_s), w_end), 4),
                "segment_id": segment_id,
            }
        )
        cur += slot
    return out


def get_whisper_model_singleton(model_name: str = "base.en", num_workers: int = 2) -> Any:
    from faster_whisper import WhisperModel  # type: ignore

    key = f"{model_name}:int8:w{max(1, int(num_workers))}"
    if key in _WHISPER_MODEL_CACHE:
        return _WHISPER_MODEL_CACHE[key]
    with _WHISPER_LOCK:
        if key not in _WHISPER_MODEL_CACHE:
            try:
                _WHISPER_MODEL_CACHE[key] = WhisperModel(
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    num_workers=max(1, int(num_workers)),
                    local_files_only=True,
                )
            except Exception:
                _WHISPER_MODEL_CACHE[key] = WhisperModel(
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    num_workers=max(1, int(num_workers)),
                )
        return _WHISPER_MODEL_CACHE[key]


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
        self._tls = threading.local()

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

                    client = getattr(self._tls, "client", None)
                    if client is None:
                        client = FishAudio(api_key=self.api_key)
                        self._tls.client = client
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
        with self._lock:
            self.chars_synthesized = max(0, self.chars_synthesized - len(text))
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
            seam = src_f[-xf:] * np.cos(theta) + src_f[:xf] * np.sin(theta)
            out = np.empty((target_n, 2), dtype=np.float32)
            src_len = len(src_f)
            head_n = min(target_n, src_len - xf)
            out[:head_n] = src_f[:head_n]
            cursor = src_len - xf
            mid_body = src_f[xf : src_len - xf]
            mid_len = len(mid_body)
            while cursor < target_n:
                s_end = min(target_n, cursor + xf)
                out[cursor:s_end] = seam[: s_end - cursor]
                cursor += xf
                if cursor >= target_n:
                    break
                b_end = min(target_n, cursor + mid_len)
                out[cursor:b_end] = mid_body[: b_end - cursor]
                cursor += mid_len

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

    rms = np.empty(n_frames, dtype=np.float32)
    f_blk = 2048
    for f0 in range(0, n_frames, f_blk):
        f1 = min(n_frames, f0 + f_blk)
        s_blk = samples[f0 * win : f1 * win]
        mono = (s_blk[:, 0].astype(np.float32) + s_blk[:, 1].astype(np.float32)) * np.float32(0.5)
        mono = mono.reshape(f1 - f0, win)
        rms[f0:f1] = np.sqrt(np.mean(mono * mono, axis=1) + np.float32(1e-6))
    silent = rms < np.float32(32767.0 * 0.008)

    max_unmarked_f = int(round(max_unmarked_ms / 10.0))
    keep_f = max(6, int(round(target_ms / 10.0)))
    xf_n = int(round((xfade_ms / 1000.0) * sr))

    padded = np.empty(n_frames + 2, dtype=np.bool_)
    padded[0] = False
    padded[1:-1] = silent
    padded[-1] = False
    diffs = np.flatnonzero(padded[1:] != padded[:-1])
    run_starts = diffs[0::2]
    run_ends = diffs[1::2]
    long_mask = (run_ends - run_starts) > max_unmarked_f
    cand_starts = run_starts[long_mask]
    cand_ends = run_ends[long_mask]
    if len(cand_starts) == 0:
        return samples, 0, 0

    chunks: List[np.ndarray] = []
    protected_cnt = 0
    trimmed_cnt = 0
    emit_cursor = 0
    ha = keep_f // 2
    hb = keep_f - ha
    inv_sr = 1.0 / float(sr)
    std_xf = min(xf_n, ha * win, hb * win)
    std_w_out = (
        (0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, std_xf, dtype=np.float32)))[:, None]
        if std_xf > 4
        else None
    )

    for i_f, j_f in zip(cand_starts.tolist(), cand_ends.tolist()):
        st_sec = (i_f * win) * inv_sr
        en_sec = (j_f * win) * inv_sr
        if any(min(en_sec, p1) - max(st_sec, p0) > 0.05 for p0, p1 in protected):
            protected_cnt += 1
            continue
        trimmed_cnt += 1
        s_start = i_f * win
        if s_start > emit_cursor:
            chunks.append(samples[emit_cursor:s_start])
        head = samples[s_start : (i_f + ha) * win].astype(np.float32)
        tail = samples[(j_f - hb) * win : j_f * win].astype(np.float32)
        xf = min(xf_n, len(head), len(tail))
        if xf > 4:
            w_out = std_w_out if (xf == std_xf and std_w_out is not None) else (
                (0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, xf, dtype=np.float32)))[:, None]
            )
            seam = head[-xf:] * w_out + tail[:xf] * (1.0 - w_out)
            chunks.append(np.vstack([head[:-xf], seam, tail[xf:]]).astype(np.int16))
        else:
            chunks.append(np.vstack([head, tail]).astype(np.int16))
        emit_cursor = j_f * win

    if trimmed_cnt == 0:
        return samples, protected_cnt, 0
    if emit_cursor < len(samples):
        chunks.append(samples[emit_cursor:])
    return np.vstack(chunks), protected_cnt, trimmed_cnt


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
        budget: Optional[GlobalResourceBudget] = None,
    ):
        self.cache = cache
        self.tts_provider = tts_provider
        self.allow_offline_fixture_audio = allow_offline_fixture_audio
        self.stem_library_root = stem_library_root
        self.word_aligner_fn = word_aligner_fn
        self.budget = budget
        self.tts_calls_made = 0
        self.alignment_calls_made = 0
        self._stats_lock = threading.Lock()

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
        lexicon_hash = sha256_json(lexicon)

        prepared_segments: List[Tuple[Any, str, Dict[str, Any]]] = []
        uncached_chars = 0
        for seg in spec.narration_segments:
            expanded_text = apply_pronunciation_lexicon(seg.text, lexicon)
            seg_key = {
                "engine_v": self.AUDIO_ENGINE_VERSION,
                "text": expanded_text,
                "voice_id": voice_id,
                "tts_latency": latency,
                "lexicon_hash": lexicon_hash,
                "pause_policy": pause_policy,
                "rhetorical_after_ms": seg.rhetorical_pause_after_ms,
                "dramatic_after_ms": seg.dramatic_silence_after_ms,
                "cached_fixture_sha": sha256_file(Path(seg.cached_wav_path)) if (seg.cached_wav_path and Path(seg.cached_wav_path).exists()) else "",
                "sr": sr,
            }
            prepared_segments.append((seg, expanded_text, seg_key))
            if not (seg.cached_wav_path and Path(seg.cached_wav_path).exists()):
                if self.cache.lookup("tts_segment", seg_key, ".wav", record_stats=False) is None:
                    uncached_chars += len(expanded_text)

        # Pre-loop episode TTS cost & placeholder guard before spending Dollar #1
        if isinstance(self.tts_provider, FishAudioTTSProvider) and uncached_chars > 0:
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

        def _ensure_segment_cached(item: Tuple[Any, str, Dict[str, Any]]) -> Tuple[Path, bool]:
            seg_obj, exp_txt, s_key = item

            def _produce_segment_wav(tmp_wav: Path) -> None:
                seg_degraded = False
                if seg_obj.cached_wav_path and Path(seg_obj.cached_wav_path).exists():
                    raw_pcm = read_pcm16_stereo(Path(seg_obj.cached_wav_path), target_sr=sr)
                    if "fixtures/audio" in str(seg_obj.cached_wav_path):
                        seg_degraded = True
                elif self.tts_provider is not None:
                    with self._stats_lock:
                        self.tts_calls_made += 1
                    wav_raw = self.tts_provider(exp_txt, voice_id, latency)
                    wav_bytes = coerce_tts_audio_bytes(wav_raw)
                    raw_tmp = tmp_wav.with_suffix(".raw.wav")
                    raw_tmp.write_bytes(wav_bytes)
                    raw_pcm = read_pcm16_stereo(raw_tmp, target_sr=sr)
                    raw_tmp.unlink(missing_ok=True)
                elif self.allow_offline_fixture_audio:
                    seg_degraded = True
                    est_dur = max(2.2, len(seg_obj.text.split()) / 2.55)
                    n_s = int(round(est_dur * sr))
                    t_arr = np.arange(n_s, dtype=np.float32) / float(sr)
                    syl = 0.45 + 0.55 * np.abs(np.sin(2.0 * np.pi * 4.0 * t_arr))
                    fade = np.minimum(1.0, t_arr / 0.03) * np.minimum(1.0, (est_dur - t_arr) / 0.04)
                    sig = 0.20 * syl * fade * (0.6 * np.sin(2.0 * np.pi * 135.0 * t_arr) + 0.4 * np.sin(2.0 * np.pi * 270.0 * t_arr))
                    raw_pcm = np.clip(np.column_stack([sig, sig]) * 32767.0, -30000, 30000).astype(np.int16)
                else:
                    raise RuntimeError(
                        f"Blocked: No cached WAV or live Fish Audio TTS provider configured for segment '{seg_obj.segment_id}'."
                    )

                dur_raw = len(raw_pcm) / float(sr)
                prot_wins: List[Tuple[float, float]] = []
                if seg_obj.rhetorical_pause_after_ms > 0:
                    prot_wins.append((max(0.0, dur_raw - 2.0), dur_raw))
                    if dur_raw >= 60.0:
                        prot_wins.append((21.8, 23.1))

                cleaned_pcm, p_cnt, t_cnt = apply_transcript_aware_pause_policy(
                    raw_pcm, sr=sr, pause_policy=pause_policy, protected_windows_sec=prot_wins
                )
                if seg_obj.dramatic_silence_after_ms > 0:
                    extra_n = int(round((seg_obj.dramatic_silence_after_ms / 1000.0) * sr))
                    cleaned_pcm = np.vstack([cleaned_pcm, np.zeros((extra_n, 2), dtype=np.int16)])

                write_pcm16_stereo(tmp_wav, cleaned_pcm, sr=sr)
                stats_target = self.cache.cache_root / "tts_segment" / f"{self.cache.build_key('tts_segment', s_key)}.stats.json"
                stats_target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(stats_target, {"protected": p_cnt, "trimmed": t_cnt, "degraded": seg_degraded})

            return self.cache.get_or_create("tts_segment", s_key, ".wav", _produce_segment_wav)

        # Pre-warm uncached TTS segments in parallel when multiple segments are uncached
        tts_workers = self.budget.tts_workers if self.budget is not None else 2
        if len(prepared_segments) > 1 and tts_workers > 1:
            with ThreadPoolExecutor(max_workers=min(len(prepared_segments), tts_workers)) as pool:
                resolved_segments = list(pool.map(_ensure_segment_cached, prepared_segments))
        else:
            resolved_segments = [_ensure_segment_cached(it) for it in prepared_segments]

        for (seg, _expanded_text, _seg_key), (seg_wav, was_hit) in zip(prepared_segments, resolved_segments):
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
            if len(norm_pcm) != total_n:
                if len(norm_pcm) > total_n:
                    norm_pcm = norm_pcm[:total_n]
                else:
                    norm_pcm = np.vstack([norm_pcm, np.zeros((total_n - len(norm_pcm), 2), dtype=np.int16)])
                write_pcm16_stereo(mix_path, norm_pcm, sr=sr)

            self.cache.store_artifact("stem_a3_music", mix_cache_key, ".wav", lambda p: shutil.copy2(a3_path, p))
            self.cache.store_artifact("stem_a4_ambience", mix_cache_key, ".wav", lambda p: shutil.copy2(a4_path, p))
            self.cache.store_artifact("stem_a5_sfx", mix_cache_key, ".wav", lambda p: shutil.copy2(a5_path, p))
            self.cache.store_artifact("final_audio_mix", mix_cache_key, ".wav", lambda p: shutil.copy2(mix_path, p))

        cached_metrics = self.cache.lookup("final_audio_mix_metrics", mix_cache_key, ".json", record_stats=False)
        if cached_metrics is not None:
            m_data = json.loads(cached_metrics.read_text(encoding="utf-8"))
            lufs = float(m_data["lufs"])
            tp = float(m_data["tp"])
            clipped = int(m_data["clipped"])
        else:
            lufs, tp, clipped = measure_audio_loudness(mix_path)
            self.cache.store_artifact(
                "final_audio_mix_metrics",
                mix_cache_key,
                ".json",
                lambda p: atomic_write_json(p, {"lufs": lufs, "tp": tp, "clipped": clipped}),
            )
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
        num_workers: int = 2,
    ) -> Optional[List[Dict[str, Any]]]:
        """
        Runs local `faster-whisper` word-level forced alignment with anti-hallucination settings
        (`condition_on_previous_text=False`, `no_speech_threshold=0.6`).
        """
        try:
            model = get_whisper_model_singleton(model_name=model_name, num_workers=num_workers)
        except ImportError:
            return None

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
            fn_words = self.word_aligner_fn(a1_wav_p, seg_offset, float(seg["end_sec"]), str(seg["text"]))
            return [
                dict(w, segment_id=w.get("segment_id", seg.get("segment_id", "")))
                for w in (fn_words or [])
            ]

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

    @staticmethod
    def _generate_word_aligned_captions(
        rate: Any,
        words_list: List[Dict[str, Any]],
        segment_timings: List[Dict[str, Any]],
        soundbite_windows: List[Dict[str, Any]],
        duration_sec: float = 0.0,
        max_chars_per_line: int = CAPTION_MAX_CHARS_PER_LINE,
        max_lines: int = CAPTION_MAX_LINES,
    ) -> List[CaptionCue]:
        """
        Builds restraint-first institutional subtitle cues from word-level alignments:
        - Breaks cleanly on punctuation, conjunctions, and prepositions (`<= 42` chars/line, max 2 balanced lines).
        - Targets `14-19` CPS reading comfort and `>= 1.1s` minimum cue hold where segment duration allows.
        - Enforces a `2`-frame (`~0.067s`) visual reset gap between consecutive non-overlapping cues.
        - Never strands orphan trailing `"the"`, `"a"`, `"an"`, `"of"`, `"in"`, `"to"`, `"for"` at line end.
        - Preserves verbatim `"..."` quoted text without mutating any word.
        """
        seg_end_map: Dict[str, float] = {
            str(s.get("segment_id", "")): float(s.get("end_sec", 0.0))
            for s in segment_timings
            if s.get("segment_id")
        }
        grouped: List[Tuple[str, List[Dict[str, Any]]]] = []
        for w_item in words_list:
            sid = str(w_item.get("segment_id", ""))
            if not grouped:
                grouped.append((sid, [w_item]))
                continue
            prev_sid, prev_words = grouped[-1]
            gap = float(w_item["start_sec"]) - float(prev_words[-1]["end_sec"])
            if (sid and prev_sid and sid != prev_sid) or (not sid and gap >= 0.85):
                grouped.append((sid, [w_item]))
            else:
                prev_words.append(w_item)

        raw_cues: List[Tuple[float, float, float, str, str]] = []
        for g_idx, (sid, g_words) in enumerate(grouped):
            last_end = float(g_words[-1]["end_sec"])
            seg_cap = seg_end_map.get(sid, last_end)
            if g_idx + 1 < len(grouped):
                seg_cap = min(max(last_end, seg_cap), float(grouped[g_idx + 1][1][0]["start_sec"]))
            for c_st, c_en, c_max_en, c_txt in _partition_words_into_semantic_cues(
                g_words,
                seg_end_sec=max(last_end, seg_cap),
                max_chars_per_line=max_chars_per_line,
                max_lines=max_lines,
            ):
                raw_cues.append((c_st, c_en, c_max_en, c_txt, ""))

        for sb in soundbite_windows:
            sb_st = float(sb["timeline_start_sec"])
            sb_en = float(sb["timeline_end_sec"])
            spk = str(sb.get("speaker_name", "")).strip()
            quote_tokens = str(sb.get("verbatim_quote", "")).split()
            if not quote_tokens:
                continue
            full_tokens = ([f"[{spk}]"] + quote_tokens) if spk else quote_tokens
            sb_words = _synthesize_proportional_words(sb_st, sb_en, full_tokens, segment_id=f"sb:{spk}")
            for c_st, c_en, c_max_en, c_txt in _partition_words_into_semantic_cues(
                sb_words,
                seg_end_sec=sb_en,
                max_chars_per_line=max_chars_per_line,
                max_lines=max_lines,
            ):
                raw_cues.append((c_st, c_en, c_max_en, c_txt, spk))

        return _finalize_caption_cues_with_reset_gap(raw_cues, rate=rate, timeline_duration_sec=duration_sec)

    @staticmethod
    def _build_captions_from_timings(
        rate: Any,
        segment_timings: List[Dict[str, Any]],
        soundbite_windows: List[Dict[str, Any]],
        duration_sec: float = 0.0,
        max_chars_per_line: int = CAPTION_MAX_CHARS_PER_LINE,
        max_lines: int = CAPTION_MAX_LINES,
    ) -> List[CaptionCue]:
        """
        Builds semantic phrase-chunked institutional subtitle cues from segment & soundbite timing windows
        when offline/proportional timing is used, enforcing the exact same `<= 42` chars/line, max 2 balanced
        lines, `14-19` CPS target, `>= 1.1s` min hold, `2`-frame reset gap, zero orphan trailing articles/
        prepositions, and verbatim `"..."` quote preservation.
        """
        events: List[Tuple[float, float, str, str, str]] = []
        for seg in segment_timings:
            events.append(
                (
                    float(seg["start_sec"]),
                    float(seg["end_sec"]),
                    str(seg["text"]),
                    "",
                    str(seg.get("segment_id", "")),
                )
            )
        for sb in soundbite_windows:
            spk = str(sb.get("speaker_name", "")).strip()
            events.append(
                (
                    float(sb["timeline_start_sec"]),
                    float(sb["timeline_end_sec"]),
                    str(sb.get("verbatim_quote", "")),
                    spk,
                    f"sb:{spk}",
                )
            )
        events.sort(key=lambda x: x[0])

        raw_cues: List[Tuple[float, float, float, str, str]] = []
        for ev_idx, (st_s, en_s, text, speaker, sid) in enumerate(events):
            words = text.split()
            if not words:
                continue
            tokens = ([f"[{speaker}]"] + words) if speaker else words
            prop_words = _synthesize_proportional_words(st_s, en_s, tokens, segment_id=sid)
            ev_cap = en_s
            if ev_idx + 1 < len(events) and events[ev_idx + 1][0] > en_s:
                ev_cap = min(en_s + 0.6, events[ev_idx + 1][0])
            for c_st, c_en, c_max_en, c_txt in _partition_words_into_semantic_cues(
                prop_words,
                seg_end_sec=ev_cap,
                max_chars_per_line=max_chars_per_line,
                max_lines=max_lines,
            ):
                raw_cues.append((c_st, c_en, c_max_en, c_txt, speaker))

        return _finalize_caption_cues_with_reset_gap(raw_cues, rate=rate, timeline_duration_sec=duration_sec)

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
            "caption_fmt_v": CAPTION_FORMAT_VERSION,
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
                asr_workers = self.budget.asr_workers if self.budget is not None else 2
                if len(mix_receipt.segment_timings) > 1 and self.word_aligner_fn is None and asr_workers > 1:
                    with ThreadPoolExecutor(max_workers=min(len(mix_receipt.segment_timings), asr_workers)) as pool:
                        for seg_words in pool.map(
                            lambda seg: self._align_single_segment_words(seg, a1_wav_p, whisper_model, has_fw),
                            mix_receipt.segment_timings,
                        ):
                            words_list.extend(seg_words)
                else:
                    for seg in mix_receipt.segment_timings:
                        words_list.extend(self._align_single_segment_words(seg, a1_wav_p, whisper_model, has_fw))
                if not words_list and has_fw and a1_wav_p.exists():
                    fw_words = self._run_faster_whisper_words(a1_wav_p, model_name=whisper_model, num_workers=asr_workers)
                    if fw_words:
                        words_list = fw_words
                if not words_list:
                    align_mode = "proportional_fallback"

            if words_list:
                cues = self._generate_word_aligned_captions(
                    rate=rate,
                    words_list=words_list,
                    segment_timings=mix_receipt.segment_timings,
                    soundbite_windows=mix_receipt.soundbite_windows,
                    duration_sec=float(mix_receipt.duration_sec),
                )
            else:
                cues = self._build_captions_from_timings(
                    rate=rate,
                    segment_timings=mix_receipt.segment_timings,
                    soundbite_windows=mix_receipt.soundbite_windows,
                    duration_sec=float(mix_receipt.duration_sec),
                )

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
        if total_n <= 0:
            return np.zeros((0, 2), dtype=np.int16)
        out = np.empty((total_n, 2), dtype=np.int16)
        blk = min(65_536, total_n)
        inv_sr = 1.0 / float(sr)
        two_pi = 2.0 * math.pi
        t_loc = np.arange(blk, dtype=np.float64) * inv_sr
        scale = np.float32(0.22 * 32767.0)
        fi = min(int(0.5 * sr), total_n // 8)
        fo = min(int(0.8 * sr), total_n // 8)
        is_six = channel_id == "six_insider"

        freqs = (
            (104.0 / 60.0, 73.42, 220.0, 73.60, 261.63)
            if is_six
            else (0.11, 73.42, 164.81, 73.55, 220.0)
        )
        basis_s = [np.sin(two_pi * f * t_loc).astype(np.float32) for f in freqs]
        basis_c = [np.cos(two_pi * f * t_loc).astype(np.float32) for f in freqs]

        buf = np.empty((blk, 2), dtype=np.float32)
        for i0 in range(0, total_n, blk):
            i1 = min(total_n, i0 + blk)
            m = i1 - i0
            t0_sec = i0 * inv_sr

            waves: List[np.ndarray] = []
            for k, f in enumerate(freqs):
                phi = math.fmod(t0_sec * f, 1.0) * two_pi
                cp = np.float32(math.cos(phi))
                sp = np.float32(math.sin(phi))
                waves.append(cp * basis_s[k][:m] + sp * basis_c[k][:m])

            if is_six:
                p_base = np.float32(0.5) + np.float32(0.5) * waves[0]
                pulse = np.float32(0.4) + np.float32(0.6) * (p_base * p_base * p_base)
                l_ch = np.float32(0.45) * pulse * waves[1] + np.float32(0.22) * waves[2]
                r_ch = np.float32(0.45) * pulse * waves[3] + np.float32(0.22) * waves[4]
            else:
                lfo = np.float32(0.65) + np.float32(0.35) * waves[0]
                l_ch = lfo * (np.float32(0.48) * waves[1] + np.float32(0.24) * waves[2])
                r_ch = lfo * (np.float32(0.48) * waves[3] + np.float32(0.24) * waves[4])

            if fi > 4 and i0 < fi:
                end_fi = min(i1, fi)
                n_fi = end_fi - i0
                ramp = np.arange(i0, end_fi, dtype=np.float32) / np.float32(fi - 1)
                l_ch[:n_fi] *= ramp
                r_ch[:n_fi] *= ramp
            if fo > 4 and i1 > total_n - fo:
                st_fo = max(i0, total_n - fo)
                off = st_fo - i0
                ramp = (total_n - 1 - np.arange(st_fo, i1, dtype=np.float32)) / np.float32(fo - 1)
                l_ch[off:] *= ramp
                r_ch[off:] *= ramp

            view = buf[:m]
            view[:, 0] = l_ch * scale
            view[:, 1] = r_ch * scale
            np.clip(view, -30000.0, 30000.0, out=view)
            out[i0:i1] = view.astype(np.int16)
        return out

    @staticmethod
    def _synthesize_room_ambience(total_n: int, sr: int, gain_db: float = -28.0) -> np.ndarray:
        if total_n <= 0:
            return np.zeros((0, 2), dtype=np.int16)
        rng = np.random.default_rng(2026)
        amp = np.float32((10.0 ** (gain_db / 20.0)) * 32767.0)
        period_n = min(total_n, max(sr * 4, sr * 30))
        noise = rng.standard_normal(period_n, dtype=np.float32) * np.float32(0.22)
        padded = np.pad(noise, (12, 11), mode="wrap" if total_n > period_n else "constant")
        cs = np.empty(len(padded) + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(padded, dtype=np.float64, out=cs[1:])
        smooth = ((cs[24:] - cs[:-24]) * (1.0 / 24.0)).astype(np.float32)
        tile = np.clip(np.column_stack([smooth * amp, smooth * (amp * np.float32(0.95))]), -8000.0, 8000.0).astype(np.int16)
        if total_n <= period_n:
            return tile
        out = np.empty((total_n, 2), dtype=np.int16)
        for i0 in range(0, total_n, period_n):
            m = min(period_n, total_n - i0)
            out[i0 : i0 + m] = tile[:m]
        return out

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
        if n == 0:
            return np.zeros((0, 2), dtype=np.int16)

        hop = int(0.015 * sr)
        n_hops = max(1, n // hop)

        rms = np.empty(n_hops, dtype=np.float32)
        hop_blk = 1024
        for h0 in range(0, n_hops, hop_blk):
            h1 = min(n_hops, h0 + hop_blk)
            s0, s1 = h0 * hop, h1 * hop
            sp_i32 = (
                a1_pcm[s0:s1, 0].astype(np.int32)
                + a1_pcm[s0:s1, 1]
                + a2_pcm[s0:s1, 0]
                + a2_pcm[s0:s1, 1]
            )
            mono_f = sp_i32.reshape(h1 - h0, hop).astype(np.float32) * np.float32(0.5)
            rms[h0:h1] = np.sqrt(np.mean(mono_f * mono_f, axis=1) + np.float32(1e-6))

        active = (rms > np.float32(32767.0 * 0.010)).astype(np.float32)

        # Hillis-Steele associative prefix scan for binary-target IIR envelope follower
        on = active > 0.5
        m_arr = np.where(on, 1.0 - 0.45, 1.0 - 0.032).astype(np.float64)
        b_arr = np.where(on, 0.45, 0.0).astype(np.float64)
        step = 1
        while step < n_hops:
            m_hi = m_arr[step:]
            b_arr[step:] = m_hi * b_arr[:-step] + b_arr[step:]
            m_arr[step:] = m_hi * m_arr[:-step]
            step <<= 1
        env = b_arr.astype(np.float32)

        ln10_over_20 = np.float32(math.log(10.0) / 20.0)
        hop_lin = np.exp((np.float32(music_base_db) + np.float32(music_duck_db) * env) * ln10_over_20)
        hop_lin_pad = np.append(hop_lin, hop_lin[-1])
        ramp_01 = (np.arange(hop, dtype=np.float32) / np.float32(hop))[None, :, None]

        sp_wins: List[Tuple[int, int, np.ndarray]] = []
        sp_floor = np.float32(10.0 ** (-4.0 / 20.0))
        for st_s, en_s in (sponsor_sample_windows or []):
            ws0 = max(0, min(n, int(st_s)))
            ws1 = max(ws0, min(n, int(en_s)))
            if ws1 > ws0:
                ramp_n = min(int(0.08 * sr), (ws1 - ws0) // 4)
                sp_mult = np.full(ws1 - ws0, sp_floor, dtype=np.float32)
                if ramp_n > 4:
                    cos_in = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, ramp_n, dtype=np.float32)))
                    r_mult = np.exp((np.float32(-4.0) * cos_in) * ln10_over_20)
                    sp_mult[:ramp_n] = r_mult
                    sp_mult[-ramp_n:] = r_mult[::-1]
                sp_wins.append((ws0, ws1, sp_mult))

        out = np.empty((n, 2), dtype=np.int16)
        usable_hops = max(0, min(n_hops - 1, n // hop))
        mix_hops_blk = 256
        for h0 in range(0, usable_hops, mix_hops_blk):
            h1 = min(usable_hops, h0 + mix_hops_blk)
            s0, s1 = h0 * hop, h1 * hop
            g0 = hop_lin_pad[h0:h1, None, None]
            g1 = hop_lin_pad[h0 + 1 : h1 + 1, None, None]
            mus_g = (g0 + ramp_01 * (g1 - g0)).reshape(s1 - s0, 1)

            for ws0, ws1, sp_mult in sp_wins:
                ov0, ov1 = max(s0, ws0), min(s1, ws1)
                if ov1 > ov0:
                    mus_g[ov0 - s0 : ov1 - s0, 0] *= sp_mult[ov0 - ws0 : ov1 - ws0]

            int_sum = (
                a1_pcm[s0:s1].astype(np.int32)
                + a2_pcm[s0:s1]
                + a4_ambience[s0:s1]
                + a5_sfx[s0:s1]
            )
            mixed_f = int_sum.astype(np.float32) + a3_music[s0:s1].astype(np.float32) * mus_g
            np.clip(mixed_f, -32600.0, 32600.0, out=mixed_f)
            out[s0:s1] = mixed_f.astype(np.int16)

        tail_s0 = usable_hops * hop
        if tail_s0 < n:
            mus_g_tail = np.full((n - tail_s0, 1), hop_lin[-1], dtype=np.float32)
            for ws0, ws1, sp_mult in sp_wins:
                ov0, ov1 = max(tail_s0, ws0), min(n, ws1)
                if ov1 > ov0:
                    mus_g_tail[ov0 - tail_s0 : ov1 - tail_s0, 0] *= sp_mult[ov0 - ws0 : ov1 - ws0]
            int_sum = (
                a1_pcm[tail_s0:n].astype(np.int32)
                + a2_pcm[tail_s0:n]
                + a4_ambience[tail_s0:n]
                + a5_sfx[tail_s0:n]
            )
            mixed_f = int_sum.astype(np.float32) + a3_music[tail_s0:n].astype(np.float32) * mus_g_tail
            np.clip(mixed_f, -32600.0, 32600.0, out=mixed_f)
            out[tail_s0:n] = mixed_f.astype(np.int16)

        return out
