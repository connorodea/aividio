"""Scene-level timeline editor: reorder, media replace, prompt regenerate, hardlink reuse, and version lineage."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from video_studio import ingest
from video_studio import render as render_mod
from video_studio.config import Settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus
from video_studio.providers.base import MediaProvider
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionWord,
    Card,
    CutFx,
    Item,
    Motion,
    Provenance,
    Timeline,
    VisualClip,
)

MotionKind = Motion

_SCENE_VERSIONS_FILENAME = "scene_versions.json"
_LINEAGE_FILENAME = "lineage.json"


class SceneEditorError(RuntimeError):
    """Raised when scene editing, asset SHA-256 verification, or rendering fails."""


class SceneEditorValidationError(SceneEditorError, ValueError):
    """Raised with HTTP 422 semantics when scene-edit inputs or replacement media are invalid."""

    status_code: int = 422


class SceneEditorConflictError(SceneEditorError):
    """Raised with HTTP 409 semantics when a referenced job or upload is not in a ready/succeeded state."""

    status_code: int = 409


class SceneVersionTamperError(SceneEditorError):
    """Raised when version lineage hashes or referenced timeline digests fail integrity checks."""

    status_code: int = 409


class SceneEditorNotFoundError(LookupError):
    """Raised with strict HTTP 404 semantics on cross-tenant access, missing resources, or path escapes."""

    status_code: int = 404

    def __init__(self, message: str = "scene editor resource not found") -> None:
        super().__init__(message)
        self.status_code = 404


class ReorderScenesOp(BaseModel):
    """Permute scenes 0..N-1 into a new contiguous order while shifting scene-local items."""

    op: Literal["reorder"] = "reorder"
    order: list[int] = Field(min_length=1, max_length=500)

    @field_validator("order")
    @classmethod
    def _validate_unique_non_negative(cls, value: list[int]) -> list[int]:
        if any(idx < 0 for idx in value):
            raise ValueError("reorder scene indices must be >= 0")
        if len(set(value)) != len(value):
            raise ValueError("reorder scene indices must not contain duplicates")
        return value


class ReplaceSceneMediaOp(BaseModel):
    """Swap one scene's visual media with a validated image/video Asset or tenant Upload."""

    op: Literal["replace"] = "replace"
    scene_index: int = Field(ge=0)
    asset: Asset | None = None
    upload_id: str | None = None
    motion: MotionKind | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> ReplaceSceneMediaOp:
        if self.asset is None and (self.upload_id is None or not self.upload_id.strip()):
            raise ValueError("replace op requires either asset or upload_id")
        if self.asset is not None and self.asset.kind not in ("image", "video"):
            raise ValueError(f"replacement scene media must be 'image' or 'video', got {self.asset.kind!r}")
        return self


class RegenerateSceneMediaOp(BaseModel):
    """Regenerate one scene's visual media from a prompt while keeping all other scenes untouched."""

    op: Literal["regenerate"] = "regenerate"
    scene_index: int = Field(ge=0)
    prompt: str = Field(min_length=1, max_length=1000)
    motion: MotionKind | None = None

    @field_validator("prompt")
    @classmethod
    def _collapse_prompt(cls, value: str) -> str:
        collapsed = " ".join(value.split())
        if not collapsed:
            raise ValueError("prompt must not be empty")
        return collapsed


SceneEditOp = Annotated[
    ReorderScenesOp | ReplaceSceneMediaOp | RegenerateSceneMediaOp,
    Field(discriminator="op"),
]


class SceneEditRequest(BaseModel):
    """Atomic sequence of scene-level operations applied in order (`ops[0]`, `ops[1]`, ...)."""

    ops: list[SceneEditOp] = Field(min_length=1, max_length=100)


@runtime_checkable
class SceneMediaGenerator(Protocol):
    """Pluggable visual generator for `RegenerateSceneMediaOp`."""

    def generate_scene_visual(
        self,
        prompt: str,
        *,
        scene_index: int,
        width: int,
        height: int,
        duration_ms: int,
        out_dir: Path,
    ) -> Asset: ...


class SceneVersionEntry(BaseModel):
    """One immutable entry in a root job's tamper-evident `scene_versions.json` hash chain."""

    version_number: int = Field(ge=1)
    job_id: str
    parent_job_id: str | None = None
    root_job_id: str
    job_dir_rel: str
    timeline_sha256: str
    edit_summary: list[str]
    reused_asset_ids: list[str]
    created_asset_ids: list[str]
    created_at: str
    prev_entry_hash: str
    entry_hash: str


@dataclass(frozen=True)
class ChildSceneEditResult:
    """Materialized child scene-edit job result."""

    child_job_id: str
    parent_job_id: str
    root_job_id: str
    child_job_dir: Path
    timeline: Timeline
    reused_asset_ids: tuple[str, ...]
    created_asset_ids: tuple[str, ...]
    version_entry: SceneVersionEntry
    output_mp4: Path | None = None
    verify_summary: dict[str, Any] | None = None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _atomic_write_json(dst_path: Path, payload: Any) -> None:
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    with _atomic_sibling_path(dst_path) as tmp:
        tmp.write_text(serialized, encoding="utf-8")


def _hardlink_or_exdev_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copy2(src, dst)


