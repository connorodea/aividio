"""Timeline trim, split, and scene-duration child-job engine (roadmap task 08-005).

Implements pure frame-accurate timeline editing operations (``TrimClipOp``,
``SplitClipOp``, ``SetSceneDurationOp``), a keyboard-accessible undo/redo
editor session (``KeyboardCommand``, ``TimelineEditorSession``), hardlink-aware
asset sub-clipping (``materialize_edited_assets``), and a SQLite WAL child-job
lineage store (``TimelineChildJobStore``) with strict ``404`` tenant isolation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from video_studio import render
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionWord,
    Card,
    CutFx,
    Effects,
    SfxFx,
    Timeline,
    TransitionFx,
    VisualClip,
)

MIN_CLIP_MS: Final[int] = 200

_JOB_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]{3,128}$")
_TENANT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SLICE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^(?P<base>.+?)__slice_(?P<start>\d+)_(?P<dur>\d+)_(?P<seq>\d+)$")


class TimelineEditorError(ValueError):
    """Domain validation error for timeline trim/split/duration operations."""

    status_code: int = 422


class TimelineJobNotFoundError(TimelineEditorError):
    """Raised when a parent or child timeline job does not exist for the tenant."""

    status_code: int = 404


class _EditorBaseModel(BaseModel):
    """Base Pydantic model converting validation failures into ``TimelineEditorError``."""

    def __init__(self, **data: object) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            for err in exc.errors():
                raw = err.get("ctx", {}).get("error")
                if isinstance(raw, TimelineEditorError):
                    raise raw from None
            first_msg = exc.errors()[0].get("msg", "invalid timeline edit parameter")
            raise TimelineEditorError(str(first_msg)) from None


def snap_to_frame_ms(ms: int, fps: int) -> int:
    """Snap a millisecond timestamp to the nearest frame boundary at ``fps``."""
    if fps <= 0:
        raise TimelineEditorError("fps must be positive")
    if ms <= 0:
        return 0
    frame_idx = round(ms * fps / 1000.0)
    return round(frame_idx * 1000.0 / fps)


class TrimClipOp(_EditorBaseModel, frozen=True):
    """Trim leading and/or trailing milliseconds from ``scene_index`` with ripple shift."""

    op: Literal["trim_clip"] = "trim_clip"
    scene_index: int
    trim_in_ms: int = 0
    trim_out_ms: int = 0
    snap_to_frames: bool = False


class SplitClipOp(_EditorBaseModel, frozen=True):
    """Split ``scene_index`` at ``split_offset_ms`` into two contiguous scenes."""

    op: Literal["split_clip"] = "split_clip"
    scene_index: int
    split_offset_ms: int
    snap_to_frames: bool = False


class SetSceneDurationOp(_EditorBaseModel, frozen=True):
    """Stretch or shrink ``scene_index`` to ``duration_ms`` with ripple shift."""

    op: Literal["set_scene_duration"] = "set_scene_duration"
    scene_index: int
    duration_ms: int
    snap_to_frames: bool = False


TimelineOp = Annotated[
    TrimClipOp | SplitClipOp | SetSceneDurationOp,
    Field(discriminator="op"),
]
_TIMELINE_OP_ADAPTER: Final[TypeAdapter[TimelineOp]] = TypeAdapter(TimelineOp)


@dataclass(frozen=True, slots=True)
class AssetSliceSpec:
    """Single-generation slice coordinate against an original parent ``Asset``."""

    derived_asset_id: str
    source_asset_id: str
    kind: Literal["video", "audio"]
    start_ms: int
    duration_ms: int


@dataclass(frozen=True, slots=True)
class MaterializedAssetsResult:
    """Summary returned by ``materialize_edited_assets``."""

    timeline: Timeline
    child_asset_root: Path
    hardlinked_count: int
    sliced_count: int


def _parse_existing_slice(asset_id: str) -> tuple[str, int]:
    match = _SLICE_ID_RE.fullmatch(asset_id)
    if match is None:
        return asset_id, 0
    return match.group("base"), int(match.group("start"))


class _SliceAllocator:
    """Deterministic derived-asset allocator composing offsets back to parent assets."""

    def __init__(self, assets: Sequence[Asset]) -> None:
        self._assets_by_id: dict[str, Asset] = {a.id: a.model_copy(deep=True) for a in assets}
        self._counter = 0
        self.slice_plan: dict[str, AssetSliceSpec] = {}
        for asset in assets:
            match = _SLICE_ID_RE.fullmatch(asset.id)
            if match is not None and asset.kind in {"video", "audio"}:
                seq_num = int(match.group("seq"))
                self._counter = max(self._counter, seq_num)
                self.slice_plan[asset.id] = AssetSliceSpec(
                    derived_asset_id=asset.id,
                    source_asset_id=match.group("base"),
                    kind=asset.kind,  # type: ignore[arg-type]
                    start_ms=int(match.group("start")),
                    duration_ms=int(match.group("dur")),
                )

    def get_asset(self, asset_id: str) -> Asset:
        try:
            return self._assets_by_id[asset_id]
        except KeyError as exc:
            raise TimelineEditorError(f"unknown asset_id {asset_id!r}") from exc

    def allocate_slice(
        self,
        current_asset_id: str,
        *,
        local_offset_ms: int,
        duration_ms: int,
    ) -> str:
        cur_asset = self.get_asset(current_asset_id)
        if cur_asset.kind == "image":
            return cur_asset.id

        base_id, prior_offset_ms = _parse_existing_slice(cur_asset.id)
        if cur_asset.id in self.slice_plan:
            base_id = self.slice_plan[cur_asset.id].source_asset_id
            prior_offset_ms = self.slice_plan[cur_asset.id].start_ms

        abs_start_ms = prior_offset_ms + local_offset_ms
        self._counter += 1
        seq = self._counter
        derived_id = f"{base_id}__slice_{abs_start_ms}_{duration_ms}_{seq}"

        suffix = Path(cur_asset.path).suffix
        if not suffix:
            suffix = ".mp4" if cur_asset.kind == "video" else ".wav"
        rel_path = f"slices/{derived_id}{suffix}"
        synthetic_sha = hashlib.sha256(f"{cur_asset.sha256}:{abs_start_ms}:{duration_ms}:{seq}".encode()).hexdigest()

        derived_asset = Asset(
            id=derived_id,
            kind=cur_asset.kind,
            path=rel_path,
            sha256=synthetic_sha,
            provenance=cur_asset.provenance.model_copy(deep=True),
        )
        self._assets_by_id[derived_id] = derived_asset
        self.slice_plan[derived_id] = AssetSliceSpec(
            derived_asset_id=derived_id,
            source_asset_id=base_id,
            kind=cur_asset.kind,  # type: ignore[arg-type]
            start_ms=abs_start_ms,
            duration_ms=duration_ms,
        )
        return derived_id

    def referenced_assets(self, referenced_ids: set[str]) -> list[Asset]:
        return [a for a in self._assets_by_id.values() if a.id in referenced_ids]


def _validate_scene_index(visuals: Sequence[VisualClip], scene_index: int) -> VisualClip:
    if scene_index < 0 or scene_index >= len(visuals):
        raise TimelineEditorError(f"scene_index {scene_index} out of range for timeline with {len(visuals)} scenes")
    return visuals[scene_index]


def _fix_non_overlapping_captions(captions: list[Caption], total_dur_ms: int) -> list[Caption]:
    cleaned: list[Caption] = []
    sorted_caps = sorted(captions, key=lambda c: (c.start_ms, c.duration_ms))
    cursor = 0
    for cap in sorted_caps:
        start = max(cap.start_ms, cursor)
        end = min(cap.start_ms + cap.duration_ms, total_dur_ms)
        if end <= start:
            continue
        words: list[CaptionWord] | None = None
        if cap.words:
            kept_words: list[CaptionWord] = []
            w_cursor = start
            for w in cap.words:
                ws = max(w.start_ms, w_cursor)
                we = min(w.end_ms, end)
                if we > ws:
                    kept_words.append(CaptionWord(text=w.text, start_ms=ws, end_ms=we))
                    w_cursor = we
            if kept_words:
                words = kept_words
        cleaned.append(
            Caption(
                text=cap.text,
                start_ms=start,
                duration_ms=end - start,
                words=words,
            )
        )
        cursor = end
    return cleaned


def _remap_effects(
    effects: Effects | None,
    map_time,
    new_total_dur: int,
) -> Effects | None:
    if effects is None:
        return None
    new_transitions: list[TransitionFx] = []
    for tr in effects.transitions:
        ns = max(0, min(map_time(tr.start_ms), new_total_dur))
        ne = max(0, min(map_time(tr.start_ms + tr.duration_ms), new_total_dur))
        if ne > ns:
            new_transitions.append(
                TransitionFx(
                    asset_id=tr.asset_id,
                    start_ms=ns,
                    duration_ms=ne - ns,
                    blend=tr.blend,
                    opacity=tr.opacity,
                )
            )
    new_sfx: list[SfxFx] = []
    for sx in effects.sfx:
        ns = max(0, min(map_time(sx.start_ms), new_total_dur))
        ne = max(0, min(map_time(sx.start_ms + sx.duration_ms), new_total_dur))
        if ne > ns:
            new_sfx.append(
                SfxFx(
                    asset_id=sx.asset_id,
                    start_ms=ns,
                    duration_ms=ne - ns,
                    gain_db=sx.gain_db,
                )
            )
    return effects.model_copy(
        deep=True,
        update={"transitions": new_transitions, "sfx": new_sfx},
    )


def _apply_trim_op(
    tl: Timeline,
    op: TrimClipOp,
    allocator: _SliceAllocator,
) -> Timeline:
    visuals = tl.visuals()
    target = _validate_scene_index(visuals, op.scene_index)
    trim_in = snap_to_frame_ms(op.trim_in_ms, tl.fps) if op.snap_to_frames else op.trim_in_ms
    trim_out = snap_to_frame_ms(op.trim_out_ms, tl.fps) if op.snap_to_frames else op.trim_out_ms

    if trim_in < 0 or trim_out < 0:
        raise TimelineEditorError("trim_in_ms and trim_out_ms must be >= 0")

    old_dur = target.duration_ms
    new_dur = old_dur - trim_in - trim_out
    if new_dur < MIN_CLIP_MS:
        raise TimelineEditorError(f"trimmed scene duration {new_dur} ms is shorter than MIN_CLIP_MS ({MIN_CLIP_MS} ms)")
    if trim_in == 0 and trim_out == 0:
        return tl.model_copy(deep=True)

    s0 = target.start_ms
    s1 = s0 + old_dur
    keep_start = s0 + trim_in
    keep_end = s1 - trim_out
    delta_ms = -(trim_in + trim_out)
    new_total_dur = tl.duration_ms + delta_ms

    def map_time(t: int) -> int:
        if t <= s0:
            return t
        if t <= keep_start:
            return s0
        if t <= keep_end:
            return s0 + (t - keep_start)
        if t <= s1:
            return s0 + new_dur
        return t + delta_ms

    new_visuals: list[VisualClip] = []
    for idx, v in enumerate(visuals):
        if idx < op.scene_index:
            new_visuals.append(v.model_copy(deep=True))
        elif idx == op.scene_index:
            sliced_vid_id = allocator.allocate_slice(
                v.asset_id,
                local_offset_ms=trim_in,
                duration_ms=new_dur,
            )
            new_visuals.append(
                VisualClip(
                    asset_id=sliced_vid_id,
                    start_ms=s0,
                    duration_ms=new_dur,
                    motion=v.motion,
                )
            )
        else:
            new_visuals.append(
                VisualClip(
                    asset_id=v.asset_id,
                    start_ms=v.start_ms + delta_ms,
                    duration_ms=v.duration_ms,
                    motion=v.motion,
                )
            )

    new_audio: list[AudioClip] = []
    for a in tl.audio():
        a_start = a.start_ms
        a_end = a.start_ms + a.duration_ms
        if a_end <= s0:
            new_audio.append(a.model_copy(deep=True))
        elif a_start >= s1:
            new_audio.append(
                AudioClip(
                    asset_id=a.asset_id,
                    start_ms=a_start + delta_ms,
                    duration_ms=a.duration_ms,
                    gain_db=a.gain_db,
                )
            )
        else:
            # Handle before-scene, kept-in-scene, and after-scene segments cleanly
            if a_start < s0:
                pre_dur = s0 - a_start
                pre_id = allocator.allocate_slice(a.asset_id, local_offset_ms=0, duration_ms=pre_dur)
                new_audio.append(
                    AudioClip(
                        asset_id=pre_id,
                        start_ms=a_start,
                        duration_ms=pre_dur,
                        gain_db=a.gain_db,
                    )
                )
            ov_start = max(a_start, keep_start)
            ov_end = min(a_end, keep_end)
            if ov_end > ov_start:
                in_offset = ov_start - a_start
                in_dur = ov_end - ov_start
                in_id = (
                    a.asset_id
                    if (in_offset == 0 and in_dur == a.duration_ms)
                    else allocator.allocate_slice(
                        a.asset_id,
                        local_offset_ms=in_offset,
                        duration_ms=in_dur,
                    )
                )
                new_audio.append(
                    AudioClip(
                        asset_id=in_id,
                        start_ms=s0 + (ov_start - keep_start),
                        duration_ms=in_dur,
                        gain_db=a.gain_db,
                    )
                )
            if a_end > s1:
                post_offset = s1 - a_start
                post_dur = a_end - s1
                post_id = allocator.allocate_slice(
                    a.asset_id,
                    local_offset_ms=post_offset,
                    duration_ms=post_dur,
                )
                new_audio.append(
                    AudioClip(
                        asset_id=post_id,
                        start_ms=s0 + new_dur,
                        duration_ms=post_dur,
                        gain_db=a.gain_db,
                    )
                )

    raw_captions: list[Caption] = []
    for c in tl.captions():
        ns = map_time(c.start_ms)
        ne = map_time(c.start_ms + c.duration_ms)
        if ne <= ns:
            continue
        if c.words:
            mapped_words: list[CaptionWord] = []
            for w in c.words:
                ws = map_time(w.start_ms)
                we = map_time(w.end_ms)
                if we > ws:
                    mapped_words.append(CaptionWord(text=w.text, start_ms=ws, end_ms=we))
            if not mapped_words:
                continue
            text = c.text if len(mapped_words) == len(c.words) else " ".join(w.text for w in mapped_words)
            ns = min(ns, mapped_words[0].start_ms)
            ne = max(ne, mapped_words[-1].end_ms)
            raw_captions.append(Caption(text=text, start_ms=ns, duration_ms=ne - ns, words=mapped_words))
        else:
            raw_captions.append(Caption(text=c.text, start_ms=ns, duration_ms=ne - ns))

    new_captions = _fix_non_overlapping_captions(raw_captions, new_total_dur)

    new_cards: list[Card] = []
    for card in tl.cards():
        ns = map_time(card.start_ms)
        ne = map_time(card.start_ms + card.duration_ms)
        if ne > ns:
            new_cards.append(
                card.model_copy(
                    deep=True,
                    update={"start_ms": ns, "duration_ms": ne - ns},
                )
            )

    valid_cut_starts = {v.start_ms for v in new_visuals[1:]}
    new_cuts: list[CutFx] = []
    seen_cuts: set[int] = set()
    for cut in tl.cuts:
        mapped_at = cut.at_ms if cut.at_ms <= s0 else cut.at_ms + delta_ms
        if mapped_at in valid_cut_starts and mapped_at not in seen_cuts:
            seen_cuts.add(mapped_at)
            new_cuts.append(CutFx(at_ms=mapped_at, name=cut.name, duration_ms=cut.duration_ms))

    new_items = [*new_visuals, *new_audio, *new_captions, *new_cards]
    ref_ids = {i.asset_id for i in new_items if i.type in {"visual", "audio"}}
    return Timeline(
        version=tl.version,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        duration_ms=new_total_dur,
        assets=allocator.referenced_assets(ref_ids),
        items=new_items,
        caption_style=tl.caption_style.model_copy(deep=True),
        effects=_remap_effects(tl.effects, map_time, new_total_dur),
        cuts=new_cuts,
        caption_preset=tl.caption_preset.model_copy(deep=True) if tl.caption_preset else None,
        caption_font=tl.caption_font.model_copy(deep=True) if tl.caption_font else None,
    )


def _split_caption_at_boundary(cap: Caption, split_abs: int) -> list[Caption]:
    c_start = cap.start_ms
    c_end = cap.start_ms + cap.duration_ms
    if c_end <= split_abs or c_start >= split_abs:
        return [cap.model_copy(deep=True)]

    if cap.words:
        left_words: list[CaptionWord] = []
        right_words: list[CaptionWord] = []
        for w in cap.words:
            if w.end_ms <= split_abs:
                left_words.append(w.model_copy(deep=True))
            elif w.start_ms >= split_abs:
                right_words.append(w.model_copy(deep=True))
            else:
                mid = (w.start_ms + w.end_ms) / 2.0
                if mid <= split_abs:
                    left_words.append(CaptionWord(text=w.text, start_ms=w.start_ms, end_ms=split_abs))
                else:
                    right_words.append(CaptionWord(text=w.text, start_ms=split_abs, end_ms=w.end_ms))
        if not left_words and right_words:
            return [
                Caption(
                    text=" ".join(w.text for w in right_words),
                    start_ms=split_abs,
                    duration_ms=c_end - split_abs,
                    words=right_words,
                )
            ]
        if left_words and not right_words:
            return [
                Caption(
                    text=" ".join(w.text for w in left_words),
                    start_ms=c_start,
                    duration_ms=split_abs - c_start,
                    words=left_words,
                )
            ]
        return [
            Caption(
                text=" ".join(w.text for w in left_words),
                start_ms=c_start,
                duration_ms=split_abs - c_start,
                words=left_words,
            ),
            Caption(
                text=" ".join(w.text for w in right_words),
                start_ms=split_abs,
                duration_ms=c_end - split_abs,
                words=right_words,
            ),
        ]

    tokens = cap.text.split()
    left_dur = split_abs - c_start
    right_dur = c_end - split_abs
    if len(tokens) <= 1:
        if left_dur >= right_dur:
            return [Caption(text=cap.text, start_ms=c_start, duration_ms=left_dur)]
        return [Caption(text=cap.text, start_ms=split_abs, duration_ms=right_dur)]

    ratio = left_dur / cap.duration_ms
    pivot = min(max(1, round(len(tokens) * ratio)), len(tokens) - 1)
    return [
        Caption(text=" ".join(tokens[:pivot]), start_ms=c_start, duration_ms=left_dur),
        Caption(text=" ".join(tokens[pivot:]), start_ms=split_abs, duration_ms=right_dur),
    ]


def _apply_split_op(
    tl: Timeline,
    op: SplitClipOp,
    allocator: _SliceAllocator,
) -> Timeline:
    visuals = tl.visuals()
    target = _validate_scene_index(visuals, op.scene_index)
    offset = snap_to_frame_ms(op.split_offset_ms, tl.fps) if op.snap_to_frames else op.split_offset_ms
    if offset < MIN_CLIP_MS or (target.duration_ms - offset) < MIN_CLIP_MS:
        raise TimelineEditorError(
            f"split_offset_ms {offset} must leave at least {MIN_CLIP_MS} ms on both sides "
            f"(scene duration is {target.duration_ms} ms)"
        )

    s0 = target.start_ms
    split_abs = s0 + offset
    right_dur = target.duration_ms - offset

    left_vid_id = allocator.allocate_slice(target.asset_id, local_offset_ms=0, duration_ms=offset)
    right_vid_id = allocator.allocate_slice(
        target.asset_id,
        local_offset_ms=offset,
        duration_ms=right_dur,
    )

    new_visuals: list[VisualClip] = []
    for idx, v in enumerate(visuals):
        if idx != op.scene_index:
            new_visuals.append(v.model_copy(deep=True))
        else:
            new_visuals.append(
                VisualClip(
                    asset_id=left_vid_id,
                    start_ms=s0,
                    duration_ms=offset,
                    motion=v.motion,
                )
            )
            new_visuals.append(
                VisualClip(
                    asset_id=right_vid_id,
                    start_ms=split_abs,
                    duration_ms=right_dur,
                    motion=v.motion,
                )
            )

    new_audio: list[AudioClip] = []
    for a in tl.audio():
        a_start = a.start_ms
        a_end = a.start_ms + a.duration_ms
        if a_start < split_abs < a_end:
            left_a_dur = split_abs - a_start
            right_a_dur = a_end - split_abs
            left_a_id = allocator.allocate_slice(
                a.asset_id,
                local_offset_ms=0,
                duration_ms=left_a_dur,
            )
            right_a_id = allocator.allocate_slice(
                a.asset_id,
                local_offset_ms=left_a_dur,
                duration_ms=right_a_dur,
            )
            new_audio.append(
                AudioClip(
                    asset_id=left_a_id,
                    start_ms=a_start,
                    duration_ms=left_a_dur,
                    gain_db=a.gain_db,
                )
            )
            new_audio.append(
                AudioClip(
                    asset_id=right_a_id,
                    start_ms=split_abs,
                    duration_ms=right_a_dur,
                    gain_db=a.gain_db,
                )
            )
        else:
            new_audio.append(a.model_copy(deep=True))

    new_captions: list[Caption] = []
    for c in tl.captions():
        new_captions.extend(_split_caption_at_boundary(c, split_abs))
    new_captions = _fix_non_overlapping_captions(new_captions, tl.duration_ms)

    new_cards = [card.model_copy(deep=True) for card in tl.cards()]
    new_cuts = [cut.model_copy(deep=True) for cut in tl.cuts]

    new_items = [*new_visuals, *new_audio, *new_captions, *new_cards]
    ref_ids = {i.asset_id for i in new_items if i.type in {"visual", "audio"}}
    return Timeline(
        version=tl.version,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        duration_ms=tl.duration_ms,
        assets=allocator.referenced_assets(ref_ids),
        items=new_items,
        caption_style=tl.caption_style.model_copy(deep=True),
        effects=tl.effects.model_copy(deep=True) if tl.effects else None,
        cuts=new_cuts,
        caption_preset=tl.caption_preset.model_copy(deep=True) if tl.caption_preset else None,
        caption_font=tl.caption_font.model_copy(deep=True) if tl.caption_font else None,
    )


def _apply_set_duration_op(
    tl: Timeline,
    op: SetSceneDurationOp,
    allocator: _SliceAllocator,
) -> Timeline:
    visuals = tl.visuals()
    target = _validate_scene_index(visuals, op.scene_index)
    next_dur = snap_to_frame_ms(op.duration_ms, tl.fps) if op.snap_to_frames else op.duration_ms
    if next_dur < MIN_CLIP_MS:
        raise TimelineEditorError(f"duration_ms {next_dur} must be >= MIN_CLIP_MS ({MIN_CLIP_MS} ms)")
    old_dur = target.duration_ms
    if next_dur == old_dur:
        return tl.model_copy(deep=True)

    s0 = target.start_ms
    s1 = s0 + old_dur
    delta_ms = next_dur - old_dur
    new_total_dur = tl.duration_ms + delta_ms
    scale = next_dur / float(old_dur)

    def scale_time(t: int) -> int:
        if t <= s0:
            return t
        if t <= s1:
            return s0 + round((t - s0) * scale)
        return t + delta_ms

    new_visuals: list[VisualClip] = []
    for idx, v in enumerate(visuals):
        if idx < op.scene_index:
            new_visuals.append(v.model_copy(deep=True))
        elif idx == op.scene_index:
            new_visuals.append(
                VisualClip(
                    asset_id=v.asset_id,
                    start_ms=s0,
                    duration_ms=next_dur,
                    motion=v.motion,
                )
            )
        else:
            new_visuals.append(
                VisualClip(
                    asset_id=v.asset_id,
                    start_ms=v.start_ms + delta_ms,
                    duration_ms=v.duration_ms,
                    motion=v.motion,
                )
            )

    new_audio: list[AudioClip] = []
    for a in tl.audio():
        a_start = a.start_ms
        a_end = a.start_ms + a.duration_ms
        if a_end <= s0:
            new_audio.append(a.model_copy(deep=True))
        elif a_start >= s1:
            new_audio.append(
                AudioClip(
                    asset_id=a.asset_id,
                    start_ms=a_start + delta_ms,
                    duration_ms=a.duration_ms,
                    gain_db=a.gain_db,
                )
            )
        else:
            mapped_start = scale_time(a_start)
            max_avail = (s0 + next_dur) - mapped_start if a_end <= s1 else (new_total_dur - mapped_start)
            clamped_dur = min(a.duration_ms, max_avail)
            if clamped_dur <= 0:
                continue
            aud_id = (
                allocator.allocate_slice(a.asset_id, local_offset_ms=0, duration_ms=clamped_dur)
                if clamped_dur < a.duration_ms
                else a.asset_id
            )
            new_audio.append(
                AudioClip(
                    asset_id=aud_id,
                    start_ms=mapped_start,
                    duration_ms=clamped_dur,
                    gain_db=a.gain_db,
                )
            )

    raw_captions: list[Caption] = []
    for c in tl.captions():
        ns = scale_time(c.start_ms)
        ne = max(ns + 1, min(scale_time(c.start_ms + c.duration_ms), new_total_dur))
        if ns >= new_total_dur or ne <= ns:
            continue
        if c.words:
            scaled_words: list[CaptionWord] = []
            for w in c.words:
                ws = scale_time(w.start_ms)
                we = max(ws + 1, min(scale_time(w.end_ms), ne))
                if ws < ne and we > ws:
                    scaled_words.append(CaptionWord(text=w.text, start_ms=ws, end_ms=we))
            raw_captions.append(
                Caption(
                    text=c.text,
                    start_ms=ns,
                    duration_ms=ne - ns,
                    words=scaled_words or None,
                )
            )
        else:
            raw_captions.append(Caption(text=c.text, start_ms=ns, duration_ms=ne - ns))

    new_captions = _fix_non_overlapping_captions(raw_captions, new_total_dur)

    new_cards: list[Card] = []
    for card in tl.cards():
        ns = scale_time(card.start_ms)
        ne = min(scale_time(card.start_ms + card.duration_ms), new_total_dur)
        if ne > ns:
            new_cards.append(
                card.model_copy(
                    deep=True,
                    update={"start_ms": ns, "duration_ms": ne - ns},
                )
            )

    valid_cut_starts = {v.start_ms for v in new_visuals[1:]}
    new_cuts: list[CutFx] = []
    seen_cuts: set[int] = set()
    for cut in tl.cuts:
        mapped_at = scale_time(cut.at_ms)
        if mapped_at in valid_cut_starts and mapped_at not in seen_cuts:
            seen_cuts.add(mapped_at)
            new_cuts.append(CutFx(at_ms=mapped_at, name=cut.name, duration_ms=cut.duration_ms))

    new_items = [*new_visuals, *new_audio, *new_captions, *new_cards]
    ref_ids = {i.asset_id for i in new_items if i.type in {"visual", "audio"}}
    return Timeline(
        version=tl.version,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        duration_ms=new_total_dur,
        assets=allocator.referenced_assets(ref_ids),
        items=new_items,
        caption_style=tl.caption_style.model_copy(deep=True),
        effects=_remap_effects(tl.effects, scale_time, new_total_dur),
        cuts=new_cuts,
        caption_preset=tl.caption_preset.model_copy(deep=True) if tl.caption_preset else None,
        caption_font=tl.caption_font.model_copy(deep=True) if tl.caption_font else None,
    )


def apply_timeline_ops_with_plan(
    tl: Timeline,
    ops: Sequence[TimelineOp],
) -> tuple[Timeline, dict[str, AssetSliceSpec]]:
    """Apply ``ops`` sequentially without mutating ``tl``, returning ``(Timeline, slice_plan)``."""
    current = tl.model_copy(deep=True)
    allocator = _SliceAllocator(current.assets)
    for op in ops:
        if isinstance(op, TrimClipOp):
            current = _apply_trim_op(current, op, allocator)
        elif isinstance(op, SplitClipOp):
            current = _apply_split_op(current, op, allocator)
        elif isinstance(op, SetSceneDurationOp):
            current = _apply_set_duration_op(current, op, allocator)
        else:
            raise TimelineEditorError(f"unsupported timeline operation: {op!r}")
    ref_ids = {a.id for a in current.assets}
    filtered_plan = {aid: spec for aid, spec in allocator.slice_plan.items() if aid in ref_ids}
    return current, filtered_plan


def apply_timeline_ops(tl: Timeline, ops: Sequence[TimelineOp]) -> Timeline:
    """Pure transformation applying ``ops`` sequentially and returning a validated ``Timeline``."""
    edited, _ = apply_timeline_ops_with_plan(tl, ops)
    return edited


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _link_or_copy(src: Path, dst: Path) -> bool:
    """Hardlink ``src`` to ``dst`` when on the same filesystem; return True if hardlinked."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
        return True
    except OSError:
        shutil.copy2(src, dst)
        return False


