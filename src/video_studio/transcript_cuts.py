"""Transcript-driven filler/retake removal and text-based word-deletion video cutting (VS-08-001, VS-08-002)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.orm import Session

from video_studio.db import Job
from video_studio.edit_ops import Edl, Removal, Segment, Word, find_retakes
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import BT709, BT709_OUT, render_caption_png
from video_studio.timeline import (
    TIMELINE_VERSION,
    Asset,
    Caption,
    CaptionStyle,
    CaptionWord,
    Provenance,
    Timeline,
    VisualClip,
)

_SAFE_ENV_KEYS = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_SAFE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_FFMPEG_THREADS = ("-threads", "2")
_VALID_FPS = frozenset({24, 25, 30, 50, 60})
_SENTENCE_ENDINGS = (".", "?", "!", "。", "！", "？")
_REASON_PRIORITY = {
    "deleted_words": 0,
    "deleted_span": 1,
    "retake": 2,
    "filler": 3,
    "lead": 4,
    "tail": 5,
    "silence": 6,
}

DEFAULT_FILLERS_BY_LANGUAGE: dict[str, frozenset[str]] = {
    "en": frozenset({"um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "ahh", "hmm", "hm", "mm", "mmm", "eh"}),
    "es": frozenset({"eh", "ehm", "em", "emm", "este", "pues", "bueno", "mmm"}),
    "fr": frozenset({"euh", "heu", "bah", "ben", "genre", "quoi", "hein"}),
    "de": frozenset({"äh", "ähm", "hm", "halt", "quasi", "öh", "öhm"}),
    "pt": frozenset({"é", "hm", "hum", "tipo", "né", "ahn"}),
    "it": frozenset({"ehm", "cioè", "diciamo", "allora", "praticamente", "mah", "beh"}),
    "ja": frozenset({"えー", "えーと", "えっと", "あの", "あのー", "その", "まあ", "うーん"}),
}

DEFAULT_FILLER_PHRASES_BY_LANGUAGE: dict[str, tuple[tuple[str, ...], ...]] = {
    "en": (("you", "know"), ("i", "mean"), ("kind", "of"), ("sort", "of")),
    "es": (("o", "sea"), ("es", "decir")),
    "fr": (("du", "coup"), ("c'est", "à", "dire"), ("c'est", "a", "dire")),
    "de": (("ich", "meine"), ("sag", "ich", "mal")),
    "pt": (("quer", "dizer"), ("ou", "seja")),
    "it": (("per", "così", "dire"), ("come", "dire")),
    "ja": (("なんて", "いうか"),),
}


class TranscriptCutError(RuntimeError):
    """Raised when source media is missing, unreadable, or FFmpeg/FFprobe fails during cut rendering."""


class TranscriptJobNotFoundError(LookupError):
    """Raised with 404 semantics when a job ID or output path violates tenant isolation."""


def normalize_token(text: str) -> str:
    """Unicode-aware token normalizer preserving accented letters, internal apostrophes, and CJK/kana."""
    normalized = unicodedata.normalize("NFC", text)
    normalized = normalized.replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
    lowered = normalized.lower().strip()
    cleaned = re.sub(r"[^\w'\u30fc]+", "", lowered)
    return cleaned.strip("'_")


def _normalize_language_tag(language: str) -> str:
    primary = language.strip().lower().replace("_", "-").split("-", 1)[0]
    return primary or "en"


def supported_filler_languages() -> tuple[str, ...]:
    """Return sorted ISO primary language codes that ship built-in filler lexicons."""
    return tuple(sorted(set(DEFAULT_FILLERS_BY_LANGUAGE) | set(DEFAULT_FILLER_PHRASES_BY_LANGUAGE)))


def default_fillers_catalog(language: str | None = None) -> dict[str, Any]:
    """Return built-in single-word and multi-word filler lists for one language or all supported languages."""
    langs = supported_filler_languages()
    if language is not None:
        norm = _normalize_language_tag(language)
        if norm not in langs:
            raise LookupError(f"unsupported filler language {language!r}; supported: {', '.join(langs)}")
        target_langs = (norm,)
    else:
        target_langs = langs
    fillers = {
        code: {
            "words": sorted(DEFAULT_FILLERS_BY_LANGUAGE.get(code, frozenset())),
            "phrases": [" ".join(p) for p in DEFAULT_FILLER_PHRASES_BY_LANGUAGE.get(code, ())],
        }
        for code in target_langs
    }
    out: dict[str, Any] = {"languages": list(target_langs), "fillers": fillers}
    if language is not None:
        out["language"] = target_langs[0]
        out["words"] = fillers[target_langs[0]]["words"]
        out["phrases"] = fillers[target_langs[0]]["phrases"]
    return out


@dataclass(frozen=True)
class FillerConfig:
    language: str = "en"
    extra_fillers: tuple[str, ...] = ()
    replace_defaults: bool = False
    max_phrase_gap_ms: int = 300

    def __post_init__(self) -> None:
        if self.max_phrase_gap_ms < 0:
            raise ValueError("max_phrase_gap_ms must be >= 0")
        if not isinstance(self.extra_fillers, tuple):
            object.__setattr__(self, "extra_fillers", tuple(self.extra_fillers))


_DEFAULT_FILLER_CONFIG = FillerConfig()


def _compile_filler_lexicon(config: FillerConfig) -> tuple[frozenset[str], tuple[tuple[str, ...], ...]]:
    lang = _normalize_language_tag(config.language)
    if config.replace_defaults:
        singles: set[str] = set()
        phrases_set: set[tuple[str, ...]] = set()
    else:
        singles = set(DEFAULT_FILLERS_BY_LANGUAGE.get(lang, frozenset()))
        phrases_set = set(DEFAULT_FILLER_PHRASES_BY_LANGUAGE.get(lang, ()))

    for raw_entry in config.extra_fillers:
        tokens = tuple(tok for part in str(raw_entry).split() if (tok := normalize_token(part)))
        if not tokens:
            continue
        if len(tokens) == 1:
            singles.add(tokens[0])
        else:
            phrases_set.add(tokens)

    ordered_phrases = tuple(sorted(phrases_set, key=lambda p: (-len(p), p)))
    return frozenset(singles), ordered_phrases


def find_filler_spans(words: Sequence[Word], config: FillerConfig = _DEFAULT_FILLER_CONFIG) -> list[tuple[int, int]]:
    """Return non-overlapping [i, j) index spans matching configured multi-word phrases or single-word fillers."""
    if not words:
        return []
    singles, phrases = _compile_filler_lexicon(config)
    norm_tokens = [normalize_token(w.text) for w in words]
    spans: list[tuple[int, int]] = []
    n = len(words)
    i = 0
    while i < n:
        matched_end: int | None = None
        for phrase in phrases:
            m = len(phrase)
            if i + m > n:
                continue
            if tuple(norm_tokens[i : i + m]) != phrase:
                continue
            gaps_ok = all(
                (words[k + 1].start_ms - words[k].end_ms) <= config.max_phrase_gap_ms for k in range(i, i + m - 1)
            )
            if gaps_ok:
                matched_end = i + m
                break
        if matched_end is not None:
            spans.append((i, matched_end))
            i = matched_end
            continue
        if norm_tokens[i] and norm_tokens[i] in singles:
            spans.append((i, i + 1))
        i += 1
    return spans


@dataclass(frozen=True)
class TranscriptCutRequest:
    language: str = "en"
    remove_fillers: bool = True
    filler_config: FillerConfig | None = None
    remove_retakes: bool = True
    remove_silences: bool = True
    min_silence_ms: int = 400
    keep_pad_ms: int = 80
    min_segment_ms: int = 120
    deleted_word_indices: tuple[int, ...] = ()
    deleted_time_ranges_ms: tuple[tuple[int, int], ...] = ()
    fps: int = 30
    max_caption_words: int = 5
    max_caption_gap_ms: int = 450

    def __post_init__(self) -> None:
        if self.fps not in _VALID_FPS:
            raise ValueError(f"fps must be one of {sorted(_VALID_FPS)}")
        if self.min_silence_ms < 0 or self.keep_pad_ms < 0 or self.min_segment_ms < 0:
            raise ValueError("silence/pad/segment thresholds must be >= 0")
        if self.max_caption_words < 1 or self.max_caption_gap_ms < 0:
            raise ValueError("invalid caption grouping thresholds")
        if not isinstance(self.deleted_word_indices, tuple):
            object.__setattr__(self, "deleted_word_indices", tuple(self.deleted_word_indices))
        if not isinstance(self.deleted_time_ranges_ms, tuple):
            object.__setattr__(
                self,
                "deleted_time_ranges_ms",
                tuple((int(a), int(b)) for a, b in self.deleted_time_ranges_ms),
            )


_DEFAULT_CUT_REQUEST = TranscriptCutRequest()


@dataclass(frozen=True)
class TranscriptCutPlan:
    edl: Edl
    kept_words_output: tuple[Word, ...]
    captions: tuple[Caption, ...]
    before_duration_ms: int
    after_duration_ms: int
    removed_duration_ms: int
    fps: int
    max_boundary_drift_ms: float


def _merge_cuts_preserving_priority(raw_cuts: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for start, end, reason in sorted(raw_cuts, key=lambda c: (c[0], c[1], _REASON_PRIORITY.get(c[2], 99))):
        if end <= start:
            continue
        if out and start <= out[-1][1]:
            p_start, p_end, p_reason = out[-1]
            best_reason = reason if _REASON_PRIORITY.get(reason, 99) < _REASON_PRIORITY.get(p_reason, 99) else p_reason
            out[-1] = (p_start, max(p_end, end), best_reason)
        else:
            out.append((start, end, reason))
    return out


def _subtract_protected(
    cuts: list[tuple[int, int, str]],
    protected: list[tuple[int, int]],
) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for start, end, reason in cuts:
        pieces = [(start, end)]
        for p0, p1 in protected:
            nxt: list[tuple[int, int]] = []
            for a, b in pieces:
                if p1 <= a or p0 >= b:
                    nxt.append((a, b))
                    continue
                if a < p0:
                    nxt.append((a, p0))
                if p1 < b:
                    nxt.append((p1, b))
            pieces = nxt
        out.extend((a, b, reason) for a, b in pieces if b > a)
    return out


def _frame_to_ms(frame_idx: int, fps: int) -> int:
    return round(frame_idx * 1000.0 / fps)


def _snap_kept_ranges_to_frame_grid(
    keep_ranges: list[tuple[int, int]],
    kept_words: list[Word],
    source_duration_ms: int,
    fps: int,
) -> tuple[list[tuple[int, int]], float]:
    snapped: list[tuple[int, int]] = []
    max_drift = 0.0
    for a, b in keep_ranges:
        seg_words = [w for w in kept_words if w.start_ms < b and w.end_ms > a]
        fa = 0 if a <= 0 else round(a * fps / 1000.0)
        sa = 0 if a <= 0 else min(source_duration_ms, _frame_to_ms(fa, fps))

        if b >= source_duration_ms:
            sb = source_duration_ms
            fb = round(source_duration_ms * fps / 1000.0)
        else:
            fb = round(b * fps / 1000.0)
            sb = min(source_duration_ms, _frame_to_ms(fb, fps))

        if seg_words:
            min_ws = min(w.start_ms for w in seg_words)
            max_we = max(w.end_ms for w in seg_words)
            while sa > min_ws and fa > 0:
                fa -= 1
                sa = _frame_to_ms(fa, fps)
            while sb < max_we and sb < source_duration_ms:
                fb += 1
                sb = min(source_duration_ms, _frame_to_ms(fb, fps))

        if sb <= sa:
            sb = min(source_duration_ms, _frame_to_ms(fa + 1, fps))
            if sb <= sa:
                sb = min(source_duration_ms, sa + 1)

        max_drift = max(max_drift, abs(float(sa - a)), abs(float(sb - b)))
        if snapped and sa <= snapped[-1][1]:
            snapped[-1] = (snapped[-1][0], max(snapped[-1][1], sb))
        else:
            snapped.append((sa, sb))
    return snapped, round(max_drift, 3)


def _reason_for_gap(gap_start: int, gap_end: int, raw_cuts: list[tuple[int, int, str]], source_ms: int) -> str:
    overlapping = [reason for s, e, reason in raw_cuts if s < gap_end and e > gap_start]
    if overlapping:
        return min(overlapping, key=lambda r: _REASON_PRIORITY.get(r, 99))
    if gap_start <= 0:
        return "lead"
    if gap_end >= source_ms:
        return "tail"
    return "silence"


def _build_synced_captions(
    tagged_output_words: list[tuple[int, Word]],
    after_duration_ms: int,
    max_words: int,
    max_gap_ms: int,
) -> tuple[Caption, ...]:
    if not tagged_output_words or after_duration_ms <= 0:
        return ()

    groups: list[list[Word]] = []
    cur_group: list[Word] = []
    cur_seg: int | None = None

    for seg_idx, out_w in tagged_output_words:
        if not out_w.text.strip():
            continue
        if not cur_group:
            cur_group = [out_w]
            cur_seg = seg_idx
            continue
        prev_w = cur_group[-1]
        prospective_text = " ".join(w.text for w in (*cur_group, out_w))
        should_split = (
            len(cur_group) >= max_words
            or seg_idx != cur_seg
            or (out_w.start_ms - prev_w.end_ms) > max_gap_ms
            or prev_w.text.rstrip().endswith(_SENTENCE_ENDINGS)
            or len(prospective_text) > 190
        )
        if should_split:
            groups.append(cur_group)
            cur_group = [out_w]
            cur_seg = seg_idx
        else:
            cur_group.append(out_w)

    if cur_group:
        groups.append(cur_group)

    raw_bounds: list[tuple[int, int, list[Word]]] = []
    for grp in groups:
        c_start = max(0, min(after_duration_ms - 1, grp[0].start_ms))
        c_end = max(c_start + 1, min(after_duration_ms, grp[-1].end_ms))
        raw_bounds.append((c_start, c_end, grp))

    captions: list[Caption] = []
    for idx, (c_start, c_end, grp) in enumerate(raw_bounds):
        if idx + 1 < len(raw_bounds):
            next_start = raw_bounds[idx + 1][0]
            if c_end > next_start:
                c_end = max(c_start + 1, next_start)
        if captions:
            prev_end = captions[-1].start_ms + captions[-1].duration_ms
            if c_start < prev_end:
                c_start = min(after_duration_ms - 1, prev_end)
                c_end = max(c_start + 1, c_end)
        cap_words = [
            CaptionWord(
                text=w.text[:100],
                start_ms=max(c_start, min(c_end - 1, w.start_ms)),
                end_ms=max(max(c_start, min(c_end - 1, w.start_ms)) + 1, min(c_end, w.end_ms)),
            )
            for w in grp
        ]
        captions.append(
            Caption(
                text=" ".join(w.text for w in grp)[:200],
                start_ms=c_start,
                duration_ms=max(1, c_end - c_start),
                words=cap_words,
            )
        )
    return tuple(captions)


def plan_transcript_cuts(
    words: Sequence[Word],
    source_duration_ms: int,
    *,
    silences: Sequence[tuple[int, int]] = (),
    request: TranscriptCutRequest = _DEFAULT_CUT_REQUEST,
) -> TranscriptCutPlan:
    """Build a frame-snapped EDL, re-timed word list, and synced captions for filler/retake/word-delete cuts."""
    if source_duration_ms <= 0:
        raise ValueError("source_duration_ms must be positive")
    for w in words:
        if w.start_ms < 0 or w.end_ms < w.start_ms or w.end_ms > source_duration_ms:
            raise ValueError(f"invalid word timing [{w.start_ms}, {w.end_ms}] within {source_duration_ms}ms")
    for idx in request.deleted_word_indices:
        if idx < 0 or idx >= len(words):
            raise ValueError(f"deleted_word_indices entry {idx} out of bounds for {len(words)} words")
    for s, e in request.deleted_time_ranges_ms:
        if s < 0 or e <= s or e > source_duration_ms:
            raise ValueError(f"invalid deleted_time_ranges_ms entry ({s}, {e})")

    deleted_idx_set = set(request.deleted_word_indices)
    raw_cuts: list[tuple[int, int, str]] = []
    dropped_words_with_reason: list[tuple[Word, str]] = []

    for idx in sorted(deleted_idx_set):
        w = words[idx]
        raw_cuts.append((w.start_ms, w.end_ms, "deleted_words"))
        dropped_words_with_reason.append((w, "deleted_words"))

    for s, e in request.deleted_time_ranges_ms:
        raw_cuts.append((s, e, "deleted_span"))

    indexed_surviving: list[tuple[int, Word]] = []
    for idx, w in enumerate(words):
        if idx in deleted_idx_set:
            continue
        if any(w.start_ms < e and w.end_ms > s for s, e in request.deleted_time_ranges_ms):
            dropped_words_with_reason.append((w, "deleted_span"))
            continue
        indexed_surviving.append((idx, w))

    indexed_surviving.sort(key=lambda pair: (pair[1].start_ms, pair[1].end_ms, pair[0]))

    if request.remove_fillers and indexed_surviving:
        f_cfg = request.filler_config if request.filler_config is not None else FillerConfig(language=request.language)
        f_spans = find_filler_spans([w for _, w in indexed_surviving], f_cfg)
        filler_drop: set[int] = set()
        for a_i, b_i in f_spans:
            raw_cuts.append((indexed_surviving[a_i][1].start_ms, indexed_surviving[b_i - 1][1].end_ms, "filler"))
            for k in range(a_i, b_i):
                filler_drop.add(k)
                dropped_words_with_reason.append((indexed_surviving[k][1], "filler"))
        indexed_surviving = [pair for pos, pair in enumerate(indexed_surviving) if pos not in filler_drop]

    if request.remove_retakes and indexed_surviving:
        r_spans = find_retakes([w for _, w in indexed_surviving])
        retake_drop: set[int] = set()
        for r0, r1 in r_spans:
            raw_cuts.append((indexed_surviving[r0][1].start_ms, indexed_surviving[r1][1].start_ms, "retake"))
            for k in range(r0, r1):
                retake_drop.add(k)
                dropped_words_with_reason.append((indexed_surviving[k][1], "retake"))
        indexed_surviving = [pair for pos, pair in enumerate(indexed_surviving) if pos not in retake_drop]

    kept_words = [w for _, w in indexed_surviving]

    # Bridge short inter-word pauses between consecutive dropped words when no kept speech sits between them.
    dropped_sorted = sorted(dropped_words_with_reason, key=lambda item: (item[0].start_ms, item[0].end_ms))
    for (w_a, reason_a), (w_b, _) in zip(dropped_sorted, dropped_sorted[1:], strict=False):
        if w_a.end_ms < w_b.start_ms and (w_b.start_ms - w_a.end_ms) <= 600:
            has_intervening_kept = any(kw.start_ms < w_b.start_ms and kw.end_ms > w_a.end_ms for kw in kept_words)
            if not has_intervening_kept:
                raw_cuts.append((w_a.end_ms, w_b.start_ms, reason_a))

    if request.remove_silences:
        pad = request.keep_pad_ms
        gaps: list[tuple[int, int]] = [(max(0, s), min(source_duration_ms, e)) for s, e in silences if e > s]
        if kept_words:
            gaps.append((0, kept_words[0].start_ms))
            gaps.extend((a.end_ms, b.start_ms) for a, b in zip(kept_words, kept_words[1:], strict=False))
            gaps.append((kept_words[-1].end_ms, source_duration_ms))
        for g_start, g_end in gaps:
            lead = g_start <= 0
            tail = g_end >= source_duration_ms
            cut_a = g_start if lead else g_start + pad
            cut_b = g_end if tail else g_end - pad
            if (g_end - g_start) >= request.min_silence_ms and cut_b > cut_a:
                reason = "lead" if lead else "tail" if tail else "silence"
                raw_cuts.append((cut_a, cut_b, reason))

    protected = [(w.start_ms, w.end_ms) for w in kept_words]
    effective_cuts = _merge_cuts_preserving_priority(
        _subtract_protected(_merge_cuts_preserving_priority(raw_cuts), protected)
    )

    keep_ranges: list[tuple[int, int]] = []
    cursor = 0
    for c_start, c_end, _ in effective_cuts:
        if c_start > cursor:
            keep_ranges.append((cursor, c_start))
        cursor = max(cursor, c_end)
    if cursor < source_duration_ms:
        keep_ranges.append((cursor, source_duration_ms))

    def _has_speech(a: int, b: int) -> bool:
        return any(w.start_ms < b and w.end_ms > a for w in kept_words)

    keep_ranges = [(a, b) for a, b in keep_ranges if (b - a) >= request.min_segment_ms or _has_speech(a, b)]
    if not keep_ranges:
        keep_ranges = [(0, source_duration_ms)]

    snapped_ranges, max_drift_ms = _snap_kept_ranges_to_frame_grid(
        keep_ranges,
        kept_words,
        source_duration_ms,
        request.fps,
    )

    segments: list[Segment] = []
    out_cursor = 0
    for sa, sb in snapped_ranges:
        segments.append(Segment(src_start_ms=sa, src_end_ms=sb, out_start_ms=out_cursor))
        out_cursor += sb - sa

    removals: list[Removal] = []
    rem_cursor = 0
    for seg in segments:
        if seg.src_start_ms > rem_cursor:
            reason = _reason_for_gap(rem_cursor, seg.src_start_ms, raw_cuts, source_duration_ms)
            removals.append(Removal(start_ms=rem_cursor, end_ms=seg.src_start_ms, reason=reason))
        rem_cursor = seg.src_end_ms
    if rem_cursor < source_duration_ms:
        reason = _reason_for_gap(rem_cursor, source_duration_ms, raw_cuts, source_duration_ms)
        removals.append(Removal(start_ms=rem_cursor, end_ms=source_duration_ms, reason=reason))

    edl = Edl(
        source_duration_ms=source_duration_ms,
        segments=tuple(segments),
        removals=tuple(removals),
    )

    tagged_out_words: list[tuple[int, Word]] = []
    for w in kept_words:
        placed = next(
            (
                (seg_i, seg)
                for seg_i, seg in enumerate(segments)
                if seg.src_start_ms <= w.start_ms and w.end_ms <= seg.src_end_ms
            ),
            None,
        )
        if placed is None:
            placed = next(
                (
                    (seg_i, seg)
                    for seg_i, seg in enumerate(segments)
                    if seg.src_start_ms < w.end_ms and w.start_ms < seg.src_end_ms
                ),
                None,
            )
        if placed is None:
            continue
        seg_i, seg = placed
        clamped_src_s = max(seg.src_start_ms, w.start_ms)
        clamped_src_e = min(seg.src_end_ms, max(clamped_src_s + 1, w.end_ms))
        out_s = seg.out_start_ms + (clamped_src_s - seg.src_start_ms)
        out_e = seg.out_start_ms + (clamped_src_e - seg.src_start_ms)
        tagged_out_words.append((seg_i, Word(text=w.text, start_ms=out_s, end_ms=out_e)))

    captions = _build_synced_captions(
        tagged_out_words,
        edl.duration_ms,
        max_words=request.max_caption_words,
        max_gap_ms=request.max_caption_gap_ms,
    )

    return TranscriptCutPlan(
        edl=edl,
        kept_words_output=tuple(w for _, w in tagged_out_words),
        captions=captions,
        before_duration_ms=source_duration_ms,
        after_duration_ms=edl.duration_ms,
        removed_duration_ms=edl.removed_ms,
        fps=request.fps,
        max_boundary_drift_ms=max_drift_ms,
    )


def build_cut_timeline_record(
    plan: TranscriptCutPlan,
    *,
    source_asset_path: str,
    source_sha256: str,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
) -> dict[str, Any]:
    """Serialize a timeline.json-compatible before/after cut manifest and synced caption track."""
    return {
        "version": TIMELINE_VERSION,
        "width": width,
        "height": height,
        "fps": fps,
        "before_duration_ms": plan.before_duration_ms,
        "after_duration_ms": plan.after_duration_ms,
        "removed_duration_ms": plan.removed_duration_ms,
        "max_boundary_drift_ms": plan.max_boundary_drift_ms,
        "source_asset": {
            "path": source_asset_path,
            "sha256": source_sha256,
        },
        "cut_list": plan.edl.to_json(),
        "captions": [cap.model_dump() for cap in plan.captions],
    }


def build_cut_timeline_model(
    plan: TranscriptCutPlan,
    *,
    source_asset_path: str,
    source_sha256: str,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    caption_style: CaptionStyle | None = None,
) -> Timeline:
    """Build a canonical `Timeline` containing before/after durations, cut list, and synced word-level captions."""
    total = plan.after_duration_ms
    items: list[Any] = [VisualClip(asset_id="source", start_ms=0, duration_ms=total, motion="none")]
    for cap in plan.captions:
        start = min(cap.start_ms, total - 1)
        end = min(max(cap.start_ms + cap.duration_ms, start + 1), total)
        words = None
        if cap.words:
            words = [
                CaptionWord(
                    text=w.text[:100],
                    start_ms=max(start, min(end - 1, w.start_ms)),
                    end_ms=max(max(start, min(end - 1, w.start_ms)) + 1, min(end, w.end_ms)),
                )
                for w in cap.words
            ]
        items.append(Caption(text=cap.text[:200], start_ms=start, duration_ms=max(1, end - start), words=words))
    return Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=total,
        assets=[
            Asset(
                id="source",
                kind="video",
                path=source_asset_path,
                sha256=source_sha256,
                provenance=Provenance(source="upload", license="customer-owned"),
            )
        ],
        items=items,
        caption_style=caption_style if caption_style is not None else CaptionStyle(),
        before_duration_ms=plan.before_duration_ms,
        after_duration_ms=plan.after_duration_ms,
        removed_duration_ms=plan.removed_duration_ms,
        cut_list=plan.edl.to_json(),
    )


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k in _SAFE_ENV_KEYS if (v := os.environ.get(k))}
    env.setdefault("PATH", _DEFAULT_SAFE_PATH)
    return env


def _binary(name: Literal["ffmpeg", "ffprobe"]) -> str:
    exe = shutil.which(name, path=_scrubbed_env().get("PATH"))
    if not exe:
        raise TranscriptCutError(f"{name} is not installed")
    return exe


def _run_media_cmd(cmd: list[str], *, timeout_s: int) -> subprocess.CompletedProcess[str]:
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    try:
        proc = run_bounded(
            cmd,
            timeout=timeout_s,
            env=_scrubbed_env(),
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise TranscriptCutError(f"{Path(cmd[0]).name} timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise TranscriptCutError(f"{Path(cmd[0]).name} {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc

    if proc.returncode != 0:
        tail = (proc.stderr or "")[-1800:].strip()
        raise TranscriptCutError(f"{Path(cmd[0]).name} failed (exit {proc.returncode}): {tail}")
    return proc


@contextmanager
def _atomic_sibling_path(dst_path: Path) -> Iterator[Path]:
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst.suffix or ".tmp"
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.stem}.", suffix=suffix, dir=str(dst.parent))
    os.close(fd)
    tmp = Path(raw_tmp)
    try:
        yield tmp
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _probe_json(media_path: Path, *, timeout_s: int = 60) -> dict[str, Any]:
    proc = _run_media_cmd(
        [
            _binary("ffprobe"),
            "-hide_banner",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-probesize",
            "50M",
            "-analyzeduration",
            "20M",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        timeout_s=timeout_s,
    )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise TranscriptCutError("ffprobe returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise TranscriptCutError("ffprobe JSON root must be an object")
    return data


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class CutRenderReport:
    output_mp4: Path
    width: int
    height: int
    fps: int
    before_duration_ms: int
    after_duration_ms: int
    output_duration_ms: int
    video_duration_ms: int
    audio_duration_ms: int
    av_sync_drift_ms: int
    segments_kept: int
    removals_count: int
    timeline_json_path: Path | None


def render_transcript_cut_video(
    src_mp4: Path,
    out_mp4: Path,
    plan: TranscriptCutPlan,
    *,
    timeline_json_path: Path | None = None,
    burn_captions: bool = True,
    caption_style: CaptionStyle | None = None,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    timeout_s: int = 240,
) -> CutRenderReport:
    """Cut video + audio at exact frame/sample boundaries, burn synced captions, and emit timeline.json."""
    if width < 64 or width % 2 != 0 or height < 64 or height % 2 != 0:
        raise ValueError("width and height must be positive even integers >= 64")
    if fps not in _VALID_FPS:
        raise ValueError(f"fps must be one of {sorted(_VALID_FPS)}")

    src = Path(src_mp4)
    if not src.is_file():
        raise TranscriptCutError(f"source video not found: {src}")
    if not plan.edl.segments:
        raise TranscriptCutError("cut plan has zero kept segments")

    src_probe = _probe_json(src, timeout_s=min(timeout_s, 60))
    has_video = any(s.get("codec_type") == "video" for s in src_probe.get("streams", []))
    has_audio = any(s.get("codec_type") == "audio" for s in src_probe.get("streams", []))
    if not (has_video and has_audio):
        raise TranscriptCutError("source MP4 must contain both video and audio streams")

    dst = Path(out_mp4)
    dst.parent.mkdir(parents=True, exist_ok=True)
    style = caption_style if caption_style is not None else CaptionStyle()
    segs = plan.edl.segments
    num_segs = len(segs)
    sample_rate = 48000

    with tempfile.TemporaryDirectory(prefix=".transcript_cut_", dir=str(dst.parent)) as raw_work_dir:
        work_dir = Path(raw_work_dir)
        filters: list[str] = []

        v_split = f",split={num_segs}" + "".join(f"[vsrc_{k}]" for k in range(num_segs)) if num_segs > 1 else "[vsrc_0]"
        filters.append(
            f"[0:v]fps={fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=rgba{v_split}"
        )

        a_split = (
            f",asplit={num_segs}" + "".join(f"[asrc_{k}]" for k in range(num_segs)) if num_segs > 1 else "[asrc_0]"
        )
        filters.append(f"[0:a]aresample={sample_rate}{a_split}")

        for k, seg in enumerate(segs):
            sf = round(seg.src_start_ms * fps / 1000.0)
            ef = max(sf + 1, round(seg.src_end_ms * fps / 1000.0))
            ss = round(seg.src_start_ms * sample_rate / 1000.0)
            es = max(ss + 1, round(seg.src_end_ms * sample_rate / 1000.0))
            filters.append(f"[vsrc_{k}]trim=start_frame={sf}:end_frame={ef},setpts=N/({fps}*TB)[vseg_{k}]")
            filters.append(f"[asrc_{k}]atrim=start_sample={ss}:end_sample={es},asetpts=N/SR/TB[aseg_{k}]")

        if num_segs == 1:
            filters.append(f"[vseg_0]settb=1/{fps},setpts=N/({fps}*TB)[vcat]")
            filters.append("[aseg_0]anull[aout]")
        else:
            interleaved = "".join(f"[vseg_{k}][aseg_{k}]" for k in range(num_segs))
            filters.append(f"{interleaved}concat=n={num_segs}:v=1:a=1[vcat_raw][aout]")
            filters.append(f"[vcat_raw]settb=1/{fps},setpts=N/({fps}*TB)[vcat]")

        extra_inputs: list[str] = []
        v_cur = "vcat"
        if burn_captions and plan.captions:
            for i, cap in enumerate(plan.captions):
                cap_png = work_dir / f"cap_{i:03d}.png"
                ci = render_caption_png(cap.text, style, width, height, cap_png)
                extra_inputs += ["-threads", "1", "-protocol_whitelist", "file", "-i", str(ci.path)]
                start_s = cap.start_ms / 1000.0
                end_s = (cap.start_ms + cap.duration_ms) / 1000.0
                nxt = f"vcap_{i}"
                filters.append(
                    f"[{v_cur}][{1 + i}:v]overlay=x={ci.x}:y={ci.y}:"
                    f"enable='gte(t,{start_s:.4f})*lt(t,{end_s:.4f})'[{nxt}]"
                )
                v_cur = nxt

        filters.append(f"[{v_cur}]format=yuv420p,{BT709}[vfinal]")
        filter_script = work_dir / "cut_filters.txt"
        filter_script.write_text(";\n".join(filters), encoding="utf-8")

        expected_s = max(0.05, plan.after_duration_ms / 1000.0)
        rendered_mp4 = work_dir / "rendered_cut.mp4"
        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                "-protocol_whitelist",
                "file",
                "-i",
                str(src),
                *extra_inputs,
                "-/filter_complex",
                str(filter_script),
                "-map",
                "[vfinal]",
                "-map",
                "[aout]",
                "-t",
                f"{expected_s:.6f}",
                *BT709_OUT,
                *_FFMPEG_THREADS,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(sample_rate),
                "-movflags",
                "+faststart",
                str(rendered_mp4),
            ],
            timeout_s=timeout_s,
        )

        out_probe = _probe_json(rendered_mp4, timeout_s=min(timeout_s, 60))
        v_stream = next((s for s in out_probe.get("streams", []) if s.get("codec_type") == "video"), None)
        a_stream = next((s for s in out_probe.get("streams", []) if s.get("codec_type") == "audio"), None)
        if v_stream is None or a_stream is None:
            raise TranscriptCutError("rendered cut MP4 is missing video or audio stream")

        if v_stream.get("codec_name") != "h264" or a_stream.get("codec_name") != "aac":
            raise TranscriptCutError("rendered cut MP4 codecs do not match h264+aac")
        probed_w = int(v_stream.get("width") or 0)
        probed_h = int(v_stream.get("height") or 0)
        if (probed_w, probed_h) != (width, height):
            raise TranscriptCutError(f"rendered dimensions {probed_w}x{probed_h} != {width}x{height}")

        fmt_dur_s = float((out_probe.get("format") or {}).get("duration") or 0.0)
        v_dur_s = float(v_stream.get("duration") or fmt_dur_s)
        a_dur_s = float(a_stream.get("duration") or fmt_dur_s)
        output_duration_ms = round(fmt_dur_s * 1000.0)
        video_duration_ms = round(v_dur_s * 1000.0)
        audio_duration_ms = round(a_dur_s * 1000.0)
        av_sync_drift_ms = abs(video_duration_ms - audio_duration_ms)

        if abs(output_duration_ms - plan.after_duration_ms) > 150:
            raise TranscriptCutError(
                f"rendered output duration {output_duration_ms}ms drifted from planned {plan.after_duration_ms}ms"
            )
        max_allowed_av_drift = max(40, math.ceil(1000.0 / fps) + 15)
        if av_sync_drift_ms > max_allowed_av_drift:
            raise TranscriptCutError(f"A/V stream duration drift {av_sync_drift_ms}ms exceeds {max_allowed_av_drift}ms")

        os.replace(rendered_mp4, dst)

    written_tl: Path | None = None
    if timeline_json_path is not None:
        written_tl = Path(timeline_json_path)
        record = build_cut_timeline_record(
            plan,
            source_asset_path=src.name,
            source_sha256=_sha256_file(src),
            width=width,
            height=height,
            fps=fps,
        )
        with _atomic_sibling_path(written_tl) as tmp_tl:
            tmp_tl.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return CutRenderReport(
        output_mp4=dst,
        width=probed_w,
        height=probed_h,
        fps=fps,
        before_duration_ms=plan.before_duration_ms,
        after_duration_ms=plan.after_duration_ms,
        output_duration_ms=output_duration_ms,
        video_duration_ms=video_duration_ms,
        audio_duration_ms=audio_duration_ms,
        av_sync_drift_ms=av_sync_drift_ms,
        segments_kept=num_segs,
        removals_count=len(plan.edl.removals),
        timeline_json_path=written_tl,
    )


def resolve_tenant_cut_target(
    storage_root: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    relative_path: str | Path = "cut.mp4",
    *,
    session: Session,
) -> tuple[Job, Path]:
    """Enforce Job tenant ownership and strict tenant-directory confinement (404 semantics)."""
    if not isinstance(tenant_id, uuid.UUID) or not isinstance(job_id, uuid.UUID):
        raise TranscriptJobNotFoundError("job not found")

    job = session.get(Job, job_id)
    if job is None or job.tenant_id != tenant_id:
        raise TranscriptJobNotFoundError("job not found")

    rel_str = os.fspath(relative_path)
    if not isinstance(rel_str, str) or "\x00" in rel_str or not rel_str.strip():
        raise TranscriptJobNotFoundError("job not found")

    rel = Path(rel_str)
    if rel.is_absolute():
        raise TranscriptJobNotFoundError("job not found")

    tenant_root = (Path(storage_root).resolve() / str(tenant_id)).resolve()
    try:
        candidate = (tenant_root / rel).resolve()
    except OSError as exc:
        raise TranscriptJobNotFoundError("job not found") from exc

    if candidate == tenant_root or not candidate.is_relative_to(tenant_root):
        raise TranscriptJobNotFoundError("job not found")
    return job, candidate
