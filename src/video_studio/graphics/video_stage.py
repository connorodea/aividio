"""Private, content-pinned footage snapshots for the existing Timeline renderer.

Initial slice: one zero-based H.264 video track in an admitted MP4/MOV upload.
No implicit source looping, URL ingestion, audio extraction, job admission or
billing. The caller owns the private job root and authenticated tenant identity.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import Upload, UploadStatus
from video_studio.graphics.audio_stage import AudioStageError, _copy_pinned, _copy_s3_pinned
from video_studio.ingest import MAX_AUDIO_BYTES, ffprobe, sniff, source_path
from video_studio.objectstore import S3ObjectStore
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import _check_visual_coverage, _ffmpeg, visual_segment_plan
from video_studio.timeline import Asset, Provenance, Timeline

# Private snapshot limits, not subscription or upload policy. Reuse the existing
# bounded copy helper's ceiling; do not increase it to admit larger video files.
MAX_STAGED_VIDEO_BYTES = MAX_AUDIO_BYTES
MAX_STAGED_VIDEO_ASSETS = 8
MAX_REQUESTED_MS = 120_000


class VideoStageError(ValueError):
    """Safe failure for an unavailable or unsupported footage snapshot."""


@dataclass(frozen=True)
class FootageRef:
    sha256: str
    required_ms: int | Fraction  # longest requested prefix of this source; no offsets yet


@dataclass(frozen=True)
class StagedFootage:
    asset: Asset
    duration_ms: int | Fraction  # verified usable prefix, not unverified remaining track length


def _verify_decoded_prefix(path: Path, required_ms: int | Fraction, rate: Fraction, tick: Fraction) -> None:
    """Strictly decode the bounded CFR prefix without duplicating dropped frames.

    The initial footage subset accepts only a 1–60 fps presentation grid. The
    existing renderer's fps/loop filters must not hide missing source frames.
    Framehash uses tiny decoded frames and the original clock, not output FPS.
    """
    if not 1 <= rate <= 60 or not 0 < tick < 1 / (2 * rate):
        raise ValueError("unsupported footage clock")
    if max(tick.numerator, tick.denominator) > 2**31 - 1:
        raise ValueError("unsupported footage time base")
    count = ceil(Fraction(required_ms, 1000) * rate)
    timeout = 120
    try:
        proc = run_bounded(
            [
                _ffmpeg(),
                "-v",
                "error",
                "-nostdin",
                "-xerror",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-err_detect",
                "explode",
                "-max_pixels",
                str(4096**2),
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-enable_drefs",
                "0",
                "-use_absolute_path",
                "0",
                "-copyts",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                "scale=16:16:flags=area",
                "-fps_mode",
                "passthrough",
                "-enc_time_base",
                f"{tick.numerator}:{tick.denominator}",
                "-frames:v",
                str(count),
                "-c:v",
                "rawvideo",
                "-threads:v",
                "1",
                "-f",
                "framehash",
                "-hash",
                "sha256",
                "pipe:1",
            ],
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
        raise ValueError("footage decode failed") from exc
    if proc.returncode or proc.stderr:
        raise ValueError("footage decode failed")
    lines = proc.stdout.decode("ascii").splitlines()
    clocks = [Fraction(line.split(":", 1)[1].strip()) for line in lines if line.startswith("#tb 0:")]
    if clocks != [tick]:
        raise ValueError("unexpected decoded clock")
    rows = [line.split(",") for line in lines if line and not line.startswith("#")]
    if len(rows) != count:
        raise ValueError("decoded footage prefix is short")
    for index, fields in enumerate(rows):
        if len(fields) != 6 or int(fields[0]) != 0:
            raise ValueError("unexpected decoded frame")
        stamp = int(fields[2]) * tick
        if abs(stamp - Fraction(index, 1) / rate) > tick:
            raise ValueError("discontinuous decoded footage prefix")
        if index == count - 1 and stamp + int(fields[3]) * tick + tick < Fraction(required_ms, 1000):
            raise ValueError("last decoded frame does not cover the requested footage prefix")


def _video_duration(path: Path, row: Upload, required_ms: int | Fraction) -> int | Fraction:
    """Check the playable video stream, not the possibly longer container/audio."""
    try:
        if sniff(path) != "isobmff":
            raise ValueError("container")
        info = ffprobe(path, demuxer="mov")
        videos = [s for s in info["streams"] if s["codec_type"] == "video"]
        if len(videos) != 1:
            raise ValueError("ambiguous video stream")
        v = videos[0]
        if (v.get("disposition") or {}).get("attached_pic") or v["codec_name"] != "h264":
            raise ValueError("unsupported video stream")
        # Rotation/alternate tracks are outside this first source prefix slice.
        if any("rotation" in side for side in v.get("side_data_list", [])) or (v.get("tags") or {}).get("rotate"):
            raise ValueError("rotated video")
        if (v["width"], v["height"]) != (row.width, row.height):
            raise ValueError("video dimensions changed")
        time_base = Fraction(v["time_base"])
        if time_base <= 0 or int(v["start_pts"]) != 0:
            raise ValueError("nonzero video start")
        duration = int(v["duration_ts"]) * time_base * 1000
        # MP4 edit-list duration can round down to the movie's millisecond
        # clock while the final decoded frame spans the full requested interval.
        # Verify that frame's end separately; one missing frame is never padded.
        if duration <= 0 or duration + 1 < required_ms:
            raise ValueError("video track too short")
        _verify_decoded_prefix(path, required_ms, Fraction(v["r_frame_rate"]), time_base)
        return required_ms
    except (
        KeyError,
        TypeError,
        ValueError,
        ZeroDivisionError,
        OverflowError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        raise VideoStageError(
            "footage requires one zero-based H.264 track with a continuous 1–60 fps requested prefix"
        ) from exc


@contextmanager
def stage_motion_footage(
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    job_dir: Path,
    refs: Mapping[str, FootageRef],
    *,
    object_store: S3ObjectStore | None = None,
) -> Iterator[dict[str, StagedFootage]]:
    """Authorize all references before IO; yield only verified private assets.

    The existing renderer can loop video sources. This admission seam refuses
    short or discontinuous decoded prefixes. Overlay integration remains a
    separate acceptance gate. Reauthorize and restage on every retry.
    """
    if len(refs) > MAX_STAGED_VIDEO_ASSETS:
        raise VideoStageError("too many footage assets")
    expected: dict[uuid.UUID, FootageRef] = {}
    for asset_id, ref in refs.items():
        try:
            uid = uuid.UUID(asset_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise VideoStageError("footage asset must be a canonical upload id") from exc
        if str(uid) != asset_id:
            raise VideoStageError("footage asset must be a canonical upload id")
        if (
            not isinstance(ref, FootageRef)
            or type(ref.sha256) is not str
            or not re.fullmatch(r"[a-f0-9]{64}", ref.sha256)
            or type(ref.required_ms) not in (int, Fraction)
            or (isinstance(ref.required_ms, Fraction) and ref.required_ms.denominator > 60)
            or not 0 < ref.required_ms <= MAX_REQUESTED_MS
        ):
            raise VideoStageError("invalid footage reference")
        expected[uid] = ref
    if not expected:
        yield {}
        return
    rows = (
        db.execute(
            select(Upload).where(
                Upload.tenant_id == tenant_id,
                Upload.id.in_(expected),
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
            )
        )
        .scalars()
        .all()
    )
    if {row.id for row in rows} != set(expected):
        raise VideoStageError("footage upload unavailable")
    total = 0
    for row in rows:
        ref = expected[row.id]
        if (
            Path(row.filename).suffix.lower() not in {".mp4", ".mov", ".m4v"}
            or row.container != "mov"
            or row.sha256 != ref.sha256
            or type(row.duration_ms) is not int
            or row.duration_ms < int(ref.required_ms)
            or type(row.width) is not int
            or type(row.height) is not int
            or not 16 <= row.width <= 4096
            or not 16 <= row.height <= 4096
            or type(row.size_bytes) is not int
            or not 0 < row.size_bytes <= MAX_STAGED_VIDEO_BYTES
            or row.received_bytes != row.size_bytes
        ):
            raise VideoStageError("footage upload metadata does not match the pinned asset")
        total += row.size_bytes
        if total > MAX_STAGED_VIDEO_BYTES:
            raise VideoStageError("footage snapshot exceeds storage bound")
    with tempfile.TemporaryDirectory(prefix="creative-footage-", dir=job_dir) as directory:
        root = Path(directory)
        staged: dict[str, StagedFootage] = {}
        for row in rows:
            ref = expected[row.id]
            asset_id = str(row.id)
            dest = root / (asset_id + ".mp4")
            try:
                if object_store is None:
                    _copy_pinned(source_path(data_dir, tenant_id, row.id), dest, row.size_bytes, ref.sha256)
                else:
                    _copy_s3_pinned(object_store, tenant_id, row.id, dest, row.size_bytes, ref.sha256)
            except AudioStageError as exc:
                raise VideoStageError("footage upload bytes unavailable or changed") from exc
            duration_ms = _video_duration(dest, row, ref.required_ms)
            staged[asset_id] = StagedFootage(
                Asset(
                    id=asset_id,
                    kind="video",
                    path=dest.relative_to(job_dir).as_posix(),
                    sha256=ref.sha256,
                    provenance=Provenance(source="upload", license="user", upload_id=asset_id),
                ),
                duration_ms,
            )
        yield staged


def timeline_footage_refs(tl: Timeline, pins: Mapping[str, str]) -> dict[str, FootageRef]:
    """Plan zero-based, tenant-pinned prefixes from the canonical segment frame budget.

    Pins and all non-footage assets are worker-admitted, not a public Timeline API.
    The incoming transition head is cloned by the renderer; only outgoing tails
    need extra source frames. A reused asset needs its longest prefix, not a sum.
    """
    if not pins:
        return {}
    if tl.effects is not None and tl.effects.beat_sync:
        raise VideoStageError("beat snapping is not supported for strict footage")
    if not 0 < tl.duration_ms <= MAX_REQUESTED_MS or not 12 <= tl.fps <= 60:
        raise VideoStageError("strict footage timeline exceeds creative bounds")
    visuals = _check_visual_coverage(tl)
    frames, _, _, tails = visual_segment_plan(tl, visuals)
    if not set(pins) <= {v.asset_id for v in visuals} or set(pins) & {a.asset_id for a in tl.audio()}:
        raise VideoStageError("footage must reference only assets in the visual track")
    required: dict[str, FootageRef] = {}
    for clip, count, tail in zip(visuals, frames, tails, strict=True):
        if clip.asset_id not in pins:
            continue
        asset = tl.asset(clip.asset_id)
        digest = pins[clip.asset_id]
        if asset.kind != "video" or asset.sha256 != digest:
            raise VideoStageError("footage asset kind or digest mismatch")
        prefix = Fraction((count + tail) * 1000, tl.fps)
        if prefix > MAX_REQUESTED_MS:
            raise VideoStageError("footage prefix exceeds creative bounds")
        previous = required.get(asset.id)
        if previous is None or prefix > previous.required_ms:
            required[asset.id] = FootageRef(digest, prefix)
    return required


@contextmanager
def stage_timeline_footage(
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    job_dir: Path,
    tl: Timeline,
    pins: Mapping[str, str],
    *,
    object_store: S3ObjectStore | None = None,
) -> Iterator[tuple[Timeline, frozenset[str]]]:
    """Replace footage paths only with tenant-authorized private snapshots.

    Render inside this context with strict_video_assets set to the returned IDs.
    The input timeline is not mutated; staged paths must not be persisted.
    """
    refs = timeline_footage_refs(tl, pins)
    if not refs:
        yield tl.model_copy(deep=True), frozenset()
        return
    with stage_motion_footage(db, tenant_id, data_dir, job_dir, refs, object_store=object_store) as staged:
        if set(staged) != set(refs):
            raise VideoStageError("staged footage does not match requested assets")
        for asset_id, entry in staged.items():
            ref = refs[asset_id]
            if (
                entry.asset.id != asset_id
                or entry.asset.kind != "video"
                or entry.asset.sha256 != ref.sha256
                or entry.duration_ms < ref.required_ms
            ):
                raise VideoStageError("staged footage does not cover its pinned prefix")
        assets = [(staged[a.id].asset if a.id in staged else a).model_copy(deep=True) for a in tl.assets]
        if len({a.path for a in assets}) != len(assets):
            raise VideoStageError("timeline assets cannot share a staged path")
        yield tl.model_copy(update={"assets": assets}, deep=True), frozenset(staged)
