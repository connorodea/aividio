"""Stage content-pinned, tenant-owned audio uploads for the creative motion adapter.

This worker seam reuses the existing READY upload validation and canonical
local/S3 source identity. It does not admit jobs or change quotas.
The caller must supply a private job directory and an authenticated tenant ID.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import Upload, UploadStatus
from video_studio.graphics.motion_audio import MAX_AUDIO_TRACKS, AudioCue, StagedAudio
from video_studio.ingest import MAX_AUDIO_BYTES, ffprobe, is_audio, source_path
from video_studio.objectstore import S3ObjectStore
from video_studio.timeline import Asset, Provenance

# Bound the total private snapshot as well as each upload. Not a billing limit.
MAX_STAGED_AUDIO_BYTES = MAX_AUDIO_BYTES
_SUFFIX = {"flac": ".flac", "wav": ".wav", "mp3": ".mp3", "mov": ".m4a"}
_BLOCK = 1 << 20


class AudioStageError(ValueError):
    """A safe failure reason for an unavailable or invalid audio snapshot."""


def _copy_stream(src: BinaryIO, dest: Path, size: int, digest: str) -> None:
    """Bound bytes written, checking the exact stream consumed by the renderer."""
    if type(size) is not int or not 0 < size <= MAX_AUDIO_BYTES:
        raise AudioStageError("invalid audio upload size")
    hasher = hashlib.sha256()
    written = 0
    with dest.open("xb") as out:
        while chunk := src.read(min(_BLOCK, size - written + 1)):
            written += len(chunk)
            if written > size:
                raise AudioStageError("audio upload size changed")
            hasher.update(chunk)
            out.write(chunk)
        if written != size or hasher.hexdigest() != digest:
            raise AudioStageError("audio upload content changed")
    dest.chmod(0o400)


def _copy_s3_pinned(
    store: S3ObjectStore,
    tenant_id: uuid.UUID,
    upload_id: uuid.UUID,
    dest: Path,
    size: int,
    digest: str,
) -> None:
    if type(size) is not int or not 0 < size <= MAX_AUDIO_BYTES:
        raise AudioStageError("invalid audio upload size")
    try:
        with store.open_upload(tenant_id, upload_id, expected_size=size) as src:
            _copy_stream(src, dest, size, digest)
    except AudioStageError:
        raise
    except (BotoCoreError, ClientError, OSError, ValueError) as exc:
        raise AudioStageError("audio upload unavailable in object storage") from exc


def _copy_pinned(source: Path, dest: Path, size: int, digest: str) -> None:
    """Copy and verify in one pass; never trust a hash of a different file read."""
    if type(size) is not int or not 0 < size <= MAX_AUDIO_BYTES:
        raise AudioStageError("invalid audio upload size")
    try:
        # Refuse final-component symlinks and nonregular files without blocking
        # on a FIFO. Ancestors are server-controlled upload/job directories.
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise AudioStageError("audio upload size or file type changed")
            _copy_stream(src, dest, size, digest)
    except OSError as exc:
        raise AudioStageError("audio upload unavailable locally") from exc


def _validate_m4a_clock(path: Path, duration_ms: int) -> None:
    """Refuse ambiguous M4A tracks before handing them to the canonical mixer.

    Ingest records the container duration and accepts the first audio stream.
    The mixer selects an audio stream without a user-specified track index, so
    require one stream with a zero-based clock and matching measured duration.
    WAV/MP3 do not use MOV edit lists or multiple audio tracks.
    """
    try:
        info = ffprobe(path, demuxer="mov")
        audio = [stream for stream in info["streams"] if stream["codec_type"] == "audio"]
        if len(audio) != 1:
            raise ValueError("ambiguous audio stream")
        stream = audio[0]
        time_base = Fraction(stream["time_base"])
        start = int(stream["start_pts"]) * time_base
        duration = int(stream["duration_ts"]) * time_base
        if time_base <= 0 or abs(start) > time_base or duration <= 0 or abs(round(duration * 1000) - duration_ms) > 1:
            raise ValueError("inconsistent audio clock")
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError, OSError, RuntimeError) as exc:
        raise AudioStageError("M4A requires one zero-based audio stream matching the upload duration") from exc


class AudioUploadUnavailable(AudioStageError):
    """At least one upload was not found in the tenant workspace."""


def motion_audio_sources(
    db: Session, tenant_id: uuid.UUID, cues: Sequence[AudioCue], *, lock: bool = False
) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, Upload]]:
    """Validate tenant ownership, digests and bounds before staging audio bytes."""
    if len(cues) > MAX_AUDIO_TRACKS:
        raise AudioStageError("too many audio tracks")
    expected: dict[uuid.UUID, str] = {}
    for cue in cues:
        if not isinstance(cue, AudioCue):
            raise AudioStageError("invalid audio cue")
        try:
            asset_id = uuid.UUID(cue.asset_id)
        except ValueError as exc:
            raise AudioStageError("audio asset must be a canonical upload id") from exc
        if str(asset_id) != cue.asset_id:
            raise AudioStageError("audio asset must be a canonical upload id")
        if expected.setdefault(asset_id, cue.asset_sha256) != cue.asset_sha256:
            raise AudioStageError("conflicting audio digests")
    if not expected:
        return {}, {}

    query = select(Upload).where(
        Upload.tenant_id == tenant_id,
        Upload.id.in_(expected),
        Upload.status == UploadStatus.READY,
    )
    if lock:
        query = (
            query.order_by(Upload.id).with_for_update(read=True, of=Upload).execution_options(populate_existing=True)
        )
    rows = db.scalars(query).all()
    if {row.id for row in rows} != set(expected):
        raise AudioUploadUnavailable("audio upload unavailable")
    total = 0
    for row in rows:
        if (
            not is_audio(row.filename)
            or row.container not in _SUFFIX
            or row.has_audio is not True
            or row.width is not None
            or row.height is not None
            or row.sha256 != expected[row.id]
            or type(row.duration_ms) is not int
            or row.duration_ms <= 0
            or type(row.size_bytes) is not int
            or not 0 < row.size_bytes <= MAX_AUDIO_BYTES
            or row.received_bytes != row.size_bytes
        ):
            raise AudioStageError("audio upload metadata does not match the pinned asset")
        total += row.size_bytes
        if total > MAX_STAGED_AUDIO_BYTES:
            raise AudioStageError("audio snapshot exceeds storage bound")

    return expected, {row.id: row for row in rows}


@contextmanager
def stage_motion_audio(
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    job_dir: Path,
    cues: Sequence[AudioCue],
    *,
    object_store: S3ObjectStore | None = None,
) -> Iterator[dict[str, StagedAudio]]:
    """Yield a private snapshot for build_motion_timeline and render.

    The existing ingest path has already probed READY uploads. Matching its
    exact size and digest binds that measured duration to the staged bytes.
    M4A additionally requires an unambiguous stream clock because its container
    duration may represent a different track or a nonzero edit-list start.
    The snapshot exists only inside this context; never persist its temporary
    paths as a durable job input. Reauthorize and restage on retry. An explicit
    server-configured S3 store selects S3 exclusively; never fall back to local
    bytes after an S3 error.
    """
    expected, uploads = motion_audio_sources(db, tenant_id, cues)
    if not expected:
        yield {}
        return

    with tempfile.TemporaryDirectory(prefix="creative-audio-", dir=job_dir) as directory:
        root = Path(directory)
        staged: dict[str, StagedAudio] = {}
        for row in uploads.values():
            asset_id = str(row.id)
            dest = root / (asset_id + _SUFFIX[row.container])
            if object_store is None:
                _copy_pinned(source_path(data_dir, tenant_id, row.id), dest, row.size_bytes, expected[row.id])
            else:
                _copy_s3_pinned(object_store, tenant_id, row.id, dest, row.size_bytes, expected[row.id])
            if row.container == "mov":
                _validate_m4a_clock(dest, row.duration_ms)
            staged[asset_id] = StagedAudio(
                Asset(
                    id=asset_id,
                    kind="audio",
                    path=dest.relative_to(job_dir).as_posix(),
                    sha256=expected[row.id],
                    provenance=Provenance(source="upload", license="user", upload_id=asset_id),
                ),
                row.duration_ms,
            )
        yield staged