def _ffmpeg_slice_media(
    *,
    src_path: Path,
    dst_path: Path,
    kind: Literal["video", "audio"],
    start_ms: int,
    duration_ms: int,
    fps: int,
) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise TimelineEditorError("ffmpeg binary is required to slice trimmed/split media")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_path.with_name(f".{dst_path.name}.{os.getpid()}.part{dst_path.suffix}")
    try:
        if kind == "video":
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{start_ms / 1000.0:.3f}",
                "-i",
                str(src_path),
                "-t",
                f"{duration_ms / 1000.0:.3f}",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                str(tmp_dst),
            ]
        else:
            ext = dst_path.suffix.lower()
            if ext == ".wav":
                codec_args = ["-c:a", "pcm_s16le"]
            elif ext == ".mp3":
                codec_args = ["-c:a", "libmp3lame", "-b:a", "192k"]
            else:
                codec_args = ["-c:a", "aac", "-b:a", "160k"]
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{start_ms / 1000.0:.3f}",
                "-i",
                str(src_path),
                "-t",
                f"{duration_ms / 1000.0:.3f}",
                "-vn",
                *codec_args,
                str(tmp_dst),
            ]
        proc = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace")[-500:]
            raise TimelineEditorError(f"ffmpeg media slice failed: {err}")
        os.replace(tmp_dst, dst_path)
    finally:
        tmp_dst.unlink(missing_ok=True)


