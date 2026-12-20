"""Resolve tenant-owned PNG/JPEG uploads into private source and picture snapshots."""

from __future__ import annotations

import hashlib
import re
import tempfile
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import Upload, UploadStatus
from video_studio.graphics.audio_stage import AudioStageError, _copy_pinned, _copy_s3_pinned
from video_studio.graphics.creative_spec import MAX_IMAGE_ASSETS, MAX_TOTAL_IMAGE_SOURCE_BYTES
from video_studio.ingest import IMAGE_EXTENSIONS, clean_filename, sniff_image, source_path
from video_studio.objectstore import S3ObjectStore
from video_studio.raster_asset import MAX_IMAGE_DIMENSION, MAX_IMAGE_PIXELS, MAX_IMAGE_SOURCE_BYTES, decode_image
from video_studio.timeline import Asset, Provenance


@dataclass(frozen=True)
class StagedImage:
    source: Path
    asset: Asset


@contextmanager
def stage_creative_images(
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    root: Path,
    pins: Mapping[str, str],
    *,
    object_store: S3ObjectStore | None = None,
) -> Iterator[dict[str, StagedImage]]:
    if not pins:
        yield {}
        return
    if len(pins) > MAX_IMAGE_ASSETS:
        raise ValueError("too many creative image uploads")
    ids = []
    for key, digest in pins.items():
        try:
            uid = uuid.UUID(key)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("image must reference a canonical upload ID") from exc
        if str(uid) != key or type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("image requires a canonical upload ID and SHA-256 digest")
        ids.append(uid)
    rows = db.scalars(
        select(Upload).where(
            Upload.id.in_(ids),
            Upload.tenant_id == tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
    ).all()
    if {row.id for row in rows} != set(ids):
        raise ValueError("image upload unavailable")
    total = 0
    for row in rows:
        if (
            row.container not in {"png", "jpeg"}
            or row.container != IMAGE_EXTENSIONS.get(Path(clean_filename(row.filename)).suffix.lower())
            or row.has_audio is not False
            or row.duration_ms is not None
            or type(row.width) is not int
            or not 1 <= row.width <= MAX_IMAGE_DIMENSION
            or type(row.height) is not int
            or not 1 <= row.height <= MAX_IMAGE_DIMENSION
            or row.width * row.height > MAX_IMAGE_PIXELS
            or row.sha256 != pins[str(row.id)]
            or type(row.size_bytes) is not int
            or not 0 < row.size_bytes <= MAX_IMAGE_SOURCE_BYTES
            or row.received_bytes != row.size_bytes
        ):
            raise ValueError("image upload differs from pinned metadata")
        total += row.size_bytes
    if total > MAX_TOTAL_IMAGE_SOURCE_BYTES:
        raise ValueError("creative images exceed the total source byte limit")

    with tempfile.TemporaryDirectory(prefix="creative-images-", dir=root) as directory:
        staged = {}
        for row in rows:
            key = str(row.id)
            original = Path(directory) / (key + ".source")
            normalized = Path(directory) / (key + ".png")
            try:
                if object_store is None:
                    _copy_pinned(source_path(data_dir, tenant_id, row.id), original, row.size_bytes, row.sha256)
                else:
                    _copy_s3_pinned(object_store, tenant_id, row.id, original, row.size_bytes, row.sha256)
                if sniff_image(original) != row.container:
                    raise ValueError("image upload format changed")
                with decode_image(original.read_bytes()) as image:
                    if image.size != (row.width, row.height):
                        raise ValueError("image upload dimensions changed")
                    image.save(normalized, format="PNG", compress_level=6)
            except AudioStageError as exc:
                raise ValueError("image upload bytes unavailable or changed") from exc
            normalized.chmod(0o400)
            with normalized.open("rb") as content:
                digest = hashlib.file_digest(content, "sha256").hexdigest()
            asset = Asset(
                id=key,
                kind="image",
                path=normalized.relative_to(root).as_posix(),
                sha256=digest,
                provenance=Provenance(source="upload", license="user", upload_id=key),
            )
            staged[key] = StagedImage(original, asset)
        yield staged
