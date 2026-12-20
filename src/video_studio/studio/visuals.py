"""Resolve exact, tenant-owned B-roll clips for a Studio edit."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio import asset_library, broll
from video_studio.config import Settings
from video_studio.render import RenderError
from video_studio.studio.sources import probe


class BrollPlacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_name: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*\.(?:mp4|mov|webm|mkv)$", max_length=85)
    start_ms: int = Field(ge=0, le=10_800_000)
    end_ms: int = Field(gt=0, le=10_800_000)
    layout: broll.Layout = "full"

    @model_validator(mode="after")
    def _window(self):
        if self.end_ms - self.start_ms < broll.MANUAL_MIN_MS:
            raise ValueError("B-roll must last at least 500 milliseconds")
        return self


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _paths(settings: Settings, tenant_id: uuid.UUID, name: str) -> tuple[Path, Path]:
    root = asset_library.library_dir(settings.data_dir, tenant_id)
    clip = root / name
    sidecar = clip.with_suffix(".json")
    if clip.is_symlink() or sidecar.is_symlink() or not clip.resolve().is_relative_to(root.resolve()):
        raise RenderError("the selected B-roll is not in this account's library")
    return clip, sidecar


def prepare(
    settings: Settings, tenant_id: uuid.UUID, placements: list[BrollPlacement], duration_ms: int, snapshot_dir: Path
) -> tuple[list[broll.BrollSlot], list[dict]]:
    """Copy a consistent clip and its exact metadata while library mutations are locked."""
    try:
        planned = broll.manual_slots(
            [{"query": item.asset_name, **item.model_dump(exclude={"asset_name"})} for item in placements],
            duration_ms,
        )
    except ValueError as exc:
        raise RenderError(str(exc)) from exc
    slots, records = [], []
    root = asset_library.library_dir(settings.data_dir, tenant_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    with asset_library.library_lock(root):
        for index, slot in enumerate(planned):
            clip, sidecar = _paths(settings, tenant_id, slot.query)
            try:
                if not clip.is_file():
                    raise ValueError("missing")
                matches = [clip.with_suffix(suffix) for suffix in asset_library.VIDEO_SUFFIXES]
                if sum(path.is_file() or path.is_symlink() for path in matches) != 1:
                    raise ValueError("ambiguous shared sidecar")
                raw = sidecar.read_bytes() if sidecar.is_file() else None
                if raw is not None and len(raw) > 16_384:
                    raise ValueError("metadata is too large")
                metadata = json.loads(raw) if raw is not None else {}
                if not isinstance(metadata, dict):
                    raise ValueError("invalid metadata")
                with clip.open("rb") as source_stream:
                    before = os.fstat(source_stream.fileno())
                    current = clip.stat()
                    if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
                        raise ValueError("clip changed before probing")
                    container = asset_library.clip_container(clip)
                    source = probe(clip, container)
                    if not source.has_video or source.duration_ms < slot.end_ms - slot.start_ms:
                        raise ValueError("clip is too short")
                    source_hash = hashlib.file_digest(source_stream, "sha256").hexdigest()
                    source_stream.seek(0)
                    snapshot = snapshot_dir / f"clip-{index:02d}{clip.suffix}"
                    with snapshot.open("wb") as output:
                        shutil.copyfileobj(source_stream, output)
                    source_stream.seek(0)
                    after_hash = hashlib.file_digest(source_stream, "sha256").hexdigest()
                    current = clip.stat()
                    if (
                        (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)
                        or _digest(snapshot) != source_hash
                        or after_hash != source_hash
                    ):
                        raise ValueError("clip changed while copying")
                if (sidecar.read_bytes() if sidecar.is_file() else None) != raw:
                    raise ValueError("metadata changed while copying")
                bound = metadata.get("asset_name") is not None or metadata.get("asset_sha256") is not None
                if bound and (metadata.get("asset_name") != slot.query or metadata.get("asset_sha256") != source_hash):
                    raise ValueError("metadata does not match this clip")
                record = {
                    "name": slot.query,
                    "start_ms": slot.start_ms,
                    "end_ms": slot.end_ms,
                    "layout": slot.layout,
                    "sha256": source_hash,
                    "metadata_sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
                    "license": metadata.get("license") if bound else None,
                    "author": metadata.get("author") if bound else None,
                    "metadata_binding": "asset-sha256" if bound else "legacy-unverified",
                }
            except (asset_library.AssetRejected, OSError, ValueError) as exc:
                raise RenderError("the selected B-roll is missing, invalid, ambiguous or too short") from exc
            slots.append(replace(slot, path=str(snapshot)))
            records.append(record)
    return slots, records


def verify_snapshot(slots: list[broll.BrollSlot], records: list[dict]) -> None:
    try:
        for slot, record in zip(slots, records, strict=True):
            if not slot.path or _digest(Path(slot.path)) != record["sha256"]:
                raise ValueError("changed")
    except (OSError, ValueError) as exc:
        raise RenderError("a selected B-roll asset changed during rendering") from exc