def materialize_edited_assets(
    *,
    parent_tl: Timeline,
    edited_tl: Timeline,
    parent_asset_root: Path,
    child_asset_root: Path,
    slice_plan: dict[str, AssetSliceSpec] | None = None,
) -> MaterializedAssetsResult:
    """Materialize ``edited_tl`` assets into ``child_asset_root`` using ``os.link`` + FFmpeg slices."""
    parent_by_id = {a.id: a for a in parent_tl.assets}
    plan = dict(slice_plan or {})

    for asset in edited_tl.assets:
        if asset.id not in plan and asset.kind in {"video", "audio"}:
            match = _SLICE_ID_RE.fullmatch(asset.id)
            if match is not None:
                plan[asset.id] = AssetSliceSpec(
                    derived_asset_id=asset.id,
                    source_asset_id=match.group("base"),
                    kind=asset.kind,  # type: ignore[arg-type]
                    start_ms=int(match.group("start")),
                    duration_ms=int(match.group("dur")),
                )

    child_asset_root.mkdir(parents=True, exist_ok=True)
    resolved_child_root = child_asset_root.resolve()
    resolved_parent_root = parent_asset_root.resolve()

    hardlinked_count = 0
    sliced_count = 0
    updated_assets: list[Asset] = []

    for asset in edited_tl.assets:
        if ".." in Path(asset.path).parts:
            raise TimelineEditorError("asset relative path cannot contain '..'")
        dst_path = (resolved_child_root / asset.path).resolve()
        if not dst_path.is_relative_to(resolved_child_root):
            raise TimelineEditorError("asset path escapes child_asset_root")

        if asset.id in plan:
            spec = plan[asset.id]
            src_asset = parent_by_id.get(spec.source_asset_id)
            if src_asset is None:
                raise TimelineEditorError(f"missing parent asset {spec.source_asset_id!r} for derived slice")
            src_path = (resolved_parent_root / src_asset.path).resolve()
            if not src_path.is_relative_to(resolved_parent_root) or not src_path.is_file():
                raise TimelineEditorError("parent source media file is missing or invalid")
            _ffmpeg_slice_media(
                src_path=src_path,
                dst_path=dst_path,
                kind=spec.kind,
                start_ms=spec.start_ms,
                duration_ms=spec.duration_ms,
                fps=edited_tl.fps,
            )
            sliced_count += 1
            real_sha = _sha256_file(dst_path)
            updated_assets.append(asset.model_copy(deep=True, update={"sha256": real_sha}))
        else:
            src_asset = parent_by_id.get(asset.id)
            if src_asset is None:
                raise TimelineEditorError(f"unknown asset {asset.id!r} in edited timeline")
            src_path = (resolved_parent_root / src_asset.path).resolve()
            if not src_path.is_relative_to(resolved_parent_root) or not src_path.is_file():
                raise TimelineEditorError("parent asset file is missing or invalid")
            if _link_or_copy(src_path, dst_path):
                hardlinked_count += 1
            real_sha = _sha256_file(dst_path)
            updated_assets.append(asset.model_copy(deep=True, update={"sha256": real_sha}))

    if edited_tl.caption_font is not None:
        font_rel = edited_tl.caption_font.path
        if ".." in Path(font_rel).parts:
            raise TimelineEditorError("caption_font path cannot contain '..'")
        font_src = (resolved_parent_root / font_rel).resolve()
        font_dst = (resolved_child_root / font_rel).resolve()
        if font_src.is_file() and font_dst.is_relative_to(resolved_child_root):
            _link_or_copy(font_src, font_dst)

    materialized_tl = edited_tl.model_copy(deep=True, update={"assets": updated_assets})
    return MaterializedAssetsResult(
        timeline=materialized_tl,
        child_asset_root=child_asset_root,
        hardlinked_count=hardlinked_count,
        sliced_count=sliced_count,
    )