class ProceduralSceneMediaGenerator:
    """Deterministic offline PIL scene image generator requiring zero external API keys."""

    def generate_scene_visual(
        self,
        prompt: str,
        *,
        scene_index: int,
        width: int,
        height: int,
        duration_ms: int,
        out_dir: Path,
    ) -> Asset:
        del duration_ms
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        seed_bytes = hashlib.sha256(f"{prompt.strip()}|{width}x{height}".encode()).digest()
        c_top = (25 + seed_bytes[0] % 160, 35 + seed_bytes[1] % 160, 55 + seed_bytes[2] % 160)
        c_bot = (20 + seed_bytes[3] % 140, 25 + seed_bytes[4] % 140, 45 + seed_bytes[5] % 140)
        accent = (90 + seed_bytes[6] % 155, 90 + seed_bytes[7] % 155, 90 + seed_bytes[8] % 155)

        img = Image.new("RGB", (width, height), c_top)
        draw = ImageDraw.Draw(img)
        band_h = max(1, height // 48)
        for y in range(0, height, band_h):
            t = y / max(1, height - 1)
            rgb = (
                int(round(c_top[0] * (1.0 - t) + c_bot[0] * t)),
                int(round(c_top[1] * (1.0 - t) + c_bot[1] * t)),
                int(round(c_top[2] * (1.0 - t) + c_bot[2] * t)),
            )
            draw.rectangle([0, y, width, min(height, y + band_h)], fill=rgb)

        margin_x = max(24, width // 10)
        card_top = max(40, height // 3)
        card_bot = min(height - 40, (2 * height) // 3)
        draw.rounded_rectangle(
            [margin_x, card_top, width - margin_x, card_bot],
            radius=32,
            fill=(15, 23, 42),
            outline=accent,
            width=6,
        )
        cx, cy = width // 2, (card_top + card_bot) // 2
        r_ring = min(width, height) // 9
        draw.ellipse([cx - r_ring, cy - r_ring - 40, cx + r_ring, cy + r_ring - 40], outline=accent, width=8)

        try:
            font = ImageFont.truetype(str(render_mod.FONT_PATH), max(22, width // 28))
        except OSError:
            font = ImageFont.load_default()
        short_label = prompt.strip()[:42]
        draw.text(
            (margin_x + 36, card_bot - 90), f"Scene {scene_index + 1}: {short_label}", fill=(248, 250, 252), font=font
        )

        asset_tag = seed_bytes[:6].hex()
        fname = f"regen_s{scene_index}_{asset_tag}.png"
        dst_file = out_dir / fname
        with _atomic_sibling_path(dst_file) as tmp_png:
            img.save(tmp_png, format="PNG")
        digest = _sha256_file(dst_file)
        rel_path = f"{out_dir.name}/{fname}" if out_dir.name == "assets" else fname
        return Asset(
            id=f"regen_s{scene_index}_{asset_tag}",
            kind="image",
            path=rel_path,
            sha256=digest,
            provenance=Provenance(
                source="procedural-regen",
                license="generated-internal",
                author="ProceduralSceneMediaGenerator",
            ),
        )


class MediaProviderSceneGenerator:
    """Adapter bridging any configured `MediaProvider` into `SceneMediaGenerator`."""

    def __init__(self, provider: MediaProvider) -> None:
        self._provider = provider

    def generate_scene_visual(
        self,
        prompt: str,
        *,
        scene_index: int,
        width: int,
        height: int,
        duration_ms: int,
        out_dir: Path,
    ) -> Asset:
        del duration_ms
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        result = self._provider.fetch(prompt, scene_index, out_dir, width, height)
        fetched = Path(result.path)
        digest = _sha256_file(fetched)
        tag = digest[:12]
        rel_path = f"{out_dir.name}/{fetched.name}" if out_dir.name == "assets" else fetched.name
        return Asset(
            id=f"regen_s{scene_index}_{tag}",
            kind=result.kind,
            path=rel_path,
            sha256=digest,
            provenance=result.provenance,
        )


def _check_visual_coverage_pure(tl: Timeline) -> list[VisualClip]:
    visuals = tl.visuals()
    if not visuals:
        raise ValueError("timeline has no visual scenes")
    cursor = 0
    for idx, v in enumerate(visuals):
        if v.start_ms != cursor:
            raise ValueError(f"scene {idx}: visual track has gap or overlap at {cursor} ms")
        cursor = v.start_ms + v.duration_ms
    if cursor != tl.duration_ms:
        raise ValueError("visual track does not cover timeline duration_ms")
    return visuals


def _find_containing_scene(
    start_ms: int,
    duration_ms: int,
    scene_windows: list[tuple[int, int]],
    *,
    total_duration_ms: int,
    allow_midpoint_fallback: bool,
) -> int | None:
    n_scenes = len(scene_windows)
    end_ms = start_ms + duration_ms
    if n_scenes > 1 and start_ms == 0 and end_ms == total_duration_ms:
        return None
    for s_idx, (w_start, w_end) in enumerate(scene_windows):
        if start_ms >= w_start and end_ms <= w_end:
            return s_idx
    if allow_midpoint_fallback:
        mid = start_ms + duration_ms / 2.0
        for s_idx, (w_start, w_end) in enumerate(scene_windows):
            if w_start <= mid < w_end or (s_idx == n_scenes - 1 and mid <= w_end):
                return s_idx
    return None


def summarize_scenes(tl: Timeline) -> list[dict[str, Any]]:
    """Build an ordered per-scene inventory from `tl` (visual clip, asset metadata, and scene-local captions)."""
    visuals = _check_visual_coverage_pure(tl)
    windows = [(v.start_ms, v.start_ms + v.duration_ms) for v in visuals]
    caps_by_scene: dict[int, list[str]] = {i: [] for i in range(len(visuals))}
    for cap in tl.captions():
        s_idx = _find_containing_scene(
            cap.start_ms,
            cap.duration_ms,
            windows,
            total_duration_ms=tl.duration_ms,
            allow_midpoint_fallback=True,
        )
        if s_idx is not None:
            caps_by_scene[s_idx].append(cap.text)

    assets_by_id = {a.id: a for a in tl.assets}
    scenes: list[dict[str, Any]] = []
    for idx, clip in enumerate(visuals):
        asset = assets_by_id[clip.asset_id]
        scenes.append(
            {
                "index": idx,
                "asset_id": clip.asset_id,
                "kind": asset.kind,
                "path": asset.path,
                "sha256": asset.sha256,
                "start_ms": clip.start_ms,
                "duration_ms": clip.duration_ms,
                "motion": clip.motion,
                "provenance": asset.provenance.model_dump(exclude_none=True),
                "captions": caps_by_scene[idx],
            }
        )
    return scenes


def _apply_reorder(tl: Timeline, op: ReorderScenesOp) -> Timeline:
    visuals = _check_visual_coverage_pure(tl)
    n_scenes = len(visuals)
    if len(op.order) != n_scenes or set(op.order) != set(range(n_scenes)):
        raise ValueError(f"reorder order {op.order} must be a permutation of 0..{n_scenes - 1}")

    old_windows = [(v.start_ms, v.start_ms + v.duration_ms) for v in visuals]
    new_starts_by_old_scene: dict[int, int] = {}
    cursor = 0
    for old_s in op.order:
        new_starts_by_old_scene[old_s] = cursor
        cursor += visuals[old_s].duration_ms

    # Map original item index of each VisualClip to its scene index
    visual_positions = sorted(
        (pos for pos, item in enumerate(tl.items) if item.type == "visual"),
        key=lambda pos: tl.items[pos].start_ms,
    )
    pos_to_old_scene = {pos: s_idx for s_idx, pos in enumerate(visual_positions)}

    rebuilt_visual_by_old_scene: dict[int, VisualClip] = {}
    for old_s, clip in enumerate(visuals):
        rebuilt_visual_by_old_scene[old_s] = VisualClip(
            asset_id=clip.asset_id,
            start_ms=new_starts_by_old_scene[old_s],
            duration_ms=clip.duration_ms,
            motion=clip.motion,
        )

    new_items: list[Item] = []
    # Keep visual items ordered in the new scene sequence first, followed by updated audio/captions/cards
    for old_s in op.order:
        new_items.append(rebuilt_visual_by_old_scene[old_s])

    for pos, item in enumerate(tl.items):
        if pos in pos_to_old_scene:
            continue
        if item.type == "audio":
            s_idx = _find_containing_scene(
                item.start_ms,
                item.duration_ms,
                old_windows,
                total_duration_ms=tl.duration_ms,
                allow_midpoint_fallback=False,
            )
            if s_idx is None:
                new_items.append(item.model_copy(deep=True))
            else:
                delta = new_starts_by_old_scene[s_idx] - old_windows[s_idx][0]
                new_items.append(
                    AudioClip(
                        asset_id=item.asset_id,
                        start_ms=item.start_ms + delta,
                        duration_ms=item.duration_ms,
                        gain_db=item.gain_db,
                    )
                )
        elif item.type == "caption":
            s_idx = _find_containing_scene(
                item.start_ms,
                item.duration_ms,
                old_windows,
                total_duration_ms=tl.duration_ms,
                allow_midpoint_fallback=True,
            )
            if s_idx is None:
                new_items.append(item.model_copy(deep=True))
            else:
                old_s_start, old_s_end = old_windows[s_idx]
                s_dur = old_s_end - old_s_start
                new_s_start = new_starts_by_old_scene[s_idx]
                new_s_end = new_s_start + s_dur
                delta = new_s_start - old_s_start

                c_start = max(new_s_start, min(new_s_end - 1, item.start_ms + delta))
                c_end = max(c_start + 1, min(new_s_end, item.start_ms + item.duration_ms + delta))
                shifted_words: list[CaptionWord] | None = None
                if item.words is not None:
                    shifted_words = []
                    for w in item.words:
                        ws = max(c_start, min(c_end - 1, w.start_ms + delta))
                        we = max(ws + 1, min(c_end, w.end_ms + delta))
                        shifted_words.append(CaptionWord(text=w.text, start_ms=ws, end_ms=we))
                new_items.append(
                    Caption(
                        text=item.text,
                        start_ms=c_start,
                        duration_ms=c_end - c_start,
                        words=shifted_words,
                    )
                )
        elif item.type == "card":
            s_idx = _find_containing_scene(
                item.start_ms,
                item.duration_ms,
                old_windows,
                total_duration_ms=tl.duration_ms,
                allow_midpoint_fallback=False,
            )
            if s_idx is None:
                new_items.append(item.model_copy(deep=True))
            else:
                delta = new_starts_by_old_scene[s_idx] - old_windows[s_idx][0]
                new_items.append(
                    Card(
                        role=item.role,
                        heading=item.heading,
                        lines=list(item.lines),
                        footer=item.footer,
                        start_ms=item.start_ms + delta,
                        duration_ms=item.duration_ms,
                    )
                )

    # Verify non-overlapping captions in final start_ms order
    sorted_caps = sorted((i for i in new_items if i.type == "caption"), key=lambda c: c.start_ms)
    for prev_c, cur_c in zip(sorted_caps, sorted_caps[1:], strict=False):
        if cur_c.start_ms < prev_c.start_ms + prev_c.duration_ms:
            raise ValueError("reordered captions overlap")

    # Remap internal CutFx boundaries cleanly onto new internal scene boundaries
    old_internal_bounds = [visuals[k].start_ms for k in range(1, n_scenes)]
    reordered_visuals = [rebuilt_visual_by_old_scene[old_s] for old_s in op.order]
    new_internal_bounds = [reordered_visuals[k].start_ms for k in range(1, n_scenes)]
    bound_map = dict(zip(old_internal_bounds, new_internal_bounds, strict=True))

    remapped_cuts_by_at: dict[int, CutFx] = {}
    for cut in tl.cuts:
        if cut.at_ms in bound_map:
            new_at = bound_map[cut.at_ms]
            if 0 < new_at < tl.duration_ms:
                remapped_cuts_by_at[new_at] = CutFx(at_ms=new_at, name=cut.name, duration_ms=cut.duration_ms)
        else:
            for s_idx, (w_start, w_end) in enumerate(old_windows):
                if w_start < cut.at_ms < w_end:
                    new_at = cut.at_ms + (new_starts_by_old_scene[s_idx] - w_start)
                    if 0 < new_at < tl.duration_ms:
                        remapped_cuts_by_at[new_at] = CutFx(at_ms=new_at, name=cut.name, duration_ms=cut.duration_ms)
                    break

    return Timeline(
        version=tl.version,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        duration_ms=tl.duration_ms,
        assets=[a.model_copy(deep=True) for a in tl.assets],
        items=new_items,
        caption_style=tl.caption_style.model_copy(deep=True),
        effects=tl.effects.model_copy(deep=True) if tl.effects is not None else None,
        cuts=[remapped_cuts_by_at[k] for k in sorted(remapped_cuts_by_at)],
        caption_preset=tl.caption_preset.model_copy(deep=True) if tl.caption_preset is not None else None,
        caption_font=tl.caption_font.model_copy(deep=True) if tl.caption_font is not None else None,
    )


def _prune_unused_assets(assets: list[Asset], items: list[Item]) -> list[Asset]:
    referenced = {item.asset_id for item in items if item.type in ("visual", "audio")}
    return [a for a in assets if a.id in referenced]


def _swap_scene_visual(
    tl: Timeline,
    *,
    scene_index: int,
    new_asset: Asset,
    motion_override: MotionKind | None,
) -> Timeline:
    visuals = _check_visual_coverage_pure(tl)
    if not 0 <= scene_index < len(visuals):
        raise ValueError(f"unknown scene_index {scene_index} (timeline has {len(visuals)} scenes)")
    if new_asset.kind not in ("image", "video"):
        raise ValueError(f"scene visual asset must be 'image' or 'video', got {new_asset.kind!r}")

    visual_positions = sorted(
        (pos for pos, item in enumerate(tl.items) if item.type == "visual"),
        key=lambda pos: tl.items[pos].start_ms,
    )
    target_pos = visual_positions[scene_index]
    target_clip = visuals[scene_index]
    resolved_motion: MotionKind = (
        motion_override
        if motion_override is not None
        else ("none" if new_asset.kind == "video" else target_clip.motion)
    )
    updated_clip = VisualClip(
        asset_id=new_asset.id,
        start_ms=target_clip.start_ms,
        duration_ms=target_clip.duration_ms,
        motion=resolved_motion,
    )

    new_items: list[Item] = [
        updated_clip if pos == target_pos else item.model_copy(deep=True) for pos, item in enumerate(tl.items)
    ]

    asset_map = {a.id: a.model_copy(deep=True) for a in tl.assets}
    asset_map[new_asset.id] = new_asset.model_copy(deep=True)
    ordered_assets = [asset_map[a.id] for a in tl.assets if a.id in asset_map]
    if all(a.id != new_asset.id for a in ordered_assets):
        ordered_assets.append(new_asset.model_copy(deep=True))
    pruned_assets = _prune_unused_assets(ordered_assets, new_items)

    return Timeline(
        version=tl.version,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        duration_ms=tl.duration_ms,
        assets=pruned_assets,
        items=new_items,
        caption_style=tl.caption_style.model_copy(deep=True),
        effects=tl.effects.model_copy(deep=True) if tl.effects is not None else None,
        cuts=[c.model_copy(deep=True) for c in tl.cuts],
        caption_preset=tl.caption_preset.model_copy(deep=True) if tl.caption_preset is not None else None,
        caption_font=tl.caption_font.model_copy(deep=True) if tl.caption_font is not None else None,
    )


def apply_scene_edits(
    tl: Timeline,
    req: SceneEditRequest,
    *,
    generator: SceneMediaGenerator | None = None,
    generated_assets_dir: Path | None = None,
) -> Timeline:
    """Purely apply `req.ops` in sequence to `tl` without mutating `tl`, returning a validated `Timeline`."""
    current = Timeline.model_validate(tl.model_dump())
    _check_visual_coverage_pure(current)

    for op in req.ops:
        if isinstance(op, ReorderScenesOp):
            current = _apply_reorder(current, op)
        elif isinstance(op, ReplaceSceneMediaOp):
            if op.asset is None:
                raise ValueError("ReplaceSceneMediaOp.asset must be resolved before calling apply_scene_edits")
            current = _swap_scene_visual(
                current,
                scene_index=op.scene_index,
                new_asset=op.asset,
                motion_override=op.motion,
            )
        elif isinstance(op, RegenerateSceneMediaOp):
            visuals = _check_visual_coverage_pure(current)
            if not 0 <= op.scene_index < len(visuals):
                raise ValueError(f"unknown scene_index {op.scene_index} (timeline has {len(visuals)} scenes)")
            active_gen = generator if generator is not None else ProceduralSceneMediaGenerator()
            if generated_assets_dir is None:
                raise ValueError("generated_assets_dir is required when applying RegenerateSceneMediaOp")
            clip = visuals[op.scene_index]
            gen_asset = active_gen.generate_scene_visual(
                op.prompt,
                scene_index=op.scene_index,
                width=current.width,
                height=current.height,
                duration_ms=clip.duration_ms,
                out_dir=generated_assets_dir,
            )
            current = _swap_scene_visual(
                current,
                scene_index=op.scene_index,
                new_asset=gen_asset,
                motion_override=op.motion,
            )

    _check_visual_coverage_pure(current)
    return current


def _parse_safe_uuid(raw_id: uuid.UUID | str) -> uuid.UUID:
    if isinstance(raw_id, uuid.UUID):
        return raw_id
    if (
        not isinstance(raw_id, str)
        or not raw_id
        or "\x00" in raw_id
        or "/" in raw_id
        or "\\" in raw_id
        or ".." in raw_id
    ):
        raise SceneEditorNotFoundError("resource not found")
    try:
        return uuid.UUID(raw_id)
    except ValueError as exc:
        raise SceneEditorNotFoundError("resource not found") from exc


def _validate_safe_id_str(raw_id: uuid.UUID | str) -> str:
    text = str(raw_id)
    if not text or "\x00" in text or "/" in text or "\\" in text or ".." in text:
        raise SceneEditorNotFoundError("resource not found")
    return text


def _ensure_no_symlink_inside_root(target: Path, *, resolved_root: Path, raw_root: Path | None = None) -> Path:
    raw = Path(target)
    if raw.is_symlink():
        raise SceneEditorNotFoundError("resource not found")
    rel: Path | None = None
    if not raw.is_absolute():
        rel = raw
    elif raw_root is not None and raw.is_relative_to(raw_root):
        rel = raw.relative_to(raw_root)
    elif raw.is_relative_to(resolved_root):
        rel = raw.relative_to(resolved_root)

    if rel is not None:
        probe = resolved_root
        for part in rel.parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise SceneEditorNotFoundError("resource not found")
            probe = probe / part
            if probe.is_symlink():
                raise SceneEditorNotFoundError("resource not found")
        resolved = probe.resolve(strict=False)
    else:
        resolved = raw.resolve(strict=False)
        if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
            raise SceneEditorNotFoundError("resource not found")
        rel = resolved.relative_to(resolved_root)
        probe = resolved_root
        for part in rel.parts:
            probe = probe / part
            if probe.is_symlink():
                raise SceneEditorNotFoundError("resource not found")

    if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
        raise SceneEditorNotFoundError("resource not found")
    return resolved


def _confined_rel_file(base_dir: Path, rel_path: str, *, resolved_root: Path) -> Path:
    if not rel_path or "\x00" in rel_path or "\\" in rel_path:
        raise SceneEditorNotFoundError("resource not found")
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise SceneEditorNotFoundError("resource not found")
    resolved_base = _ensure_no_symlink_inside_root(base_dir, resolved_root=resolved_root)
    candidate = resolved_base / rel
    resolved = _ensure_no_symlink_inside_root(candidate, resolved_root=resolved_root)
    if not resolved.is_relative_to(resolved_base):
        raise SceneEditorNotFoundError("resource not found")
    return resolved


def resolve_tenant_scene_job(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID | str,
    storage_root: Path,
) -> tuple[Job, Path]:
    """Resolve `job_id` strictly owned by `tenant_id` with 404 semantics and symlink-free confinement."""
    if Path(storage_root).is_symlink():
        raise SceneEditorNotFoundError("resource not found")
    resolved_root = Path(storage_root).resolve(strict=False)
    uid = _parse_safe_uuid(job_id)

    job = db.get(Job, uid)
    if job is None or job.tenant_id != tenant_id:
        raise SceneEditorNotFoundError("resource not found")

    candidates = [
        Path(storage_root) / "tenants" / str(tenant_id) / "jobs" / str(uid),
        Path(storage_root) / "jobs" / str(uid),
    ]
    for cand in candidates:
        checked = _ensure_no_symlink_inside_root(cand, resolved_root=resolved_root, raw_root=Path(storage_root))
        if checked.exists():
            return job, checked
    return job, _ensure_no_symlink_inside_root(candidates[0], resolved_root=resolved_root, raw_root=Path(storage_root))


def _resolve_and_stage_upload_asset(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    upload_id: str,
    storage_root: Path,
    child_job_dir: Path,
    resolved_root: Path,
    settings: Settings | None = None,
    strict_ready_conflict: bool = False,
) -> Asset:
    uid = _parse_safe_uuid(upload_id)
    upload = db.get(Upload, uid)
    if upload is None or upload.tenant_id != tenant_id or upload.deleted_at is not None:
        raise SceneEditorNotFoundError("upload not found")
    if upload.status == UploadStatus.DELETED:
        raise SceneEditorNotFoundError("upload not found")
    if upload.status != UploadStatus.READY:
        if strict_ready_conflict:
            raise SceneEditorConflictError(f"upload {uid} is not ready (status: {upload.status.value})")
        raise SceneEditorNotFoundError("upload not found")

    raw_src = ingest.source_path(Path(storage_root), tenant_id, uid)
    src_path = _ensure_no_symlink_inside_root(raw_src, resolved_root=resolved_root, raw_root=Path(storage_root))
    if not src_path.is_file() and settings is not None and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        from_settings(settings).get_file(upload_key(tenant_id, uid), src_path)
    if not src_path.is_file():
        raise SceneEditorNotFoundError("upload file not found")

    actual_sha = _sha256_file(src_path)
    if upload.sha256 and upload.sha256.lower() != actual_sha.lower():
        raise SceneEditorError(f"upload {uid} SHA-256 mismatch on disk")

    media_kind: Literal["image", "video"]
    ext: str
    try:
        img_family = ingest.sniff_image(src_path)
        media_kind = "image"
        ext = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}[img_family]
    except ingest.UploadRejected:
        try:
            vid_family = ingest.sniff(src_path)
            media_kind = "video"
            ext = ".mp4" if vid_family == "isobmff" else ".mkv"
        except ingest.UploadRejected as exc:
            raise SceneEditorValidationError(f"upload {uid} is neither a supported image nor video") from exc

    rel_path = f"assets/upload_{uid.hex[:12]}{ext}"
    dst_path = _confined_rel_file(child_job_dir, rel_path, resolved_root=resolved_root)
    _hardlink_or_exdev_copy(src_path, dst_path)
    return Asset(
        id=f"upload_{uid.hex[:12]}",
        kind=media_kind,
        path=rel_path,
        sha256=actual_sha,
        provenance=Provenance(
            source="upload",
            license="tenant-upload",
            upload_id=str(uid),
        ),
    )


def _compute_entry_hash(payload_without_hash: dict[str, Any]) -> str:
    canonical = json.dumps(payload_without_hash, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(canonical)


def _build_version_entry(
    *,
    version_number: int,
    job_id: str,
    parent_job_id: str | None,
    root_job_id: str,
    job_dir_rel: str,
    timeline_sha256: str,
    edit_summary: list[str],
    reused_asset_ids: list[str],
    created_asset_ids: list[str],
    created_at: str,
    prev_entry_hash: str,
) -> SceneVersionEntry:
    core = {
        "version_number": version_number,
        "job_id": job_id,
        "parent_job_id": parent_job_id,
        "root_job_id": root_job_id,
        "job_dir_rel": job_dir_rel,
        "timeline_sha256": timeline_sha256,
        "edit_summary": edit_summary,
        "reused_asset_ids": reused_asset_ids,
        "created_asset_ids": created_asset_ids,
        "created_at": created_at,
        "prev_entry_hash": prev_entry_hash,
    }
    entry_hash = _compute_entry_hash(core)
    return SceneVersionEntry(**core, entry_hash=entry_hash)


def _verify_version_entries(entries: list[SceneVersionEntry], *, resolved_root: Path) -> None:
    if not entries:
        raise SceneVersionTamperError("scene_versions.json contains no version entries")
    expected_prev = "GENESIS"
    for idx, entry in enumerate(entries, start=1):
        if entry.version_number != idx:
            raise SceneVersionTamperError(f"version_number mismatch at position {idx}")
        if entry.prev_entry_hash != expected_prev:
            raise SceneVersionTamperError(f"hash chain broken at version {entry.version_number}")
        core = entry.model_dump()
        recorded_hash = core.pop("entry_hash")
        if _compute_entry_hash(core) != recorded_hash:
            raise SceneVersionTamperError(f"entry_hash mismatch at version {entry.version_number}")

        v_dir = _ensure_no_symlink_inside_root(resolved_root / entry.job_dir_rel, resolved_root=resolved_root)
        tl_file = v_dir / "timeline.json"
        if not tl_file.is_file():
            raise SceneVersionTamperError(f"missing timeline.json for version {entry.version_number}")
        if _sha256_file(tl_file) != entry.timeline_sha256:
            raise SceneVersionTamperError(f"timeline.json tampered at version {entry.version_number}")
        expected_prev = recorded_hash


def _summarize_ops(req: SceneEditRequest) -> list[str]:
    summary: list[str] = []
    for op in req.ops:
        if isinstance(op, ReorderScenesOp):
            summary.append(f"reorder:{','.join(str(i) for i in op.order)}")
        elif isinstance(op, ReplaceSceneMediaOp):
            src = op.upload_id if op.upload_id else (op.asset.id if op.asset else "asset")
            summary.append(f"replace:s{op.scene_index}<-{src}")
        elif isinstance(op, RegenerateSceneMediaOp):
            summary.append(f"regenerate:s{op.scene_index}:{op.prompt[:48]}")
    return summary


def list_scene_edit_versions(job_dir: Path, *, storage_root: Path) -> list[SceneVersionEntry]:
    """Return and cryptographically verify the ordered `v1..vK` version chain for `job_dir`."""
    if Path(storage_root).is_symlink():
        raise SceneEditorNotFoundError("resource not found")
    resolved_root = Path(storage_root).resolve(strict=False)
    checked_job_dir = _ensure_no_symlink_inside_root(job_dir, resolved_root=resolved_root, raw_root=Path(storage_root))

    lineage_file = checked_job_dir / _LINEAGE_FILENAME
    if lineage_file.is_file():
        try:
            lineage_data = json.loads(lineage_file.read_text(encoding="utf-8"))
            root_rel = str(lineage_data["root_job_dir_rel"])
        except (KeyError, ValueError, TypeError) as exc:
            raise SceneVersionTamperError("corrupt lineage.json") from exc
        root_dir = _ensure_no_symlink_inside_root(resolved_root / root_rel, resolved_root=resolved_root)
    else:
        root_dir = checked_job_dir

    manifest_path = root_dir / _SCENE_VERSIONS_FILENAME
    if not manifest_path.is_file():
        tl_path = root_dir / "timeline.json"
        if not tl_path.is_file():
            raise SceneEditorNotFoundError("resource not found")
        tl_obj = Timeline.model_validate_json(tl_path.read_text(encoding="utf-8"))
        v1 = _build_version_entry(
            version_number=1,
            job_id=root_dir.name,
            parent_job_id=None,
            root_job_id=root_dir.name,
            job_dir_rel=str(root_dir.relative_to(resolved_root)),
            timeline_sha256=_sha256_file(tl_path),
            edit_summary=["initial"],
            reused_asset_ids=[],
            created_asset_ids=[a.id for a in tl_obj.assets],
            created_at=datetime.now(UTC).isoformat(),
            prev_entry_hash="GENESIS",
        )
        return [v1]

    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw_entries = raw_manifest["versions"]
        entries = [SceneVersionEntry.model_validate(item) for item in raw_entries]
    except Exception as exc:
        raise SceneVersionTamperError("invalid scene_versions.json structure") from exc

    _verify_version_entries(entries, resolved_root=resolved_root)
    return entries


def create_child_scene_edit_job(
    *,
    parent_job_dir: Path,
    child_job_dir: Path,
    storage_root: Path,
    request: SceneEditRequest,
    parent_job_id: uuid.UUID | str | None = None,
    child_job_id: uuid.UUID | str | None = None,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    generator: SceneMediaGenerator | None = None,
    render_output: bool = True,
    timeout_s: int = 900,
    settings: Settings | None = None,
    extra_reuse_files: tuple[str, ...] = (),
    strict_ready_conflict: bool = False,
    write_db_job: bool = True,
) -> ChildSceneEditResult:
    """Materialize a child scene-edit job with hardlink asset reuse, version lineage, and optional render."""
    if Path(storage_root).is_symlink():
        raise SceneEditorNotFoundError("resource not found")
    resolved_root = Path(storage_root).resolve(strict=False)
    checked_parent_dir = _ensure_no_symlink_inside_root(
        parent_job_dir, resolved_root=resolved_root, raw_root=Path(storage_root)
    )
    checked_child_dir = _ensure_no_symlink_inside_root(
        child_job_dir, resolved_root=resolved_root, raw_root=Path(storage_root)
    )

    parent_id_str = _validate_safe_id_str(parent_job_id if parent_job_id is not None else checked_parent_dir.name)
    child_id_str = _validate_safe_id_str(child_job_id if child_job_id is not None else checked_child_dir.name)

    parent_db_job: Job | None = None
    if db is not None and tenant_id is not None and parent_job_id is not None:
        parent_db_job, _ = resolve_tenant_scene_job(
            db,
            tenant_id=tenant_id,
            job_id=parent_job_id,
            storage_root=storage_root,
        )

    parent_tl_path = checked_parent_dir / "timeline.json"
    if not parent_tl_path.is_file():
        raise SceneEditorNotFoundError("parent timeline.json not found")
    parent_tl = Timeline.model_validate_json(parent_tl_path.read_text(encoding="utf-8"))

    checked_child_dir.mkdir(parents=True, exist_ok=True)
    child_assets_dir = checked_child_dir / "assets"
    child_assets_dir.mkdir(parents=True, exist_ok=True)

    # Resolve any tenant upload_id replacements BEFORE calling apply_scene_edits
    resolved_ops: list[SceneEditOp] = []
    staged_upload_asset_ids: set[str] = set()
    for op in request.ops:
        if isinstance(op, ReplaceSceneMediaOp) and op.asset is None:
            if db is None or tenant_id is None or op.upload_id is None:
                raise SceneEditorNotFoundError("resource not found")
            staged_asset = _resolve_and_stage_upload_asset(
                db,
                tenant_id=tenant_id,
                upload_id=op.upload_id,
                storage_root=storage_root,
                child_job_dir=checked_child_dir,
                resolved_root=resolved_root,
                settings=settings,
                strict_ready_conflict=strict_ready_conflict,
            )
            staged_upload_asset_ids.add(staged_asset.id)
            resolved_ops.append(
                ReplaceSceneMediaOp(
                    scene_index=op.scene_index,
                    asset=staged_asset,
                    upload_id=op.upload_id,
                    motion=op.motion,
                )
            )
        else:
            resolved_ops.append(op)

    child_tl = apply_scene_edits(
        parent_tl,
        SceneEditRequest(ops=resolved_ops),
        generator=generator,
        generated_assets_dir=child_assets_dir,
    )

    parent_assets_by_id = {a.id: a for a in parent_tl.assets}
    reused_asset_ids: list[str] = []
    created_asset_ids: list[str] = []

    for asset in child_tl.assets:
        parent_asset = parent_assets_by_id.get(asset.id)
        if (
            parent_asset is not None
            and asset.id not in staged_upload_asset_ids
            and parent_asset.sha256 == asset.sha256
            and parent_asset.path == asset.path
            and parent_asset.kind == asset.kind
        ):
            src_file = _confined_rel_file(checked_parent_dir, parent_asset.path, resolved_root=resolved_root)
            if not src_file.is_file():
                raise SceneEditorError(f"parent asset file missing on disk: {parent_asset.path}")
            actual_sha = _sha256_file(src_file)
            if actual_sha.lower() != parent_asset.sha256.lower():
                raise SceneEditorError(f"parent asset {asset.id} SHA-256 mismatch on disk")
            dst_file = _confined_rel_file(checked_child_dir, asset.path, resolved_root=resolved_root)
            _hardlink_or_exdev_copy(src_file, dst_file)
            reused_asset_ids.append(asset.id)
        else:
            dst_file = _confined_rel_file(checked_child_dir, asset.path, resolved_root=resolved_root)
            if not dst_file.is_file():
                cand_src = _confined_rel_file(checked_parent_dir, asset.path, resolved_root=resolved_root)
                if not cand_src.is_file():
                    raise SceneEditorError(f"replacement asset file missing: {asset.path}")
                _hardlink_or_exdev_copy(cand_src, dst_file)
            actual_sha = _sha256_file(dst_file)
            if actual_sha.lower() != asset.sha256.lower():
                raise SceneEditorError(f"child asset {asset.id} SHA-256 mismatch on disk")
            created_asset_ids.append(asset.id)

    for rel_name in extra_reuse_files:
        src_extra = _confined_rel_file(checked_parent_dir, rel_name, resolved_root=resolved_root)
        if src_extra.is_file():
            dst_extra = _confined_rel_file(checked_child_dir, rel_name, resolved_root=resolved_root)
            _hardlink_or_exdev_copy(src_extra, dst_extra)

    if child_tl.caption_font is not None:
        font_src = _confined_rel_file(checked_parent_dir, child_tl.caption_font.path, resolved_root=resolved_root)
        if not font_src.is_file() or _sha256_file(font_src).lower() != child_tl.caption_font.sha256.lower():
            raise SceneEditorError("parent caption_font missing or SHA-256 mismatch")
        font_dst = _confined_rel_file(checked_child_dir, child_tl.caption_font.path, resolved_root=resolved_root)
        _hardlink_or_exdev_copy(font_src, font_dst)

    child_tl_path = checked_child_dir / "timeline.json"
    with _atomic_sibling_path(child_tl_path) as tmp_tl:
        tmp_tl.write_text(child_tl.model_dump_json(indent=2) + "\n", encoding="utf-8")
    child_tl_sha = _sha256_file(child_tl_path)

    # Determine root job directory & existing verified version lineage
    parent_lineage_file = checked_parent_dir / _LINEAGE_FILENAME
    if parent_lineage_file.is_file():
        lineage_payload = json.loads(parent_lineage_file.read_text(encoding="utf-8"))
        root_job_id = str(lineage_payload["root_job_id"])
        root_dir = _ensure_no_symlink_inside_root(
            resolved_root / str(lineage_payload["root_job_dir_rel"]),
            resolved_root=resolved_root,
        )
        existing_entries = list_scene_edit_versions(root_dir, storage_root=storage_root)
    else:
        root_job_id = parent_id_str
        root_dir = checked_parent_dir
        manifest_path = root_dir / _SCENE_VERSIONS_FILENAME
        if manifest_path.is_file():
            existing_entries = list_scene_edit_versions(root_dir, storage_root=storage_root)
        else:
            v1_entry = _build_version_entry(
                version_number=1,
                job_id=parent_id_str,
                parent_job_id=None,
                root_job_id=root_job_id,
                job_dir_rel=str(root_dir.relative_to(resolved_root)),
                timeline_sha256=_sha256_file(parent_tl_path),
                edit_summary=["initial"],
                reused_asset_ids=[],
                created_asset_ids=[a.id for a in parent_tl.assets],
                created_at=datetime.now(UTC).isoformat(),
                prev_entry_hash="GENESIS",
            )
            existing_entries = [v1_entry]

    edit_summary = _summarize_ops(request)
    new_entry = _build_version_entry(
        version_number=len(existing_entries) + 1,
        job_id=child_id_str,
        parent_job_id=parent_id_str,
        root_job_id=root_job_id,
        job_dir_rel=str(checked_child_dir.relative_to(resolved_root)),
        timeline_sha256=child_tl_sha,
        edit_summary=edit_summary,
        reused_asset_ids=reused_asset_ids,
        created_asset_ids=created_asset_ids,
        created_at=datetime.now(UTC).isoformat(),
        prev_entry_hash=existing_entries[-1].entry_hash,
    )
    all_entries = [*existing_entries, new_entry]
    _atomic_write_json(
        root_dir / _SCENE_VERSIONS_FILENAME,
        {
            "root_job_id": root_job_id,
            "versions": [e.model_dump() for e in all_entries],
        },
    )

    root_rel_str = str(root_dir.relative_to(resolved_root))
    _atomic_write_json(
        checked_child_dir / _LINEAGE_FILENAME,
        {
            "job_id": child_id_str,
            "parent_job_id": parent_id_str,
            "root_job_id": root_job_id,
            "root_job_dir_rel": root_rel_str,
            "version_number": new_entry.version_number,
            "edit_summary": edit_summary,
            "reused_asset_ids": reused_asset_ids,
            "created_asset_ids": created_asset_ids,
            "timeline_sha256": child_tl_sha,
            "entry_hash": new_entry.entry_hash,
        },
    )

    output_mp4: Path | None = None
    verify_payload: dict[str, Any] = {
        "scene_edit": {
            "job_id": child_id_str,
            "parent_job_id": parent_id_str,
            "root_job_id": root_job_id,
            "version_number": new_entry.version_number,
            "edit_summary": edit_summary,
            "reused_asset_ids": reused_asset_ids,
            "created_asset_ids": created_asset_ids,
            "timeline_sha256": child_tl_sha,
            "entry_hash": new_entry.entry_hash,
        }
    }
    if render_output:
        output_mp4 = checked_child_dir / "output.mp4"
        with tempfile.TemporaryDirectory(prefix=".scene_edit_work_", dir=str(checked_child_dir.parent)) as work_tmp:
            render_mod.render(child_tl, checked_child_dir, Path(work_tmp), output_mp4, timeout_s=timeout_s)
        rendered_summary = render_mod.verify_output(output_mp4, child_tl, tolerance_ms=150)
        verify_payload = {**rendered_summary, **verify_payload}

    _atomic_write_json(checked_child_dir / "verify.json", verify_payload)

    if (
        write_db_job
        and db is not None
        and tenant_id is not None
        and parent_db_job is not None
        and child_job_id is not None
    ):
        child_uuid = _parse_safe_uuid(child_job_id)
        if db.get(Job, child_uuid) is None:
            db.add(
                Job(
                    id=child_uuid,
                    tenant_id=tenant_id,
                    topic=parent_db_job.topic,
                    template=parent_db_job.template,
                    kind=parent_db_job.kind,
                    source_job_id=parent_db_job.id,
                    options={
                        "scene_edit_version": new_entry.version_number,
                        "parent_job_id": parent_id_str,
                        "root_job_id": root_job_id,
                    },
                    status=JobStatus.SUCCEEDED if render_output else JobStatus.QUEUED,
                )
            )
            db.commit()

    return ChildSceneEditResult(
        child_job_id=child_id_str,
        parent_job_id=parent_id_str,
        root_job_id=root_job_id,
        child_job_dir=checked_child_dir,
        timeline=child_tl,
        reused_asset_ids=tuple(reused_asset_ids),
        created_asset_ids=tuple(created_asset_ids),
        version_entry=new_entry,
        output_mp4=output_mp4,
        verify_summary=verify_payload,
    )
