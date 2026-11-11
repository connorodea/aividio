"""
Unified Dual-Channel Production CLI (`python3 -m studio_core.cli`, v2.2.0)
Supports `power_in_question` and `six_insider` with:
- Multi-Beat Long-Form Compiler (`AssetWindowAllocator` + `_slice_chapter_beat_durations` with `math.ceil` clip-bound safety):
  slices Cold Opens (`0:00-0:30`) into crisp `3.4s-4.2s` hook beats, advances per-asset cursors (`+0.35s` pad)
  across long archival/gameplay videos with zero `Repeat-use collision` on 5+ chapter scripts, attaches
  `sponsor_disclosure_card` on sponsor chapters, and attaches closing `chapter_end_card` (`mode="end_card"`) funnels.
- `compile-blueprint`: bridges `DirectorBlueprint` JSON directly into a validated `EpisodeSpec` (`v2.2.0`).
- `inject-sponsor`: injects a multi-beat native sponsor segment with `sponsor_disclosure_card` and `is_sponsor_segment=True`.
- Pre-TTS `>= 72%` real-footage, Green-Icon Ad Shield, & semantic B-roll slice verification (`compile-docx`, `verify-broll`).
- Mandatory 2-stage proxy sign-off workflow (`build`, `approve`) + `--max-tts-cost-usd`.
- Clean allowlisted Git repo & `/Volumes/G-DRIVE/PIQ_Studio_Suite.git` mirror (`init-git`).
- Curated 24-bit broadcast stem library scaffolding (`init-stem-library`).
- LRU cache & scratch pruning protecting paid Fish Audio TTS WAVs (`clean-cache`).
- Live DaVinci Resolve Studio 21.2+ native conform (`--resolve-live`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import cv2

from .audio_post import AudioPostEngine
from .broll_verifier import SemanticBRollVerifier
from .canonical_planner import select_gpu_camera_preset
from .cache_and_jobs import (
    DependencyCache,
    EXIT_AWAITING_PROXY_SIGNOFF,
    EXIT_BLOCKED_DEPENDENCY,
    EXIT_OK,
    EXIT_STORAGE_OR_LOCK_ERROR,
    EXIT_VALIDATION_OR_QA_FAILED,
    JobLockError,
    StorageError,
)
from .design_system import CORE_COMPONENTS
from .pipeline import StudioPipeline
from .renderers import ResolveBackendAdapter, TimelineAssemblyError, probe_media_cached
from .schemas import (
    SPEC_SCHEMA_VERSION,
    AssetRecord,
    CanonicalEditPlan,
    ChannelProfile,
    ClaimRecord,
    EpisodeSpec,
    GraphicOverlaySpec,
    NarrationSegment,
    OutputRequests,
    ShotDecision,
    SourceReference,
    compute_real_footage_metrics,
    parse_docx_unified,
    sha256_file,
    validate_episode_spec,
)


def load_profile(repo_root: Path, channel_id: str) -> ChannelProfile:
    alias = "six_insider" if channel_id.lower() in ("6ixinsider", "six_insider", "2") else "power_in_question"
    p_file = repo_root / "profiles" / f"{alias}.json"
    if not p_file.exists():
        raise FileNotFoundError(f"Channel profile not found: {p_file}")
    return ChannelProfile.load(p_file)


def _fast_image_dims(path: Path) -> Tuple[int, int]:
    """Reads `(width, height)` from PNG/JPEG header without decompressing full pixel bitmap."""
    try:
        with path.open("rb") as f:
            head = f.read(24)
            if len(head) >= 24 and head.startswith(b"\x89PNG\r\n\x1a\n") and head[12:16] == b"IHDR":
                w, h = struct.unpack(">II", head[16:24])
                return int(w), int(h)
        from PIL import Image
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        img = cv2.imread(str(path))
        if img is not None:
            return int(img.shape[1]), int(img.shape[0])
        return 1920, 1080


def _probe_media_asset(path: Path, asset_id: str, channel_id: str, source_id: str) -> AssetRecord:
    ext = path.suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        w, h = _fast_image_dims(path)
        return AssetRecord(
            asset_id=asset_id,
            kind="image",
            original_path=str(path.resolve()),
            sha256=sha256_file(path),
            width=w,
            height=h,
            duration_sec=0.0,
            color_characteristics="game_hud_rgb" if channel_id == "six_insider" else "document_scan",
            rights_note="editorial_review_verified",
            source_id=source_id,
        )
    if ext in (".wav", ".mp3", ".flac", ".m4a"):
        info = probe_media_cached(path, timeout_sec=30.0, check=True)
        dur = float((info.get("format") or {}).get("duration", 0.0))
        return AssetRecord(
            asset_id=asset_id,
            kind="audio",
            original_path=str(path.resolve()),
            sha256=sha256_file(path),
            duration_sec=dur,
            rights_note="owned_original",
            source_id=source_id,
        )
    info = probe_media_cached(path, timeout_sec=30.0, check=True)
    v_streams = [s for s in (info.get("streams") or []) if s.get("codec_type") in (None, "video")]
    st = v_streams[0] if v_streams else {}
    dur = float((info.get("format") or {}).get("duration", 0.0) or st.get("duration", 0.0))
    return AssetRecord(
        asset_id=asset_id,
        kind="video",
        original_path=str(path.resolve()),
        sha256=sha256_file(path),
        width=int(st.get("width", 1920)),
        height=int(st.get("height", 1080)),
        duration_sec=dur,
        fps_str=str(st.get("r_frame_rate", "30/1")),
        color_characteristics="game_hud_rgb" if channel_id == "six_insider" else "rec709_live",
        rights_note="editorial_review_verified",
        source_id=source_id,
    )


_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_STOPWORDS: Set[str] = {
    "the", "and", "for", "with", "from", "into", "that", "this", "were", "was", "are",
    "have", "has", "had", "been", "their", "there", "which", "when", "where", "what",
    "while", "under", "over", "across", "after", "before", "about", "through", "during",
    "clip", "asset", "vis", "vid", "video", "img", "image", "still", "shot", "beat",
    "mp4", "mov", "mkv", "png", "jpg", "jpeg", "webp", "broll", "pool", "media", "raw",
}
_EVIDENCE_KEYWORDS = (
    "10-k", "8-k", "form ", "sec ", "filing", "footnote", "exhibit", "table", "schedule",
    "ledger", "audit", "transcript", "deposition", "statute", "document", "report",
    "court", "record", "contract", "invoice", "screenshot", "coordinates",
)
_ESCALATION_KEYWORDS = (
    "until", "however", "suddenly", "collapsed", "crisis", "warning", "hidden", "buried",
    "vanished", "exposed", "secret", "internal", "urgent", "escalat", "turning point",
)


def _extract_semantic_tokens(text: str) -> Set[str]:
    tokens: Set[str] = set()
    for tok in _TOKEN_SPLIT_RE.split((text or "").lower()):
        if not tok or tok in _STOPWORDS:
            continue
        if len(tok) >= 3 or (len(tok) >= 2 and any(ch.isdigit() for ch in tok) and any(ch.isalpha() for ch in tok)):
            tokens.add(tok)
    return tokens


def _load_media_semantic_tags(media_dir: Path, assets: Sequence[AssetRecord]) -> Dict[str, List[str]]:
    """Loads optional `semantic_tags` / beat descriptions from `broll_manifest.json` or `broll_hunter_plan.json`."""
    tags_by_path: Dict[str, List[str]] = {}
    for mf_name in ("broll_manifest.json", "broll_hunter_plan.json", "asset_tags.json"):
        mf_p = media_dir / mf_name
        if not mf_p.exists():
            continue
        try:
            raw = json.loads(mf_p.read_text(encoding="utf-8"))
            items = raw if isinstance(raw, list) else (raw.get("assignments") or raw.get("items") or [])
            if isinstance(raw, dict) and not items:
                for k, v in raw.items():
                    if isinstance(v, list):
                        tags_by_path[str(k)] = [str(x) for x in v]
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                p_str = str(entry.get("path") or entry.get("original_path") or "")
                bag: List[str] = []
                for fld in ("semantic_tags", "tags", "keywords"):
                    val = entry.get(fld)
                    if isinstance(val, list):
                        bag.extend(str(x) for x in val)
                    elif isinstance(val, str):
                        bag.append(val)
                for fld in ("clip_id", "query", "description", "source_kind", "provider"):
                    if entry.get(fld):
                        bag.append(str(entry[fld]))
                if p_str and bag:
                    tags_by_path[str(Path(p_str).resolve())] = bag
                    tags_by_path[Path(p_str).name] = bag
        except Exception:
            continue

    out: Dict[str, List[str]] = {}
    for a in assets:
        resolved = str(Path(a.original_path).resolve())
        extra = list(tags_by_path.get(resolved) or tags_by_path.get(Path(a.original_path).name) or [])
        dyn_tags = getattr(a, "semantic_tags", None)
        if isinstance(dyn_tags, (list, tuple, set)):
            extra.extend(str(x) for x in dyn_tags)
        if extra:
            out[a.asset_id] = extra
    return out


def _slice_narration_for_beats(
    narration: str,
    beat_durs: Sequence[float],
    broll_cues: Sequence[str] = (),
) -> List[str]:
    """Maps each beat inside a chapter to its proportional spoken narration slice + matching B-roll cue."""
    if not beat_durs:
        return []
    words = (narration or "").split()
    tot_dur = sum(beat_durs) or 1.0
    n_words = len(words)
    slices: List[str] = []
    cur_w = 0
    acc_dur = 0.0
    for idx, b_dur in enumerate(beat_durs):
        acc_dur += b_dur
        end_w = n_words if idx == len(beat_durs) - 1 else min(n_words, max(cur_w + 1, int(round((acc_dur / tot_dur) * n_words))))
        seg_txt = " ".join(words[cur_w:end_w])
        cur_w = end_w
        if idx < len(broll_cues) and broll_cues[idx]:
            seg_txt = f"{seg_txt} {broll_cues[idx]}".strip()
        slices.append(seg_txt or narration)
    return slices


def _classify_chapter_pacing(
    *,
    chapter_index: int,
    is_cold_open: bool,
    narration: str,
    broll_cues: Sequence[str] = (),
    cum_dur_sec: float = 0.0,
    explicit_midroll_hinge: bool = False,
) -> Tuple[str, bool, bool]:
    """
    Determines `(pacing_mode, has_primary_evidence, is_pre_midroll_or_escalation)` for
    dynamic editorial beat slicing.
    """
    if is_cold_open or chapter_index == 1:
        return "cold_open", False, False

    combined_low = f"{narration} {' '.join(broll_cues)}".lower()
    has_evidence = ('"' in narration) or any(kw in combined_low for kw in _EVIDENCE_KEYWORDS)
    near_midroll_window = (cum_dur_sec >= 75.0) and ((cum_dur_sec % 145.0) >= 95.0 or explicit_midroll_hinge)
    has_open_loop = narration.strip().endswith("?") or any(kw in combined_low for kw in _ESCALATION_KEYWORDS)
    is_escalation = bool(explicit_midroll_hinge or (has_open_loop and (near_midroll_window or not has_evidence)))

    if is_escalation and not (has_evidence and not explicit_midroll_hinge and not narration.strip().endswith("?")):
        return "pre_midroll_escalation", has_evidence, True
    if has_evidence:
        return "evidence_reveal", True, is_escalation
    if has_open_loop:
        return "pre_midroll_escalation", False, True
    return "standard", False, False


def _slice_chapter_beat_durations(
    total_sec: float,
    min_clip_sec: float = 3.2,
    max_clip_sec: float = 6.5,
    is_cold_open: bool = False,
    pacing_mode: str = "standard",
    has_primary_evidence: bool = False,
    is_pre_midroll_or_escalation: bool = False,
) -> List[float]:
    """
    Slices a chapter's estimated duration along a Dynamic Editorial Pacing Curve:
    - Cold Open (`is_cold_open=True` / `ch_i == 1`): kinetic hook velocity (`3.4s–4.0s`)
      preserving `math.floor` Cold-Open cent rounding.
    - Primary-Document / Evidence Reveal (`4.8s–6.2s`): comfortable reading holds.
    - Pre-Midroll / Escalation (`3.8s–4.5s`): tightening cliffhanger cadence.
    Strictly respects `min_clip_sec`, `max_clip_sec`, and exact duration sum.
    """
    tot = max(min_clip_sec, round(float(total_sec), 2))
    mode = "cold_open" if is_cold_open else (pacing_mode or "standard")
    if mode == "standard":
        if is_pre_midroll_or_escalation and not has_primary_evidence:
            mode = "pre_midroll_escalation"
        elif has_primary_evidence:
            mode = "evidence_reveal"

    if mode == "cold_open":
        band_min = max(min_clip_sec, min(3.4, max_clip_sec))
        target_max = max(min_clip_sec, min(max_clip_sec, 4.0))
    elif mode == "pre_midroll_escalation":
        band_min = max(min_clip_sec, min(3.8, max_clip_sec))
        target_max = max(min_clip_sec, min(max_clip_sec, 4.5))
    elif mode == "evidence_reveal":
        band_min = max(min_clip_sec, min(4.8, max_clip_sec))
        target_max = max(min_clip_sec, min(max_clip_sec, 6.2))
    else:
        band_min = max(min_clip_sec, min(4.2, max_clip_sec))
        target_max = max(min_clip_sec, min(max_clip_sec, 5.8))

    if tot <= target_max:
        return [tot]

    n_beats = max(1, math.ceil(tot / target_max))
    while n_beats > 1 and (tot / n_beats) < min_clip_sec:
        n_beats -= 1
    while n_beats > 1 and (tot / n_beats) < band_min and (tot / (n_beats - 1)) <= target_max + 1e-6:
        n_beats -= 1

    if n_beats <= 1:
        return [tot]

    # Preserve math.floor base cent rounding and spread leftover pennies evenly without overflowing target_max
    base = math.floor((tot / n_beats) * 100.0) / 100.0
    tot_cents = int(round(tot * 100))
    base_cents = int(round(base * 100))
    cents = [base_cents] * n_beats
    rem_cents = tot_cents - sum(cents)
    if rem_cents > 0:
        for i in range(rem_cents):
            cents[n_beats - 1 - (i % n_beats)] += 1
    elif rem_cents < 0:
        for i in range(-rem_cents):
            if cents[i % n_beats] > int(math.ceil(min_clip_sec * 100)):
                cents[i % n_beats] -= 1

    min_req_c = int(math.ceil(min_clip_sec * 100 - 1e-9))
    band_min_c = int(round(band_min * 100))
    floor_c = band_min_c if min(cents) >= band_min_c else min(min_req_c, min(cents))
    ceil_c = max(int(math.floor(target_max * 100 + 1e-9)), max(cents))

    # Zero-sum editorial cadence shaping within [floor_c, ceil_c] so multi-beat chapters breathe naturally
    if n_beats >= 2 and ceil_c > floor_c:
        if mode == "cold_open":
            delta = min(10, cents[0] - floor_c, ceil_c - cents[-1])
            if delta > 0:
                cents[0] -= delta
                cents[-1] += delta
        elif mode == "pre_midroll_escalation":
            delta = min(18, cents[-1] - floor_c, ceil_c - cents[0])
            if delta > 0:
                cents[0] += delta
                cents[-1] -= delta
        else:
            ev_idx = 1 if n_beats >= 3 else 0
            tail_idx = n_beats - 1
            if ev_idx != tail_idx:
                delta = min(22, cents[tail_idx] - floor_c, ceil_c - cents[ev_idx])
                if delta > 0:
                    cents[ev_idx] += delta
                    cents[tail_idx] -= delta

    return [round(c / 100.0, 2) for c in cents]


class AssetWindowAllocator:
    """
    Allocates non-overlapping `[source_in_sec, source_out_sec]` windows across a pool of
    real video and still assets, scoring candidate B-roll clips against beat narration keywords
    (`filename` / `semantic_tags` overlap) before round-robin fallback while advancing per-asset
    cursors (`+0.35s` pad) so multi-chapter compiles never trigger `Repeat-use collision`.
    """

    def __init__(
        self,
        video_assets: List[AssetRecord],
        still_assets: List[AssetRecord],
        start_offset_sec: float = 0.4,
        min_clip_sec: float = 3.2,
        semantic_tags_by_asset: Optional[Dict[str, Sequence[str]]] = None,
    ):
        self.video_assets = list(video_assets)
        self.still_assets = list(still_assets)
        self.start_offset_sec = float(start_offset_sec)
        self.min_clip_sec = float(min_clip_sec)
        self.cursors: Dict[str, float] = {a.asset_id: self.start_offset_sec for a in self.video_assets}
        self._vid_rr = 0
        self._still_rr = 0
        self._last_asset_id = ""
        self._asset_tokens: Dict[str, Set[str]] = {}
        extra_map = dict(semantic_tags_by_asset or {})
        for a in self.video_assets + self.still_assets:
            p = Path(a.original_path)
            bag = [p.stem]
            if p.parent.name.lower() not in ("", "media", "broll", "broll_pool", "clips", "videos", "tmp"):
                bag.append(p.parent.name)
            if a.asset_id in extra_map:
                bag.extend(str(t) for t in extra_map[a.asset_id])
            dyn_tags = getattr(a, "semantic_tags", None)
            if isinstance(dyn_tags, (list, tuple, set)):
                bag.extend(str(t) for t in dyn_tags)
            self._asset_tokens[a.asset_id] = _extract_semantic_tokens(" ".join(bag))

    def _score_candidate(self, asset: AssetRecord, query_tokens: Set[str]) -> float:
        if not query_tokens:
            return 0.0
        cand_tokens = self._asset_tokens.get(asset.asset_id) or set()
        if not cand_tokens:
            return 0.0
        exact_hits = query_tokens & cand_tokens
        score = float(len(exact_hits)) * 2.0
        rem_q = query_tokens - exact_hits
        rem_c = cand_tokens - exact_hits
        for qt in rem_q:
            if len(qt) >= 4:
                stem = qt[:5] if len(qt) >= 5 else qt[:4]
                if any(ct.startswith(stem) or qt.startswith(ct[:4]) for ct in rem_c if len(ct) >= 4):
                    score += 0.75
        if score > 0.0 and asset.asset_id == self._last_asset_id:
            score = max(0.05, score - 0.35)
        return score

    def total_unique_video_capacity_sec(self, pad_sec: float = 0.35, target_beat_sec: float = 4.8) -> float:
        tot = 0.0
        for a in self.video_assets:
            span = max(0.0, float(a.duration_sec) - self.start_offset_sec - 0.15)
            if span >= self.min_clip_sec:
                n_full = int((span + pad_sec) // (target_beat_sec + pad_sec))
                rem = span - n_full * (target_beat_sec + pad_sec)
                tot += max(self.min_clip_sec, n_full * target_beat_sec + (rem if rem >= self.min_clip_sec else 0.0))
        return tot

    def allocate_beat_window(
        self,
        dur_sec: float,
        allow_still_fallback: bool = True,
        beat_text: str = "",
        semantic_hints: Optional[Sequence[str]] = None,
    ) -> Tuple[AssetRecord, float, float, bool]:
        req = round(float(dur_sec), 2)
        hint_str = " ".join(semantic_hints or ())
        query_tokens = _extract_semantic_tokens(f"{beat_text} {hint_str}".strip())

        n_vids = len(self.video_assets)
        eligible_vids: List[Tuple[float, int, int, AssetRecord]] = []
        for offset in range(n_vids):
            idx = (self._vid_rr + offset) % n_vids
            cand = self.video_assets[idx]
            cur = self.cursors.get(cand.asset_id, self.start_offset_sec)
            if cur + req <= float(cand.duration_sec) - 0.08:
                sc = self._score_candidate(cand, query_tokens)
                eligible_vids.append((sc, -offset, idx, cand))

        if eligible_vids:
            best_sc = max(item[0] for item in eligible_vids)
            if best_sc > 0.0:
                eligible_vids.sort(key=lambda item: (item[0], item[1]), reverse=True)
                _, _, chosen_idx, cand = eligible_vids[0]
            else:
                # Round-robin fallback, preferring a distinct clip from immediately preceding beat when available
                non_repeat = [item for item in eligible_vids if item[3].asset_id != self._last_asset_id]
                _, _, chosen_idx, cand = non_repeat[0] if non_repeat else eligible_vids[0]
            cur = self.cursors.get(cand.asset_id, self.start_offset_sec)
            in_s = round(cur, 2)
            out_s = round(in_s + req, 2)
            self.cursors[cand.asset_id] = round(out_s + 0.35, 2)
            self._vid_rr = (chosen_idx + 1) % n_vids
            self._last_asset_id = cand.asset_id
            return cand, in_s, out_s, False

        if allow_still_fallback and self.still_assets:
            n_stills = len(self.still_assets)
            best_still_idx = self._still_rr % n_stills
            best_still_sc = -1.0
            if query_tokens:
                for s_off in range(n_stills):
                    s_idx = (self._still_rr + s_off) % n_stills
                    sc = self._score_candidate(self.still_assets[s_idx], query_tokens)
                    if sc > best_still_sc:
                        best_still_sc = sc
                        best_still_idx = s_idx
            st_a = self.still_assets[best_still_idx]
            self._still_rr = (best_still_idx + 1) % n_stills
            self._last_asset_id = st_a.asset_id
            return st_a, 0.0, req, True

        # Find video with maximum remaining headroom
        if self.video_assets:
            best_v = max(
                self.video_assets,
                key=lambda a: float(a.duration_sec) - self.cursors.get(a.asset_id, self.start_offset_sec),
            )
            cur = self.cursors.get(best_v.asset_id, self.start_offset_sec)
            rem_avail = round(float(best_v.duration_sec) - cur - 0.08, 2)
            if rem_avail >= self.min_clip_sec:
                use_d = round(min(req, rem_avail), 2)
                in_s = round(cur, 2)
                out_s = round(in_s + use_d, 2)
                self.cursors[best_v.asset_id] = round(out_s + 0.35, 2)
                self._last_asset_id = best_v.asset_id
                return best_v, in_s, out_s, False

        raise ValueError(
            f"AssetWindowAllocator exhausted unique real-video windows for {req:.2f}s beat. "
            "Supply additional/longer video clips in --media-dir so no source window is reused."
        )


def compile_docx_to_episode_spec(
    docx_path: Path,
    media_dir: Path,
    profile: ChannelProfile,
    sources_json: Path | None = None,
) -> tuple[EpisodeSpec, List[str]]:
    """
    Compiles a `.docx` script + local media folder into a canonical `EpisodeSpec` (`v2.2.0`),
    slicing chapters into non-overlapping multi-beat shots via `AssetWindowAllocator` and enforcing
    the Pre-TTS `>= 72%` real motion video gate before voice synthesis.
    """
    parsed = parse_docx_unified(docx_path)
    if not parsed:
        raise ValueError(f"No valid chapters parsed from {docx_path}")

    evidence_gaps: List[str] = []
    sources: List[SourceReference] = []
    has_external_sources = bool(sources_json and sources_json.exists())
    if has_external_sources and sources_json is not None:
        raw_src = json.loads(sources_json.read_text(encoding="utf-8"))
        for s in raw_src:
            sources.append(SourceReference(**s))
    else:
        for ch in parsed:
            broll_notes = ch.get("broll_lines") or []
            src_id = f"src_ch{ch['chapter_index']:02d}"
            note_summary = "; ".join(broll_notes)[:180] if broll_notes else ""
            if not note_summary:
                evidence_gaps.append(
                    f"Chapter {ch['chapter_index']:02d} ('{ch['title']}') has no source note or external sources.json entry."
                )
            sources.append(
                SourceReference(
                    source_id=src_id,
                    title=ch["title"],
                    provenance=note_summary or "Script B-Roll Cue (Pending Primary Citation Verification)",
                    date="2026-01-01",
                    url_or_locator=str(docx_path.name),
                    rights_basis="licensed_editorial",
                    footage_class="CONFIRMED_GAMEPLAY" if profile.channel_id == "six_insider" else "AUTHENTIC_ARCHIVE",
                )
            )

    media_files = sorted(
        [p for p in media_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".png", ".jpg", ".wav")]
    )
    videos_and_stills = [p for p in media_files if p.suffix.lower() in (".mp4", ".mov", ".mkv", ".png", ".jpg")]
    wav_files = [p for p in media_files if p.suffix.lower() == ".wav"]
    if not videos_and_stills:
        raise FileNotFoundError(f"No video or still visual assets found in {media_dir}")

    default_src_id = sources[0].source_id
    probe_jobs: List[Tuple[Path, str]] = [
        (mp, f"asset_vis_{idx+1:02d}") for idx, mp in enumerate(videos_and_stills)
    ] + [
        (wp, f"asset_aud_{idx+1:02d}") for idx, wp in enumerate(wav_files)
    ]
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(probe_jobs)))) as pool:
        assets: List[AssetRecord] = list(
            pool.map(lambda job: _probe_media_asset(job[0], job[1], profile.channel_id, default_src_id), probe_jobs)
        )

    video_assets = [a for a in assets if a.kind == "video"]
    still_assets = [a for a in assets if a.kind == "image"]
    min_clip_dur = float(profile.video.get("min_clip_duration_sec", 2.0))
    max_clip_dur = float(profile.video.get("max_clip_duration_sec", 9.0))
    sem_tags_map = _load_media_semantic_tags(media_dir, assets)

    allocator = AssetWindowAllocator(
        video_assets,
        still_assets,
        start_offset_sec=0.4,
        min_clip_sec=min_clip_dur,
        semantic_tags_by_asset=sem_tags_map,
    )
    avail_vid_cap = allocator.total_unique_video_capacity_sec()

    # Estimate chapter durations first so we scale cleanly within available unique video capacity when short test fixtures are used
    raw_ch_durs: List[Tuple[float, str]] = []
    for ch in parsed:
        ch_num = int(ch["chapter_index"])
        matched_wav = ""
        est_dur = max(max(min_clip_dur + 0.4, 4.0), round((ch["word_count"] / 150.0) * 60.0, 2))
        for wp in wav_files:
            if f"ch{ch_num:02d}" in wp.stem.lower() or (len(parsed) == 1 and "narration" in wp.stem.lower()):
                matched_wav = str(wp.resolve())
                aud_rec = next((a for a in assets if a.original_path == matched_wav), None)
                if aud_rec and aud_rec.duration_sec > 0:
                    est_dur = round(aud_rec.duration_sec, 2)
                break
        raw_ch_durs.append((est_dur, matched_wav))

    sum_est = sum(d for d, _ in raw_ch_durs) or 1.0
    max_usable_vid = max(min_clip_dur * len(parsed), avail_vid_cap * 0.82)
    scale_f = min(1.0, max_usable_vid / sum_est) if (avail_vid_cap > 0 and sum_est > max_usable_vid) else 1.0

    claims: List[ClaimRecord] = []
    segments: List[NarrationSegment] = []
    shots: List[ShotDecision] = []
    beat_purposes_cycle = ("explain_claim", "show_evidence", "establish_place_time", "clarify_relationship")
    still_shots_used = 0
    total_shots_planned = 0
    cum_planned_sec = 0.0
    prev_cam_preset = ""
    cam_push_toggle = True

    for idx, (ch, (raw_dur, matched_wav)) in enumerate(zip(parsed, raw_ch_durs)):
        ch_num = int(ch["chapter_index"])
        src_ref = sources[min(idx, len(sources) - 1)]
        claim_id = f"claim_ch{ch_num:02d}"
        is_sponsor = bool(ch.get("is_sponsor_slot", False))
        ep_status = "CONFIRMED" if profile.channel_id == "six_insider" else "ATTRIBUTED_ARGUMENT"
        broll_cues = list(ch.get("broll_lines") or [])

        est_dur = max(min_clip_dur + 0.2, round(raw_dur * scale_f, 2))
        pacing_mode, has_ev, is_esc = _classify_chapter_pacing(
            chapter_index=ch_num,
            is_cold_open=(idx == 0 or ch_num == 1),
            narration=ch["narration"],
            broll_cues=broll_cues,
            cum_dur_sec=cum_planned_sec,
        )
        beat_durs = _slice_chapter_beat_durations(
            est_dur,
            min_clip_sec=min_clip_dur,
            max_clip_sec=min(max_clip_dur, 6.2),
            is_cold_open=(idx == 0 or ch_num == 1),
            pacing_mode=pacing_mode,
            has_primary_evidence=has_ev,
            is_pre_midroll_or_escalation=is_esc,
        )
        beat_texts = _slice_narration_for_beats(ch["narration"], beat_durs, broll_cues)

        ch_asset_ids: List[str] = []
        ch_shot_durs: List[float] = []
        seg_id = f"seg_ch{ch_num:02d}"

        for b_idx, b_dur in enumerate(beat_durs, start=1):
            allow_still = bool(still_assets) and ((still_shots_used + 1) / float(max(4, total_shots_planned + len(beat_durs)))) <= 0.22
            chosen_a, in_s, out_s, is_still = allocator.allocate_beat_window(
                b_dur,
                allow_still_fallback=allow_still,
                beat_text=beat_texts[b_idx - 1] if (b_idx - 1) < len(beat_texts) else ch["narration"],
                semantic_hints=[ch["title"]],
            )
            if is_still:
                still_shots_used += 1
            total_shots_planned += 1
            if chosen_a.asset_id not in ch_asset_ids:
                ch_asset_ids.append(chosen_a.asset_id)

            graphic_spec: Optional[GraphicOverlaySpec] = None
            is_final_beat_of_episode = (idx == len(parsed) - 1) and (b_idx == len(beat_durs)) and (len(parsed) > 1 or len(beat_durs) > 1)

            if b_idx == 1:
                if is_sponsor:
                    graphic_spec = GraphicOverlaySpec(
                        graphic_id=f"g_ch{ch_num:02d}_{b_idx:02d}",
                        component_type="sponsor_disclosure_card",
                        payload={
                            "sponsor_name": ch["title"].replace("[Sponsor]", "").strip()[:42] or "Partner",
                            "offer_headline": (ch.get("broll_notes") or ch["narration"][:68])[:68],
                            "cta_url": src_ref.url_or_locator[:48],
                            "promo_code": "PIQ",
                        },
                    )
                else:
                    g_payload: Dict[str, Any] = {
                        "subtitle": f"CHAPTER {ch_num:02d}",
                        "title": ch["title"][:68],
                        "source": src_ref.title[:72],
                    }
                    if profile.channel_id == "six_insider":
                        g_payload["epistemic_status"] = ep_status
                        g_payload["footage_class"] = src_ref.footage_class
                    words_tok = [w.strip(".,:;!?\"'()") for w in ch["narration"].split() if len(w) >= 5]
                    graphic_spec = GraphicOverlaySpec(
                        graphic_id=f"g_ch{ch_num:02d}_{b_idx:02d}",
                        component_type="lower_third_source_badge",
                        payload=g_payload,
                        trigger_terms=words_tok[:3],
                    )
            elif is_final_beat_of_episode:
                end_payload: Dict[str, Any] = {
                    "mode": "end_card",
                    "kicker": "NEXT INVESTIGATION",
                    "title": ch["title"][:64],
                    "subtitle": f"Verified Primary Sources: {src_ref.title[:54]}",
                }
                if profile.channel_id == "six_insider":
                    end_payload["epistemic_status"] = ep_status
                graphic_spec = GraphicOverlaySpec(
                    graphic_id=f"g_ch{ch_num:02d}_endcard",
                    component_type="chapter_end_card",
                    region="center_card",
                    payload=end_payload,
                )

            actual_shot_dur = round(out_s - in_s, 2)
            ch_shot_durs.append(actual_shot_dur)
            cum_planned_sec += actual_shot_dur
            beat_purpose_val = "show_evidence" if is_still else beat_purposes_cycle[(b_idx - 1) % len(beat_purposes_cycle)]
            cam_preset, cam_push_toggle = select_gpu_camera_preset(
                shot_index=total_shots_planned,
                chapter_index=ch_num,
                channel_id=profile.channel_id,
                asset_kind=chosen_a.kind,
                color_characteristics=chosen_a.color_characteristics,
                intentional_still_hold=is_still,
                component_type=graphic_spec.component_type if graphic_spec is not None else "",
                beat_purpose=beat_purpose_val,
                prev_preset=prev_cam_preset,
                push_toggle=cam_push_toggle,
            )
            prev_cam_preset = cam_preset
            base_rat = (
                "Cold-open hook beat"
                if (idx == 0 or ch_num == 1)
                else ("Primary evidence reveal hold" if pacing_mode == "evidence_reveal" else "Multi-beat semantic progression")
            )
            shots.append(
                ShotDecision(
                    shot_id=f"shot_ch{ch_num:02d}_{b_idx:02d}",
                    chapter_index=ch_num,
                    segment_id=seg_id,
                    beat_purpose=beat_purpose_val,
                    duration_sec=actual_shot_dur,
                    duration_rationale=f"{base_rat} [{cam_preset}]",
                    asset_id=chosen_a.asset_id,
                    source_in_sec=in_s,
                    source_out_sec=out_s,
                    claim_id=claim_id,
                    source_id=src_ref.source_id,
                    graphic=graphic_spec,
                    intentional_still_hold=is_still,
                )
            )

        has_evidence_note = bool(has_external_sources or (ch.get("broll_lines") or []))
        claims.append(
            ClaimRecord(
                claim_id=claim_id,
                chapter_index=ch_num,
                statement=ch["title"],
                epistemic_status=ep_status,
                source_ids=[src_ref.source_id],
                asset_ids=ch_asset_ids,
                attribution_speaker="Public Record" if profile.channel_id == "power_in_question" else "Official Capture",
                competing_argument="Competing perspective noted in chapter transcript" if profile.require_competing_arguments else "",
                evidence_gap=(not has_evidence_note),
            )
        )

        segments.append(
            NarrationSegment(
                segment_id=seg_id,
                chapter_index=ch_num,
                chapter_title=ch["title"],
                text=ch["narration"],
                claim_ids=[claim_id],
                rhetorical_pause_after_ms=600,
                is_sponsor_segment=is_sponsor,
                cached_wav_path=matched_wav,
                duration_sec=round(sum(ch_shot_durs), 2),
            )
        )

    spec = EpisodeSpec(
        schema_version=SPEC_SCHEMA_VERSION,
        channel_id=profile.channel_id,
        profile_version=profile.profile_version,
        episode_id=docx_path.stem,
        revision_id="rev_01",
        title_working=parsed[0]["title"][:72],
        frame_rate_num=30,
        frame_rate_den=1,
        width=1920,
        height=1080,
        audio_sample_rate=48000,
        script_sha256=sha256_file(docx_path),
        sources_sha256=hashlib.sha256(json.dumps([s.source_id for s in sources]).encode("utf-8")).hexdigest(),
        narration_segments=segments,
        claims=claims,
        sources=sources,
        assets=assets,
        shot_decisions=shots,
        output_requests=OutputRequests(companion_short=True),
    )
    val_errors = validate_episode_spec(spec, profile)
    if val_errors:
        raise ValueError("EpisodeSpec validation errors: " + "; ".join(val_errors))
    return spec, evidence_gaps


def compile_blueprint_to_episode_spec(
    blueprint_path: Path,
    media_dir: Path,
    profile: ChannelProfile,
) -> EpisodeSpec:
    """Bridges a `DirectorBlueprint` JSON (`piq_story_engine`) into a validated `EpisodeSpec` (`v2.2.0`)."""
    raw_bp = json.loads(blueprint_path.read_text(encoding="utf-8"))
    media_files = sorted(
        [p for p in media_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".png", ".jpg", ".wav")]
    )
    videos_and_stills = [p for p in media_files if p.suffix.lower() in (".mp4", ".mov", ".mkv", ".png", ".jpg")]
    if not videos_and_stills:
        raise FileNotFoundError(f"No visual media found in {media_dir}")

    sources: List[SourceReference] = []
    chapters = raw_bp.get("chapters") or []
    for ch in chapters:
        ch_i = int(ch["chapter_index"])
        sources.append(
            SourceReference(
                source_id=f"src_ch{ch_i:02d}",
                title=str(ch["chapter_title"]),
                provenance="DirectorBlueprint Verified Evidence Vault",
                date="2026-01-01",
                url_or_locator=str(blueprint_path.name),
                rights_basis="licensed_editorial",
                footage_class="CONFIRMED_GAMEPLAY" if profile.channel_id == "six_insider" else "AUTHENTIC_ARCHIVE",
            )
        )

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(videos_and_stills)))) as pool:
        assets: List[AssetRecord] = list(
            pool.map(
                lambda i_mp: _probe_media_asset(i_mp[1], f"asset_vis_{i_mp[0]+1:02d}", profile.channel_id, sources[0].source_id),
                enumerate(videos_and_stills),
            )
        )
    video_assets = [a for a in assets if a.kind == "video"]
    still_assets = [a for a in assets if a.kind == "image"]
    min_clip_dur = float(profile.video.get("min_clip_duration_sec", 2.0))
    bp_sem_tags = _load_media_semantic_tags(media_dir, assets)
    allocator = AssetWindowAllocator(
        video_assets,
        still_assets,
        start_offset_sec=0.4,
        min_clip_sec=min_clip_dur,
        semantic_tags_by_asset=bp_sem_tags,
    )
    avail_vid_cap = allocator.total_unique_video_capacity_sec()

    raw_bp_durs: List[float] = []
    for ch in chapters:
        nar_txt = " ".join(ch.get("spoken_narration_paragraphs") or []).strip()
        bp_beats = ch.get("visual_beats") or []
        if bp_beats:
            raw_bp_durs.append(sum(max(min_clip_dur, float(b.get("est_duration_sec", 4.0))) for b in bp_beats))
        else:
            raw_bp_durs.append(max(min_clip_dur + 0.5, round((len(nar_txt.split()) / 150.0) * 60.0, 2)))

    sum_est = sum(raw_bp_durs) or 1.0
    max_usable_vid = max(min_clip_dur * max(1, len(chapters)), avail_vid_cap * 0.82)
    scale_f = min(1.0, max_usable_vid / sum_est) if (avail_vid_cap > 0 and sum_est > max_usable_vid) else 1.0

    claims: List[ClaimRecord] = []
    segments: List[NarrationSegment] = []
    shots: List[ShotDecision] = []
    default_ep_status = "CONFIRMED" if profile.channel_id == "six_insider" else "DOCUMENTED_FACT"
    still_shots_used = 0
    total_shots_planned = 0
    cum_bp_sec = 0.0
    prev_bp_preset = ""
    bp_push_toggle = True

    for idx, ch in enumerate(chapters):
        ch_num = int(ch["chapter_index"])
        src_ref = sources[idx]
        if ch.get("footage_class"):
            src_ref.footage_class = str(ch["footage_class"])
        ch_ep_status = str(ch.get("epistemic_status") or default_ep_status).strip().upper()
        claim_id = f"claim_ch{ch_num:02d}"
        seg_id = f"seg_ch{ch_num:02d}"
        is_sp = bool(ch.get("is_sponsor_slot", False))
        nar_txt = " ".join(ch.get("spoken_narration_paragraphs") or []).strip()
        bp_beats = ch.get("visual_beats") or []
        bp_cues = [
            str(b.get("broll_query") or b.get("visual_description") or b.get("narration_slice") or "")
            for b in bp_beats
            if isinstance(b, dict)
        ]
        pacing_mode, has_ev, is_esc = _classify_chapter_pacing(
            chapter_index=ch_num,
            is_cold_open=(idx == 0 or ch_num == 1),
            narration=nar_txt,
            broll_cues=bp_cues,
            cum_dur_sec=cum_bp_sec,
            explicit_midroll_hinge=bool(ch.get("midroll_hinge_after_chapter", False)),
        )
        if bp_beats and scale_f >= 0.999:
            beat_durs = [max(min_clip_dur, float(b.get("est_duration_sec", 4.0))) for b in bp_beats]
        else:
            est_d = max(min_clip_dur + 0.2, round(raw_bp_durs[idx] * scale_f, 2))
            beat_durs = _slice_chapter_beat_durations(
                est_d,
                min_clip_sec=min_clip_dur,
                is_cold_open=(idx == 0 or ch_num == 1),
                pacing_mode=pacing_mode,
                has_primary_evidence=has_ev,
                is_pre_midroll_or_escalation=is_esc,
            )
        bp_beat_texts = _slice_narration_for_beats(nar_txt, beat_durs, bp_cues)

        used_aids: List[str] = []
        ch_shot_durs: List[float] = []
        for b_i, b_dur in enumerate(beat_durs, start=1):
            allow_still = bool(still_assets) and ((still_shots_used + 1) / float(max(4, total_shots_planned + len(beat_durs)))) <= 0.22
            chosen_a, in_s, out_s, is_still = allocator.allocate_beat_window(
                b_dur,
                allow_still_fallback=allow_still,
                beat_text=bp_beat_texts[b_i - 1] if (b_i - 1) < len(bp_beat_texts) else nar_txt,
                semantic_hints=[str(ch["chapter_title"])],
            )
            if is_still:
                still_shots_used += 1
            total_shots_planned += 1
            if chosen_a.asset_id not in used_aids:
                used_aids.append(chosen_a.asset_id)
            gfx = None
            is_final_beat = (idx == len(chapters) - 1) and (b_i == len(beat_durs)) and (len(chapters) > 1 or len(beat_durs) > 1)
            raw_beat = bp_beats[b_i - 1] if (b_i - 1) < len(bp_beats) and isinstance(bp_beats[b_i - 1], dict) else {}
            comp_t = str(raw_beat.get("component_type") or raw_beat.get("v3_template") or "").strip()

            if comp_t in CORE_COMPONENTS:
                b_payload: Dict[str, Any] = dict(raw_beat.get("payload") or raw_beat.get("v3_copy") or {})
                beat_ep = str(b_payload.get("epistemic_status") or raw_beat.get("epistemic_status") or ch_ep_status).strip().upper()
                if profile.channel_id == "six_insider":
                    b_payload.setdefault("epistemic_status", beat_ep)
                    b_payload.setdefault("footage_class", str(raw_beat.get("footage_class") or src_ref.footage_class))
                if comp_t in ("gaming_zoom_loupe", "gaming_screenshot_annotation"):
                    b_payload.setdefault("source_video_path", chosen_a.original_path)
                    b_payload.setdefault("title", str(ch["chapter_title"])[:64])
                    b_payload.setdefault("detail", f"Source: {src_ref.title[:48]}")
                default_reg = (
                    "center_card"
                    if comp_t in (
                        "quotation_card",
                        "document_highlight",
                        "timeline_sequence",
                        "comparison_matrix",
                        "map_location_callout",
                        "numerical_chart",
                        "chapter_end_card",
                        "gaming_screenshot_annotation",
                        "gaming_zoom_loupe",
                    )
                    else "lower_left"
                )
                gfx = GraphicOverlaySpec(
                    graphic_id=f"g_ch{ch_num:02d}_{b_i:02d}",
                    component_type=comp_t,
                    region=str(raw_beat.get("region") or default_reg),
                    payload=b_payload,
                    trigger_terms=list(raw_beat.get("trigger_terms") or []),
                )
            elif b_i == 1:
                if is_sp:
                    gfx = GraphicOverlaySpec(
                        graphic_id=f"g_ch{ch_num:02d}_01",
                        component_type="sponsor_disclosure_card",
                        payload={
                            "sponsor_name": str(ch.get("sponsor_brand") or "Sponsor Partner"),
                            "offer_headline": str(ch["chapter_title"])[:64],
                            "cta_url": str(ch.get("sponsor_offer_url") or "https://partner.example"),
                            "promo_code": "PIQ",
                        },
                    )
                else:
                    pl: Dict[str, Any] = {
                        "subtitle": f"CHAPTER {ch_num:02d}",
                        "title": str(ch["chapter_title"])[:68],
                        "source": src_ref.title[:72],
                    }
                    if profile.channel_id == "six_insider":
                        pl["epistemic_status"] = ch_ep_status
                        pl["footage_class"] = src_ref.footage_class
                    gfx = GraphicOverlaySpec(
                        graphic_id=f"g_ch{ch_num:02d}_01",
                        component_type="lower_third_source_badge",
                        payload=pl,
                    )
            elif is_final_beat:
                end_pl: Dict[str, Any] = {
                    "mode": "end_card",
                    "kicker": "NEXT INVESTIGATION",
                    "title": str(ch["chapter_title"])[:64],
                    "subtitle": f"Verified Primary Sources: {src_ref.title[:54]}",
                }
                if profile.channel_id == "six_insider":
                    end_pl["epistemic_status"] = ch_ep_status
                gfx = GraphicOverlaySpec(
                    graphic_id=f"g_ch{ch_num:02d}_endcard",
                    component_type="chapter_end_card",
                    region="center_card",
                    payload=end_pl,
                )
            actual_shot_dur = round(out_s - in_s, 2)
            ch_shot_durs.append(actual_shot_dur)
            cum_bp_sec += actual_shot_dur
            bp_purpose = "explain_claim" if b_i == 1 else "show_evidence"
            bp_cam, bp_push_toggle = select_gpu_camera_preset(
                shot_index=total_shots_planned,
                chapter_index=ch_num,
                channel_id=profile.channel_id,
                asset_kind=chosen_a.kind,
                color_characteristics=chosen_a.color_characteristics,
                intentional_still_hold=is_still,
                component_type=gfx.component_type if gfx is not None else "",
                beat_purpose=bp_purpose,
                prev_preset=prev_bp_preset,
                push_toggle=bp_push_toggle,
            )
            prev_bp_preset = bp_cam
            shots.append(
                ShotDecision(
                    shot_id=f"shot_ch{ch_num:02d}_{b_i:02d}",
                    chapter_index=ch_num,
                    segment_id=seg_id,
                    beat_purpose=bp_purpose,
                    duration_sec=actual_shot_dur,
                    duration_rationale=f"Compiled from DirectorBlueprint [{bp_cam}]",
                    asset_id=chosen_a.asset_id,
                    source_in_sec=in_s,
                    source_out_sec=out_s,
                    claim_id=claim_id,
                    source_id=src_ref.source_id,
                    graphic=gfx,
                    intentional_still_hold=is_still,
                )
            )

        claims.append(
            ClaimRecord(
                claim_id=claim_id,
                chapter_index=ch_num,
                statement=str(ch["chapter_title"]),
                epistemic_status=ch_ep_status,
                source_ids=[src_ref.source_id],
                asset_ids=used_aids,
                competing_argument="Balanced analysis documented in blueprint" if profile.require_competing_arguments else "",
            )
        )
        segments.append(
            NarrationSegment(
                segment_id=seg_id,
                chapter_index=ch_num,
                chapter_title=str(ch["chapter_title"]),
                text=nar_txt,
                claim_ids=[claim_id],
                rhetorical_pause_after_ms=650 if ch.get("midroll_hinge_after_chapter") else 500,
                is_sponsor_segment=is_sp,
                duration_sec=round(sum(ch_shot_durs), 2),
            )
        )

    titles = raw_bp.get("working_titles") or [raw_bp.get("episode_slug", "episode")]
    spec = EpisodeSpec(
        schema_version=SPEC_SCHEMA_VERSION,
        channel_id=profile.channel_id,
        profile_version=profile.profile_version,
        episode_id=str(raw_bp.get("episode_slug", blueprint_path.stem)),
        revision_id="rev_01",
        title_working=str(titles[0])[:72],
        frame_rate_num=30,
        frame_rate_den=1,
        width=1920,
        height=1080,
        audio_sample_rate=48000,
        script_sha256=sha256_file(blueprint_path),
        sources_sha256=hashlib.sha256(json.dumps([s.source_id for s in sources]).encode("utf-8")).hexdigest(),
        narration_segments=segments,
        claims=claims,
        sources=sources,
        assets=assets,
        shot_decisions=shots,
    )
    errs = validate_episode_spec(spec, profile)
    if errs:
        raise ValueError("Blueprint EpisodeSpec validation failed: " + "; ".join(errs))
    return spec


def inject_sponsor_slot_into_spec(
    spec: EpisodeSpec,
    profile: ChannelProfile,
    sponsor_name: str,
    offer_headline: str,
    cta_url: str,
    narration_text: str,
    promo_code: str = "PIQ",
    after_chapter: int = 1,
) -> EpisodeSpec:
    """
    Injects a multi-beat native sponsor read into `spec` with `is_sponsor_segment=True`,
    FTC/YouTube `sponsor_disclosure_card` graphic plate, and non-overlapping real video windows.
    """
    min_clip_dur = float(profile.video.get("min_clip_duration_sec", 2.0))
    video_assets = [a for a in spec.assets if a.kind == "video"]
    if not video_assets:
        raise ValueError("Cannot inject sponsor slot without at least one video asset in EpisodeSpec.")

    used_by_asset: Dict[str, float] = {}
    for sh in spec.shot_decisions:
        used_by_asset[sh.asset_id] = max(used_by_asset.get(sh.asset_id, 0.4), float(sh.source_out_sec) + 0.35)

    allocator = AssetWindowAllocator(video_assets, [], start_offset_sec=0.4, min_clip_sec=min_clip_dur)
    for aid, cur_v in used_by_asset.items():
        allocator.cursors[aid] = cur_v

    est_dur = max(min_clip_dur * 2, round((len(narration_text.split()) / 150.0) * 60.0, 2))
    avail_cap = allocator.total_unique_video_capacity_sec()
    if est_dur > avail_cap * 0.82 and avail_cap >= min_clip_dur:
        est_dur = max(min_clip_dur, round(avail_cap * 0.82, 2))
    beat_durs = _slice_chapter_beat_durations(est_dur, min_clip_sec=min_clip_dur, max_clip_sec=5.5)
    sp_beat_texts = _slice_narration_for_beats(narration_text, beat_durs)

    sp_ch_idx = max(1, max((s.chapter_index for s in spec.narration_segments), default=1) + 1)
    sp_src_id = f"src_sponsor_{sp_ch_idx:02d}"
    sp_claim_id = f"claim_sponsor_{sp_ch_idx:02d}"
    sp_seg_id = f"seg_sponsor_{sp_ch_idx:02d}"

    spec.sources.append(
        SourceReference(
            source_id=sp_src_id,
            title=f"Sponsored Partner: {sponsor_name}",
            provenance=f"Partner Disclosure ({sponsor_name})",
            date="2026-01-01",
            url_or_locator=cta_url,
            rights_basis="owned_original",
            footage_class="CONFIRMED_GAMEPLAY" if profile.channel_id == "six_insider" else "AUTHENTIC_ARCHIVE",
        )
    )

    sp_shots: List[ShotDecision] = []
    sp_aids: List[str] = []
    sp_shot_durs: List[float] = []
    sp_prev_preset = ""
    sp_push_toggle = True
    for b_i, b_dur in enumerate(beat_durs, start=1):
        chosen_a, in_s, out_s, _ = allocator.allocate_beat_window(
            b_dur,
            allow_still_fallback=False,
            beat_text=sp_beat_texts[b_i - 1] if (b_i - 1) < len(sp_beat_texts) else narration_text,
            semantic_hints=[sponsor_name, offer_headline],
        )
        if chosen_a.asset_id not in sp_aids:
            sp_aids.append(chosen_a.asset_id)
        gfx = None
        if b_i == 1:
            gfx = GraphicOverlaySpec(
                graphic_id=f"g_sponsor_{sp_ch_idx:02d}_01",
                component_type="sponsor_disclosure_card",
                payload={
                    "sponsor_name": sponsor_name,
                    "offer_headline": offer_headline,
                    "cta_url": cta_url,
                    "promo_code": promo_code,
                },
            )
        actual_sp_dur = round(out_s - in_s, 2)
        sp_shot_durs.append(actual_sp_dur)
        sp_cam, sp_push_toggle = select_gpu_camera_preset(
            shot_index=len(spec.shot_decisions) + b_i,
            chapter_index=sp_ch_idx,
            channel_id=profile.channel_id,
            asset_kind=chosen_a.kind,
            color_characteristics=chosen_a.color_characteristics,
            component_type=gfx.component_type if gfx is not None else "",
            beat_purpose="explain_claim",
            prev_preset=sp_prev_preset,
            push_toggle=sp_push_toggle,
        )
        sp_prev_preset = sp_cam
        sp_shots.append(
            ShotDecision(
                shot_id=f"shot_sponsor_{sp_ch_idx:02d}_{b_i:02d}",
                chapter_index=sp_ch_idx,
                segment_id=sp_seg_id,
                beat_purpose="explain_claim",
                duration_sec=actual_sp_dur,
                duration_rationale=f"Sponsored partner segment ({sponsor_name}) [{sp_cam}]",
                asset_id=chosen_a.asset_id,
                source_in_sec=in_s,
                source_out_sec=out_s,
                claim_id=sp_claim_id,
                source_id=sp_src_id,
                graphic=gfx,
            )
        )

    ep_status = "CONFIRMED" if profile.channel_id == "six_insider" else "DOCUMENTED_FACT"
    spec.claims.append(
        ClaimRecord(
            claim_id=sp_claim_id,
            chapter_index=sp_ch_idx,
            statement=f"Sponsored Partner: {sponsor_name} — {offer_headline}",
            epistemic_status=ep_status,
            source_ids=[sp_src_id],
            asset_ids=sp_aids,
            competing_argument="Sponsored partner message disclosed per FTC/YouTube guidelines" if profile.require_competing_arguments else "",
        )
    )

    sp_seg = NarrationSegment(
        segment_id=sp_seg_id,
        chapter_index=sp_ch_idx,
        chapter_title=f"[Sponsor] {sponsor_name}",
        text=narration_text,
        claim_ids=[sp_claim_id],
        rhetorical_pause_after_ms=500,
        is_sponsor_segment=True,
        duration_sec=round(sum(sp_shot_durs), 2),
    )

    insert_seg_pos = len(spec.narration_segments)
    for i, s in enumerate(spec.narration_segments):
        if s.chapter_index == after_chapter:
            insert_seg_pos = i + 1
    spec.narration_segments.insert(insert_seg_pos, sp_seg)

    insert_shot_pos = len(spec.shot_decisions)
    for i, sh in enumerate(spec.shot_decisions):
        if sh.chapter_index == after_chapter:
            insert_shot_pos = i + 1
    for offset, sp_sh in enumerate(sp_shots):
        spec.shot_decisions.insert(insert_shot_pos + offset, sp_sh)

    errs = validate_episode_spec(spec, profile)
    if errs:
        raise ValueError("Sponsor injection validation failed: " + "; ".join(errs))
    return spec


def main() -> int:
    parser = argparse.ArgumentParser(description="Shared Dual-Channel Production Engine CLI (PIQ + 6ixInsider, v2.2.0)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="Detect host hardware, disk speeds, working FFmpeg encoders, Resolve & browsers")
    p_probe.add_argument("--out", default="capability_report.json", help="Output JSON path")

    p_git = sub.add_parser("init-git", help="Initialize clean allowlisted Git repository & bare mirror on /Volumes/G-DRIVE")
    p_git.add_argument("--repo-root", default=".", help="Workspace repository root")
    p_git.add_argument("--bare-remote", "--gdrive-remote", dest="bare_remote", default="/Volumes/G-DRIVE/PIQ_Studio_Suite.git", help="Bare remote path")
    p_git.add_argument("--branch", default="feat/shared-dual-channel-engine", help="Target branch name")
    p_git.add_argument("--no-push", action="store_true", help="Do not push to bare remote")

    p_stems = sub.add_parser("init-stem-library", help="Scaffold curated 24-bit broadcast stem directories on /Volumes/G-DRIVE")
    p_stems.add_argument("--root", default="/Volumes/G-DRIVE/Studio_Assets/Audio_Stems", help="Stem library root directory")

    p_comp = sub.add_parser("compile-docx", help="Compile a .docx script + media folder into a validated EpisodeSpec JSON")
    p_comp.add_argument("--docx", required=True, help="Path to .docx script")
    p_comp.add_argument("--media-dir", required=True, help="Directory containing source video/still/audio files")
    p_comp.add_argument("--channel", default="power_in_question", help="Channel profile (power_in_question | six_insider)")
    p_comp.add_argument("--sources-json", default="", help="Optional JSON list of SourceReference records")
    p_comp.add_argument("--out-spec", required=True, help="Output EpisodeSpec JSON path")

    p_bp = sub.add_parser("compile-blueprint", help="Compile a DirectorBlueprint JSON + media folder into a validated EpisodeSpec JSON")
    p_bp.add_argument("--blueprint", required=True, help="Path to DirectorBlueprint JSON")
    p_bp.add_argument("--media-dir", required=True, help="Directory containing source video/still/audio files")
    p_bp.add_argument("--channel", default="power_in_question", help="Channel profile (power_in_question | six_insider)")
    p_bp.add_argument("--out-spec", required=True, help="Output EpisodeSpec JSON path")

    p_sp = sub.add_parser("inject-sponsor", help="Inject a multi-beat native sponsor slot with sponsor_disclosure_card into an EpisodeSpec")
    p_sp.add_argument("--spec", required=True, help="Input EpisodeSpec JSON path")
    p_sp.add_argument("--sponsor-name", required=True, help="Sponsor brand name")
    p_sp.add_argument("--offer-headline", required=True, help="Sponsor offer headline")
    p_sp.add_argument("--cta-url", required=True, help="Sponsor offer URL")
    p_sp.add_argument("--promo-code", default="PIQ", help="Promo code")
    p_sp.add_argument("--narration", required=True, help="Spoken sponsor read text")
    p_sp.add_argument("--after-chapter", type=int, default=1, help="Insert after chapter index")
    p_sp.add_argument("--out-spec", default="", help="Output EpisodeSpec JSON path (defaults to overwriting --spec)")

    p_vbroll = sub.add_parser("verify-broll", help="Run pre-TTS SemanticBRollVerifier midpoint OCR & scene audit")
    p_vbroll.add_argument("--spec", required=True, help="Path to EpisodeSpec JSON")
    p_vbroll.add_argument("--out-dir", default="./qa_broll", help="Output directory for semantic contact sheet & JSON report")

    p_app = sub.add_parser("approve", help="Record Stage 1 proxy review & contact sheet sign-off for an EpisodeSpec")
    p_app.add_argument("--spec", required=True, help="Path to EpisodeSpec JSON")
    p_app.add_argument("--workspace", default=".", help="Workspace root directory")
    p_app.add_argument("--external-drive", default="", help="Optional durable external mount path")
    p_app.add_argument("--reviewer", default="operator", help="Reviewer identifier")
    p_app.add_argument("--notes", default="Proxy preview, 20s opening clip, and contact sheets approved.", help="Approval notes")

    p_run = sub.add_parser("build", help="Build episode (defaults to 2-stage proxy review gate until approved)")
    src_grp = p_run.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--spec", help="Path to EpisodeSpec JSON")
    src_grp.add_argument("--docx", help="Path to .docx script (requires --media-dir)")
    p_run.add_argument("--media-dir", default="", help="Media folder when building directly from --docx")
    p_run.add_argument("--channel", default="", help="Channel profile (power_in_question | six_insider)")
    p_run.add_argument("--workspace", default=".", help="Workspace root directory")
    p_run.add_argument("--external-drive", default="", help="Optional durable external mount path")
    p_run.add_argument("--require-external", action="store_true", help="Fail if external drive is unmounted")
    p_run.add_argument("--proxy-review", action="store_true", help="Render fast 960x540 proxy preview explicitly")
    p_run.add_argument("--approve-master", action="store_true", help="Sign off Stage 1 and proceed directly to 1080p master")
    p_run.add_argument("--no-stage-gate", action="store_true", help="Bypass 2-stage proxy sign-off gate")
    p_run.add_argument("--resume", action="store_true", help="Resume interrupted build from job_ledger.json")
    p_run.add_argument("--offline-fixture", action="store_true", help="Allow offline calibration fixture audio when live TTS is absent")
    p_run.add_argument("--resolve-live", action="store_true", help="Also assemble & verify live DaVinci Resolve Studio 21.2 timeline via IPC")
    p_run.add_argument("--enable-localization", action="store_true", help="Enable authenticated DeepL/Gemini localization & native MLA voices")
    p_run.add_argument("--max-tts-cost-usd", type=float, default=2.50, help="Maximum cumulative Fish Audio TTS spend per run in USD")

    p_clean = sub.add_parser("clean-cache", help="Prune expired intermediate cache segments while preserving paid TTS & alignment caches")
    p_clean.add_argument("--workspace", default=".", help="Workspace root directory")
    p_clean.add_argument("--max-age-days", type=float, default=14.0, help="Max age in days for non-TTS intermediate segments")
    p_clean.add_argument("--max-gb", type=float, default=0.0, help="Optional maximum size cap in GiB for non-protected intermediates")
    p_clean.add_argument("--dry-run", action="store_true", help="Report reclaimable space without deleting files")

    args = parser.parse_args()
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    if args.command == "init-git":
        import importlib.util
        spec_git = importlib.util.spec_from_file_location("init_studio_git", repo_root / "tools" / "init_studio_git.py")
        assert spec_git and spec_git.loader
        mod_git = importlib.util.module_from_spec(spec_git)
        spec_git.loader.exec_module(mod_git)
        res = mod_git.init_allowlisted_studio_git(
            repo_root=Path(args.repo_root),
            bare_remote_path=Path(args.bare_remote) if args.bare_remote else None,
            branch=args.branch,
            commit=True,
            push=not args.no_push,
        )
        print(json.dumps(res, indent=2))
        return EXIT_OK

    if args.command == "init-stem-library":
        res = AudioPostEngine.scaffold_stem_library_dir(Path(args.root))
        print(json.dumps({"status": "scaffolded", **res}, indent=2))
        return EXIT_OK

    if args.command == "clean-cache":
        cache = DependencyCache(Path(args.workspace).resolve() / ".studio_cache")
        max_bytes = int(args.max_gb * (1024**3)) if args.max_gb > 0 else None
        res = cache.prune_lru(max_age_days=args.max_age_days, max_bytes=max_bytes, dry_run=args.dry_run)
        print(json.dumps({"status": "cleaned", **res}, indent=2))
        return EXIT_OK

    if args.command == "probe":
        probe_script = repo_root / "tools" / "capability_probe.py"
        proc = subprocess.run([sys.executable, str(probe_script)], capture_output=True, text=True, check=True, timeout=60.0)
        out_p = Path(args.out)
        if out_p.resolve() != (repo_root / "capability_report.json").resolve():
            out_p.write_text((repo_root / "capability_report.json").read_text(encoding="utf-8"), encoding="utf-8")
        print(proc.stdout)
        return EXIT_OK

    if args.command == "verify-broll":
        spec = EpisodeSpec.load(Path(args.spec))
        prof = load_profile(repo_root, spec.channel_id)
        rep = SemanticBRollVerifier.audit_episode_broll(spec, prof, Path(args.out_dir))
        print(json.dumps(rep, indent=2))
        return EXIT_OK if rep["passed"] else EXIT_VALIDATION_OR_QA_FAILED

    if args.command == "approve":
        spec_p = Path(args.spec)
        spec = EpisodeSpec.load(spec_p)
        pipe = StudioPipeline(
            workspace_root=Path(args.workspace),
            configured_external_root=Path(args.external_drive) if args.external_drive else None,
        )
        rec_p = pipe.record_proxy_signoff(spec, reviewer=args.reviewer, notes=args.notes)
        spec.save(spec_p)
        print(
            json.dumps(
                {
                    "status": "approved",
                    "episode_id": spec.episode_id,
                    "spec_sha256": spec.approval_state.spec_sha256,
                    "signoff_receipt": str(rec_p),
                },
                indent=2,
            )
        )
        return EXIT_OK

    if args.command == "compile-docx":
        try:
            prof = load_profile(repo_root, args.channel)
            spec, gaps = compile_docx_to_episode_spec(
                Path(args.docx),
                Path(args.media_dir),
                prof,
                sources_json=Path(args.sources_json) if args.sources_json else None,
            )
            out_spec = Path(args.out_spec)
            spec.save(out_spec)
            print(
                json.dumps(
                    {
                        "status": "compiled",
                        "episode_id": spec.episode_id,
                        "channel_id": spec.channel_id,
                        "spec_path": str(out_spec),
                        "chapters": len(spec.narration_segments),
                        "shots": len(spec.shot_decisions),
                        "real_footage_metrics": compute_real_footage_metrics(spec),
                        "evidence_gaps_flagged_before_tts": gaps,
                    },
                    indent=2,
                )
            )
            return EXIT_OK
        except Exception as exc:
            print(json.dumps({"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED

    if args.command == "compile-blueprint":
        try:
            prof = load_profile(repo_root, args.channel)
            spec = compile_blueprint_to_episode_spec(Path(args.blueprint), Path(args.media_dir), prof)
            out_spec = Path(args.out_spec)
            spec.save(out_spec)
            print(
                json.dumps(
                    {
                        "status": "compiled_blueprint",
                        "episode_id": spec.episode_id,
                        "channel_id": spec.channel_id,
                        "spec_path": str(out_spec),
                        "chapters": len(spec.narration_segments),
                        "shots": len(spec.shot_decisions),
                        "real_footage_metrics": compute_real_footage_metrics(spec),
                    },
                    indent=2,
                )
            )
            return EXIT_OK
        except Exception as exc:
            print(json.dumps({"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED

    if args.command == "inject-sponsor":
        try:
            spec_p = Path(args.spec)
            spec = EpisodeSpec.load(spec_p)
            prof = load_profile(repo_root, spec.channel_id)
            updated = inject_sponsor_slot_into_spec(
                spec=spec,
                profile=prof,
                sponsor_name=args.sponsor_name,
                offer_headline=args.offer_headline,
                cta_url=args.cta_url,
                narration_text=args.narration,
                promo_code=args.promo_code,
                after_chapter=args.after_chapter,
            )
            out_p = Path(args.out_spec) if args.out_spec else spec_p
            updated.save(out_p)
            print(
                json.dumps(
                    {
                        "status": "sponsor_injected",
                        "episode_id": updated.episode_id,
                        "spec_path": str(out_p),
                        "sponsor_name": args.sponsor_name,
                        "total_chapters": len(updated.narration_segments),
                        "total_shots": len(updated.shot_decisions),
                    },
                    indent=2,
                )
            )
            return EXIT_OK
        except Exception as exc:
            print(json.dumps({"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED

    if args.command == "build":
        try:
            if args.docx:
                if not args.media_dir:
                    raise ValueError("--media-dir is required when building from --docx")
                ch_id = args.channel or "power_in_question"
                profile = load_profile(repo_root, ch_id)
                spec, gaps = compile_docx_to_episode_spec(Path(args.docx), Path(args.media_dir), profile)
            else:
                spec = EpisodeSpec.load(Path(args.spec))
                ch_id = args.channel or spec.channel_id
                profile = load_profile(repo_root, ch_id)
                gaps = []

            pipe = StudioPipeline(
                workspace_root=Path(args.workspace),
                configured_external_root=Path(args.external_drive) if args.external_drive else None,
                require_external_drive=args.require_external,
                allow_offline_fixture_audio=args.offline_fixture,
                enable_localization=args.enable_localization,
                max_tts_cost_usd=args.max_tts_cost_usd,
            )
            enforce_gate = not (args.proxy_review or args.no_stage_gate or args.approve_master)
            manifest = pipe.run_episode(
                spec,
                profile,
                use_proxies=args.proxy_review,
                resume=args.resume,
                enforce_two_stage_gate=enforce_gate,
                approve_master=args.approve_master,
            )

            resolve_live_receipt = None
            if args.resolve_live and manifest["status"] != "awaiting_proxy_signoff":
                resolve_obj = ResolveBackendAdapter.connect_live_resolve()
                if resolve_obj is None:
                    try:
                        from piq_resolve_subagent import ResolveTimelineDirector
                        resolve_obj = ResolveTimelineDirector().connect(launch_headless_if_closed=False)
                    except Exception:
                        resolve_obj = None
                if resolve_obj is None:
                    resolve_live_receipt = {"status": "skipped", "reason": "DaVinci Resolve is not currently open via IPC."}
                else:
                    plan_p = Path(manifest["deliverables"]["canonical_edit_plan"])
                    fcpxml_p = Path(manifest["deliverables"]["canonical_fcpxml"])
                    plan = CanonicalEditPlan.load(plan_p)
                    resolve_live_receipt = ResolveBackendAdapter.assemble_and_verify_live_resolve(
                        resolve_obj, plan, fcpxml_path=fcpxml_p
                    )

            print(
                json.dumps(
                    {
                        "status": manifest["status"],
                        "episode_id": spec.episode_id,
                        "channel_id": profile.channel_id,
                        "encoder_id": manifest.get("encoder_id"),
                        "master_mp4": manifest["deliverables"]["master_mp4"],
                        "opening_20s_preview_mp4": manifest["deliverables"].get("opening_20s_preview_mp4"),
                        "qa_contact_sheet": manifest["deliverables"].get("qa_contact_sheet"),
                        "broll_semantic_contact_sheet": manifest["deliverables"].get("broll_semantic_contact_sheet"),
                        "mobile_preview_sheet": manifest["deliverables"].get("mobile_preview_sheet"),
                        "cpm_readiness_report": manifest["deliverables"].get("cpm_readiness_report"),
                        "midroll_studio_files": manifest["deliverables"].get("midroll_studio_files"),
                        "fcpxml": manifest["deliverables"].get("canonical_fcpxml"),
                        "elapsed_sec": manifest["elapsed_total_sec"],
                        "evidence_gaps": gaps,
                        "resolve_live": resolve_live_receipt,
                    },
                    indent=2,
                )
            )
            if manifest["status"] == "awaiting_proxy_signoff":
                return EXIT_AWAITING_PROXY_SIGNOFF
            return EXIT_OK
        except (StorageError, JobLockError) as exc:
            print(json.dumps({"status": "failed", "error_class": "storage_or_lock", "detail": str(exc)}), file=sys.stderr)
            return EXIT_STORAGE_OR_LOCK_ERROR
        except TimelineAssemblyError as exc:
            print(json.dumps({"status": "failed", "error_class": "resolve_timeline_assembly", "detail": str(exc)}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED
        except RuntimeError as exc:
            code = EXIT_BLOCKED_DEPENDENCY if "blocked" in str(exc).lower() else EXIT_VALIDATION_OR_QA_FAILED
            print(json.dumps({"status": "failed", "exit_code": code, "detail": str(exc)}), file=sys.stderr)
            return code
        except Exception as exc:
            print(json.dumps({"status": "failed", "exit_code": EXIT_VALIDATION_OR_QA_FAILED, "detail": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