KeyboardAction = Literal[
    "step_frame_left",
    "step_frame_right",
    "jump_prev_cut",
    "jump_next_cut",
    "select_scene",
    "split_at_playhead",
    "trim_in_to_playhead",
    "trim_out_to_playhead",
    "nudge_duration_ms",
    "undo",
    "redo",
]

_KEY_BINDINGS: Final[dict[str, tuple[KeyboardAction, dict[str, int]]]] = {
    "ArrowLeft": ("step_frame_left", {}),
    "ArrowRight": ("step_frame_right", {}),
    "ArrowUp": ("jump_prev_cut", {}),
    "Home": ("jump_prev_cut", {"to_edge": 1}),
    "ArrowDown": ("jump_next_cut", {}),
    "End": ("jump_next_cut", {"to_edge": 1}),
    "KeyS": ("split_at_playhead", {}),
    "BracketLeft": ("trim_in_to_playhead", {}),
    "BracketRight": ("trim_out_to_playhead", {}),
    "Equal": ("nudge_duration_ms", {"delta_ms": 100}),
    "Minus": ("nudge_duration_ms", {"delta_ms": -100}),
    "Mod+KeyZ": ("undo", {}),
    "Mod+Shift+KeyZ": ("redo", {}),
    **{f"Digit{d}": ("select_scene", {"scene_index": d - 1}) for d in range(1, 10)},
}


class KeyboardCommand(_EditorBaseModel, frozen=True):
    """Normalized keyboard command dispatched to ``TimelineEditorSession``."""

    action: KeyboardAction
    scene_index: int | None = None
    delta_ms: int = 100
    to_edge: int = 0

    @classmethod
    def from_key(cls, key_combo: str) -> KeyboardCommand:
        binding = _KEY_BINDINGS.get(key_combo)
        if binding is None:
            raise TimelineEditorError(f"unbound keyboard shortcut {key_combo!r}")
        action, kwargs = binding
        return cls(action=action, **kwargs)


@dataclass(frozen=True, slots=True)
class EditorStateSnapshot:
    """ARIA-ready immutable state snapshot emitted after every session transition."""

    playhead_ms: int
    frame_index: int
    selected_scene_index: int
    scene_count: int
    duration_ms: int
    can_undo: bool
    can_redo: bool
    undo_depth: int
    redo_depth: int
    announcement: str


@dataclass(frozen=True, slots=True)
class _HistoryEntry:
    timeline: Timeline
    ops: tuple[TimelineOp, ...]
    playhead_ms: int
    selected_scene_index: int


class TimelineEditorSession:
    """Deterministic keyboard-accessible timeline editor state machine with undo/redo."""

    def __init__(self, timeline: Timeline) -> None:
        self._timeline = timeline.model_copy(deep=True)
        self._ops: list[TimelineOp] = []
        self._playhead_ms = 0
        self._selected_scene_index = 0
        self._undo_stack: list[_HistoryEntry] = []
        self._redo_stack: list[_HistoryEntry] = []
        self._announcement = (
            f"Loaded timeline with {len(self._timeline.visuals())} scenes, duration {self._timeline.duration_ms} ms."
        )

    @property
    def timeline(self) -> Timeline:
        return self._timeline.model_copy(deep=True)

    @property
    def applied_ops(self) -> tuple[TimelineOp, ...]:
        return tuple(self._ops)

    def _scene_at_ms(self, ms: int) -> int:
        visuals = self._timeline.visuals()
        for idx, v in enumerate(visuals):
            if v.start_ms <= ms < v.start_ms + v.duration_ms:
                return idx
        return max(0, len(visuals) - 1)

    def _push_undo(self) -> None:
        self._undo_stack.append(
            _HistoryEntry(
                timeline=self._timeline.model_copy(deep=True),
                ops=tuple(self._ops),
                playhead_ms=self._playhead_ms,
                selected_scene_index=self._selected_scene_index,
            )
        )
        self._redo_stack.clear()

    def seek_ms(self, playhead_ms: int) -> EditorStateSnapshot:
        if playhead_ms < 0 or playhead_ms > self._timeline.duration_ms:
            raise TimelineEditorError("playhead_ms out of timeline range")
        self._playhead_ms = playhead_ms
        self._selected_scene_index = self._scene_at_ms(playhead_ms)
        self._announcement = f"Playhead at {self._playhead_ms} ms in scene {self._selected_scene_index + 1}."
        return self.snapshot()

    def snapshot(self) -> EditorStateSnapshot:
        frame_idx = round(self._playhead_ms * self._timeline.fps / 1000.0)
        return EditorStateSnapshot(
            playhead_ms=self._playhead_ms,
            frame_index=frame_idx,
            selected_scene_index=self._selected_scene_index,
            scene_count=len(self._timeline.visuals()),
            duration_ms=self._timeline.duration_ms,
            can_undo=bool(self._undo_stack),
            can_redo=bool(self._redo_stack),
            undo_depth=len(self._undo_stack),
            redo_depth=len(self._redo_stack),
            announcement=self._announcement,
        )

    def dispatch(self, cmd: KeyboardCommand) -> EditorStateSnapshot:
        fps = self._timeline.fps
        visuals = self._timeline.visuals()

        if cmd.action == "step_frame_left":
            cur_frame = round(self._playhead_ms * fps / 1000.0)
            next_frame = max(0, cur_frame - 1)
            self._playhead_ms = min(
                self._timeline.duration_ms,
                round(next_frame * 1000.0 / fps),
            )
            self._selected_scene_index = self._scene_at_ms(self._playhead_ms)
            self._announcement = f"Frame {next_frame} at {self._playhead_ms} ms."
            return self.snapshot()

        if cmd.action == "step_frame_right":
            cur_frame = round(self._playhead_ms * fps / 1000.0)
            max_frame = round(self._timeline.duration_ms * fps / 1000.0)
            next_frame = min(max_frame, cur_frame + 1)
            self._playhead_ms = min(
                self._timeline.duration_ms,
                round(next_frame * 1000.0 / fps),
            )
            self._selected_scene_index = self._scene_at_ms(self._playhead_ms)
            self._announcement = f"Frame {next_frame} at {self._playhead_ms} ms."
            return self.snapshot()

        if cmd.action == "jump_prev_cut":
            if cmd.to_edge:
                self._playhead_ms = 0
            else:
                boundaries = [0, *(v.start_ms for v in visuals[1:])]
                prev_cuts = [b for b in boundaries if b < self._playhead_ms]
                self._playhead_ms = prev_cuts[-1] if prev_cuts else 0
            self._selected_scene_index = self._scene_at_ms(self._playhead_ms)
            self._announcement = f"Jumped to cut at {self._playhead_ms} ms, scene {self._selected_scene_index + 1}."
            return self.snapshot()

        if cmd.action == "jump_next_cut":
            if cmd.to_edge:
                self._playhead_ms = self._timeline.duration_ms
            else:
                boundaries = [*(v.start_ms for v in visuals[1:]), self._timeline.duration_ms]
                next_cuts = [b for b in boundaries if b > self._playhead_ms]
                self._playhead_ms = next_cuts[0] if next_cuts else self._timeline.duration_ms
            self._selected_scene_index = self._scene_at_ms(self._playhead_ms)
            self._announcement = f"Jumped to cut at {self._playhead_ms} ms, scene {self._selected_scene_index + 1}."
            return self.snapshot()

        if cmd.action == "select_scene":
            if cmd.scene_index is None:
                raise TimelineEditorError("select_scene requires scene_index")
            scene = _validate_scene_index(visuals, cmd.scene_index)
            self._selected_scene_index = cmd.scene_index
            self._playhead_ms = scene.start_ms
            self._announcement = f"Selected scene {cmd.scene_index + 1} of {len(visuals)} ({scene.duration_ms} ms)."
            return self.snapshot()

        if cmd.action == "split_at_playhead":
            idx = self._scene_at_ms(self._playhead_ms)
            scene = visuals[idx]
            offset = self._playhead_ms - scene.start_ms
            op = SplitClipOp(scene_index=idx, split_offset_ms=offset)
            next_tl = apply_timeline_ops(self._timeline, [op])
            self._push_undo()
            self._timeline = next_tl
            self._ops.append(op)
            self._selected_scene_index = idx + 1
            self._announcement = (
                f"Split scene {idx + 1} at {self._playhead_ms} ms; timeline now has {len(next_tl.visuals())} scenes."
            )
            return self.snapshot()

        if cmd.action == "trim_in_to_playhead":
            scene = _validate_scene_index(visuals, self._selected_scene_index)
            trim_in = self._playhead_ms - scene.start_ms
            if trim_in <= 0:
                raise TimelineEditorError("playhead must be inside selected scene to trim start")
            op = TrimClipOp(
                scene_index=self._selected_scene_index,
                trim_in_ms=trim_in,
                trim_out_ms=0,
            )
            next_tl = apply_timeline_ops(self._timeline, [op])
            self._push_undo()
            self._timeline = next_tl
            self._ops.append(op)
            self._playhead_ms = scene.start_ms
            self._announcement = (
                f"Trimmed {trim_in} ms from start of scene {self._selected_scene_index + 1}; "
                f"total duration {next_tl.duration_ms} ms."
            )
            return self.snapshot()

        if cmd.action == "trim_out_to_playhead":
            scene = _validate_scene_index(visuals, self._selected_scene_index)
            scene_end = scene.start_ms + scene.duration_ms
            trim_out = scene_end - self._playhead_ms
            if trim_out <= 0 or self._playhead_ms <= scene.start_ms:
                raise TimelineEditorError("playhead must be inside selected scene to trim end")
            op = TrimClipOp(
                scene_index=self._selected_scene_index,
                trim_in_ms=0,
                trim_out_ms=trim_out,
            )
            next_tl = apply_timeline_ops(self._timeline, [op])
            self._push_undo()
            self._timeline = next_tl
            self._ops.append(op)
            self._playhead_ms = min(self._playhead_ms, next_tl.duration_ms)
            self._announcement = (
                f"Trimmed {trim_out} ms from end of scene {self._selected_scene_index + 1}; "
                f"total duration {next_tl.duration_ms} ms."
            )
            return self.snapshot()

        if cmd.action == "nudge_duration_ms":
            scene = _validate_scene_index(visuals, self._selected_scene_index)
            next_dur = scene.duration_ms + cmd.delta_ms
            op = SetSceneDurationOp(
                scene_index=self._selected_scene_index,
                duration_ms=next_dur,
            )
            next_tl = apply_timeline_ops(self._timeline, [op])
            self._push_undo()
            self._timeline = next_tl
            self._ops.append(op)
            self._playhead_ms = min(self._playhead_ms, next_tl.duration_ms)
            self._announcement = (
                f"Resized scene {self._selected_scene_index + 1} to {next_dur} ms; "
                f"total duration {next_tl.duration_ms} ms."
            )
            return self.snapshot()

        if cmd.action == "undo":
            if not self._undo_stack:
                raise TimelineEditorError("nothing to undo")
            self._redo_stack.append(
                _HistoryEntry(
                    timeline=self._timeline.model_copy(deep=True),
                    ops=tuple(self._ops),
                    playhead_ms=self._playhead_ms,
                    selected_scene_index=self._selected_scene_index,
                )
            )
            prev = self._undo_stack.pop()
            self._timeline = prev.timeline
            self._ops = list(prev.ops)
            self._playhead_ms = prev.playhead_ms
            self._selected_scene_index = prev.selected_scene_index
            self._announcement = (
                f"Undid edit; {len(self._timeline.visuals())} scenes, duration {self._timeline.duration_ms} ms."
            )
            return self.snapshot()

        if cmd.action == "redo":
            if not self._redo_stack:
                raise TimelineEditorError("nothing to redo")
            self._undo_stack.append(
                _HistoryEntry(
                    timeline=self._timeline.model_copy(deep=True),
                    ops=tuple(self._ops),
                    playhead_ms=self._playhead_ms,
                    selected_scene_index=self._selected_scene_index,
                )
            )
            nxt = self._redo_stack.pop()
            self._timeline = nxt.timeline
            self._ops = list(nxt.ops)
            self._playhead_ms = nxt.playhead_ms
            self._selected_scene_index = nxt.selected_scene_index
            self._announcement = (
                f"Redid edit; {len(self._timeline.visuals())} scenes, duration {self._timeline.duration_ms} ms."
            )
            return self.snapshot()

        raise TimelineEditorError(f"unsupported command action {cmd.action!r}")


@dataclass(frozen=True, slots=True)
class TimelineJobRecord:
    """Stored parent or child timeline job record with lineage and verification summary."""

    job_id: str
    tenant_id: str
    parent_job_id: str | None
    ops_applied: tuple[TimelineOp, ...]
    timeline: Timeline
    timeline_sha256: str
    asset_root: str
    output_mp4_path: str | None
    hardlinked_asset_count: int
    sliced_asset_count: int
    verify_summary: dict[str, object] | None
    created_at: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not _TENANT_ID_RE.fullmatch(tenant_id):
        raise TimelineEditorError("invalid tenant_id")
    return tenant_id


def _validate_job_id(job_id: str, *, field_name: str = "job_id") -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise TimelineEditorError(f"invalid {field_name}")
    return job_id


def _validate_safe_dir(path: Path, *, allowed_root: Path | None, label: str) -> Path:
    if ".." in path.parts:
        raise TimelineEditorError(f"path traversal ('..') forbidden in {label}")
    if path.exists() and path.is_symlink():
        raise TimelineEditorError(f"symlink path forbidden in {label}")
    resolved = path.resolve()
    if allowed_root is not None:
        root_resolved = allowed_root.resolve()
        if not resolved.is_relative_to(root_resolved):
            raise TimelineEditorError(f"{label} escapes allowed_storage_root")
        rel = resolved.relative_to(root_resolved)
        cur = root_resolved
        for part in rel.parts:
            cur = cur / part
            if cur.exists() and cur.is_symlink():
                raise TimelineEditorError(f"symlink component inside {label} is forbidden")
    return resolved


class TimelineChildJobStore:
    """SQLite WAL store managing parent timelines and rendered child edit jobs."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        allowed_storage_root: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.allowed_storage_root = Path(allowed_storage_root).resolve() if allowed_storage_root is not None else None
        if self.allowed_storage_root is not None:
            self.allowed_storage_root.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS timeline_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    parent_job_id TEXT REFERENCES timeline_jobs(job_id) ON DELETE CASCADE,
                    ops_json TEXT NOT NULL,
                    timeline_json TEXT NOT NULL,
                    timeline_sha256 TEXT NOT NULL,
                    asset_root TEXT NOT NULL,
                    output_mp4_path TEXT,
                    hardlinked_asset_count INTEGER NOT NULL DEFAULT 0,
                    sliced_asset_count INTEGER NOT NULL DEFAULT 0,
                    verify_json TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_timeline_jobs_tenant_parent
                    ON timeline_jobs(tenant_id, parent_job_id);
                """
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> TimelineJobRecord:
        raw_ops = json.loads(str(row["ops_json"]))
        ops = tuple(_TIMELINE_OP_ADAPTER.validate_python(entry) for entry in raw_ops)
        tl = Timeline.model_validate_json(str(row["timeline_json"]))
        verify_data = json.loads(str(row["verify_json"])) if row["verify_json"] is not None else None
        return TimelineJobRecord(
            job_id=str(row["job_id"]),
            tenant_id=str(row["tenant_id"]),
            parent_job_id=str(row["parent_job_id"]) if row["parent_job_id"] else None,
            ops_applied=ops,
            timeline=tl,
            timeline_sha256=str(row["timeline_sha256"]),
            asset_root=str(row["asset_root"]),
            output_mp4_path=str(row["output_mp4_path"]) if row["output_mp4_path"] else None,
            hardlinked_asset_count=int(row["hardlinked_asset_count"]),
            sliced_asset_count=int(row["sliced_asset_count"]),
            verify_summary=verify_data,
            created_at=str(row["created_at"]),
        )

    def register_parent_job(
        self,
        *,
        tenant_id: str,
        job_id: str,
        timeline: Timeline,
        asset_root: Path,
        output_mp4_path: Path | None = None,
    ) -> TimelineJobRecord:
        """Register a completed parent timeline job for subsequent child edits."""
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_job_id = _validate_job_id(job_id)
        safe_assets = _validate_safe_dir(
            asset_root,
            allowed_root=self.allowed_storage_root,
            label="asset_root",
        )
        if not safe_assets.is_dir():
            raise TimelineEditorError("parent asset_root directory does not exist")

        safe_mp4_str: str | None = None
        if output_mp4_path is not None:
            if ".." in output_mp4_path.parts or output_mp4_path.is_symlink():
                raise TimelineEditorError("invalid output_mp4_path")
            safe_mp4 = output_mp4_path.resolve()
            if self.allowed_storage_root and not safe_mp4.is_relative_to(self.allowed_storage_root):
                raise TimelineEditorError("output_mp4_path escapes allowed_storage_root")
            safe_mp4_str = str(safe_mp4)

        tl_json = timeline.model_dump_json()
        tl_sha = hashlib.sha256(tl_json.encode("utf-8")).hexdigest()
        now = _utc_now_iso()

        with self._connect() as db:
            existing = db.execute(
                "SELECT tenant_id FROM timeline_jobs WHERE job_id = ?",
                (clean_job_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["tenant_id"]) != clean_tenant:
                    raise TimelineJobNotFoundError("timeline job not found")
                raise TimelineEditorError(f"job_id {clean_job_id!r} already exists")

            db.execute(
                """
                INSERT INTO timeline_jobs (
                    job_id, tenant_id, parent_job_id, ops_json, timeline_json,
                    timeline_sha256, asset_root, output_mp4_path,
                    hardlinked_asset_count, sliced_asset_count, verify_json, created_at
                ) VALUES (?, ?, NULL, '[]', ?, ?, ?, ?, 0, 0, NULL, ?)
                """,
                (clean_job_id, clean_tenant, tl_json, tl_sha, str(safe_assets), safe_mp4_str, now),
            )
            row = db.execute(
                "SELECT * FROM timeline_jobs WHERE job_id = ? AND tenant_id = ?",
                (clean_job_id, clean_tenant),
            ).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def get_timeline_job(self, tenant_id: str, job_id: str) -> TimelineJobRecord:
        """Fetch a parent or child timeline job owned by ``tenant_id`` (404 otherwise)."""
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM timeline_jobs WHERE job_id = ? AND tenant_id = ?",
                (job_id, clean_tenant),
            ).fetchone()
            if row is None:
                raise TimelineJobNotFoundError("timeline job not found")
            return self._row_to_record(row)

    def list_child_jobs(self, tenant_id: str, parent_job_id: str) -> list[TimelineJobRecord]:
        """List saved child edit jobs derived from ``parent_job_id`` for ``tenant_id``."""
        parent = self.get_timeline_job(tenant_id, parent_job_id)
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM timeline_jobs
                WHERE tenant_id = ? AND parent_job_id = ?
                ORDER BY created_at ASC, job_id ASC
                """,
                (parent.tenant_id, parent.job_id),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def save_child_timeline_job(
        self,
        *,
        tenant_id: str,
        parent_job_id: str,
        ops: Sequence[TimelineOp],
        out_dir: Path,
        child_job_id: str | None = None,
        render_output: bool = True,
        timeout_s: int = 300,
    ) -> TimelineJobRecord:
        """Apply ``ops`` to ``parent_job_id``, materialize assets, and optionally render MP4."""
        clean_tenant = _validate_tenant_id(tenant_id)
        if not ops:
            raise TimelineEditorError("ops cannot be empty when saving a child timeline job")

        # Validate out_dir containment BEFORE creating any files.
        safe_out_dir = _validate_safe_dir(
            out_dir,
            allowed_root=self.allowed_storage_root,
            label="out_dir",
        )
        parent = self.get_timeline_job(clean_tenant, parent_job_id)
        next_job_id = _validate_job_id(
            child_job_id or f"job_child_{uuid.uuid4().hex[:12]}",
            field_name="child_job_id",
        )

        with self._connect() as db:
            collision = db.execute(
                "SELECT tenant_id FROM timeline_jobs WHERE job_id = ?",
                (next_job_id,),
            ).fetchone()
            if collision is not None:
                if str(collision["tenant_id"]) != clean_tenant:
                    raise TimelineJobNotFoundError("timeline job not found")
                raise TimelineEditorError(f"child_job_id {next_job_id!r} already exists")

        edited_tl, slice_plan = apply_timeline_ops_with_plan(parent.timeline, ops)
        child_assets_dir = safe_out_dir / "assets"
        mat = materialize_edited_assets(
            parent_tl=parent.timeline,
            edited_tl=edited_tl,
            parent_asset_root=Path(parent.asset_root),
            child_asset_root=child_assets_dir,
            slice_plan=slice_plan,
        )

        safe_out_dir.mkdir(parents=True, exist_ok=True)
        tl_json = mat.timeline.model_dump_json(indent=2)
        (safe_out_dir / "timeline.json").write_text(tl_json + "\n", encoding="utf-8")
        tl_sha = hashlib.sha256(mat.timeline.model_dump_json().encode("utf-8")).hexdigest()

        output_mp4_str: str | None = None
        verify_summary: dict[str, object] | None = None
        if render_output:
            work_dir = safe_out_dir / "work"
            mp4_path = safe_out_dir / "output.mp4"
            render.render(
                mat.timeline,
                child_assets_dir,
                work_dir,
                mp4_path,
                timeout_s=timeout_s,
                effects_root=None,
            )
            verify_summary = render.verify_output(mp4_path, mat.timeline, tolerance_ms=150)
            output_mp4_str = str(mp4_path)

        ops_payload = [op.model_dump(mode="json") for op in ops]
        now = _utc_now_iso()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO timeline_jobs (
                    job_id, tenant_id, parent_job_id, ops_json, timeline_json,
                    timeline_sha256, asset_root, output_mp4_path,
                    hardlinked_asset_count, sliced_asset_count, verify_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_job_id,
                    clean_tenant,
                    parent.job_id,
                    json.dumps(ops_payload),
                    mat.timeline.model_dump_json(),
                    tl_sha,
                    str(child_assets_dir),
                    output_mp4_str,
                    mat.hardlinked_count,
                    mat.sliced_count,
                    json.dumps(verify_summary) if verify_summary is not None else None,
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM timeline_jobs WHERE job_id = ? AND tenant_id = ?",
                (next_job_id, clean_tenant),
            ).fetchone()
            assert row is not None
            return self._row_to_record(row)


__all__ = [
    "MIN_CLIP_MS",
    "AssetSliceSpec",
    "EditorStateSnapshot",
    "KeyboardAction",
    "KeyboardCommand",
    "MaterializedAssetsResult",
    "SetSceneDurationOp",
    "SplitClipOp",
    "TimelineChildJobStore",
    "TimelineEditorError",
    "TimelineEditorSession",
    "TimelineJobNotFoundError",
    "TimelineJobRecord",
    "TimelineOp",
    "TrimClipOp",
    "apply_timeline_ops",
    "apply_timeline_ops_with_plan",
    "materialize_edited_assets",
    "snap_to_frame_ms",
]
