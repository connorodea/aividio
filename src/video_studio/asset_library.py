"""A tenant's own B-roll clips, searched before stock.

Clips live in `<data_dir>/tenants/<tenant>/assets/`. A clip is found by tags: the words in its file name, plus an
optional `<name>.json` sidecar with `tags`, `license`, `author` and `container`. No match raises LookupError so
`chain_fetch` moves on to the next source (stock); the clip is used in place and never copied or modified.

An uploaded clip is checked like an uploaded video before it is kept (ingest: magic bytes, then ffprobe reading the
local file only with the sniffed demuxer forced, CPU- and time-capped), and the demuxer is stored as `container`.
The render forces the demuxer on every clip it reads (`clip_container`).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from video_studio import ingest
from video_studio.providers.base import MediaResult
from video_studio.timeline import Provenance

VIDEO_SUFFIXES: Final = frozenset({".mp4", ".mov", ".webm", ".mkv"})
Fetch = Callable[[str, int, Path], MediaResult]


class AssetRejected(ValueError):
    """The upload is not an acceptable clip (name, type or size)."""


class AssetExists(AssetRejected):
    """A clip with that name is already in the library."""


class AssetLimit(AssetRejected):
    """The library already holds the most clips this tenant may keep."""


@dataclass(frozen=True)
class ClipEntry:
    name: str
    size_bytes: int
    tags: list[str]
    license: str | None
    author: str | None


def library_dir(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    return data_dir / "tenants" / str(tenant_id) / "assets"


@contextmanager
def library_lock(directory: Path) -> Iterator[None]:
    """Serialize asset/sidecar changes and snapshots across workers for one tenant."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    with (directory.parent / f".{directory.name}.lock").open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if t}


def _sidecar(clip: Path) -> dict:
    try:
        data = json.loads(clip.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def library_fetch(directory: Path) -> Fetch | None:
    """Fetch that returns the best-tagged clip in `directory`; None when it holds no video."""
    if not directory.is_dir():
        return None
    clips = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES)
    if not clips:
        return None

    def fetch(query: str, index: int, out_dir: Path) -> MediaResult:
        wanted = {_stem(t) for t in _tokens(query)}
        best: tuple[int, Path, dict] | None = None
        for clip in clips:
            meta = _sidecar(clip)
            tags = _tokens(clip.stem)
            for tag in meta.get("tags") or []:
                tags |= _tokens(str(tag))
            score = len(wanted & {_stem(t) for t in tags})
            if score > (best[0] if best else 0):
                best = (score, clip, meta)
        if best is None:
            raise LookupError(f"no clip in the asset library matches {query!r}")
        _, clip, meta = best
        prov = Provenance(
            source="tenant-library",
            license=str(meta.get("license") or "tenant-owned"),
            author=meta.get("author"),
        )
        return MediaResult(clip, "video", prov)

    return fetch


def chain_fetch(*fetches: Fetch | None) -> Fetch | None:
    """Try each source in order; the first that returns wins. All failing re-raises the last error."""
    sources = [f for f in fetches if f is not None]
    if not sources:
        return None

    def fetch(query: str, index: int, out_dir: Path) -> MediaResult:
        error: Exception | None = None
        for source in sources:
            try:
                return source(query, index, out_dir)
            except Exception as exc:  # noqa: BLE001 - any failure means "try the next source"
                error = exc
        assert error is not None
        raise error

    return fetch


def _clean_name(filename: str) -> str:
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, suffix = base.rpartition(".")
    suffix = f".{suffix.lower()}" if dot else ""
    slug = "-".join(t for t in re.split(r"[^a-z0-9]+", stem.lower()) if t)
    if suffix not in VIDEO_SUFFIXES or not slug:
        allowed = ", ".join(sorted(VIDEO_SUFFIXES))
        raise AssetRejected(f"a clip needs a name and one of these endings: {allowed}")
    return slug[:80] + suffix


def _entry(clip: Path) -> ClipEntry:
    meta = _sidecar(clip)
    tags = [str(t) for t in meta.get("tags") or []]
    return ClipEntry(clip.name, clip.stat().st_size, tags, meta.get("license"), meta.get("author"))


def add_clip(
    directory: Path,
    filename: str,
    data: bytes,
    tags: list[str] | None = None,
    license: str | None = None,
    author: str | None = None,
    max_clips: int | None = None,
) -> ClipEntry:
    with library_lock(directory):
        return _add_clip(directory, filename, data, tags, license, author, max_clips)


def _add_clip(
    directory: Path,
    filename: str,
    data: bytes,
    tags: list[str] | None,
    license: str | None,
    author: str | None,
    max_clips: int | None,
) -> ClipEntry:
    name = _clean_name(filename)
    if not data:
        raise AssetRejected("the clip is empty")
    if max_clips is not None and len(list_clips(directory)) >= max_clips:
        raise AssetLimit(f"{max_clips} clips are already uploaded; delete one first")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    if target.exists():
        raise AssetExists(f"{name} is already in the library; delete it first")
    if any(target.with_suffix(suffix).exists() or target.with_suffix(suffix).is_symlink() for suffix in VIDEO_SUFFIXES):
        raise AssetExists("another clip with this name already uses the same metadata")
    part = directory / f".{uuid.uuid4().hex}.part"
    try:
        part.write_bytes(data)
        container = validate_clip(part)
        try:
            os.link(part, target)  # never replaces a clip another request stored meanwhile
        except FileExistsError:
            raise AssetExists(f"{name} is already in the library; delete it first") from None
    finally:
        part.unlink(missing_ok=True)
    meta: dict = {
        "tags": sorted({t.strip().lower() for t in tags or [] if t.strip()}),
        "asset_name": name,
        "asset_sha256": hashlib.sha256(data).hexdigest(),
    }
    if license:
        meta["license"] = license
    if author:
        meta["author"] = author
    meta["container"] = container
    target.with_suffix(".json").write_text(json.dumps(meta))
    return _entry(target)


def validate_clip(path: Path) -> str:
    """Check an untrusted clip before anything decodes it; returns the demuxer to force ('mov' or 'matroska').

    Same steps as an uploaded video (ingest), except B-roll needs no audio track: magic bytes say MP4/MOV or
    Matroska/WebM, then ffprobe (local file only, demuxer forced, CPU- and time-capped) must find a video track in an
    allowed codec, sane dimensions and a readable duration."""
    try:
        family = ingest.sniff(path)
        info = ingest.ffprobe(path, demuxer=ingest.FAMILY_DEMUXERS[family])
    except ingest.UploadRejected as exc:
        raise AssetRejected(str(exc)) from None
    fmt = info.get("format") or {}
    container = ingest.CONTAINERS.get(fmt.get("format_name", ""))
    if container is None or container != ingest.FAMILY_DEMUXERS[family]:
        raise AssetRejected("the clip's contents do not match an MP4, MOV, WebM or MKV video")
    streams = info.get("streams") or []
    video = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not video:
        raise AssetRejected("the clip has no video track")
    v = video[0]
    if v.get("codec_name") not in ingest.VIDEO_CODECS:
        raise AssetRejected(f"unsupported video codec {v.get('codec_name')}; use {ingest.VIDEO_CODEC_HINT}")
    width, height = int(v.get("width") or 0), int(v.get("height") or 0)
    if not (16 <= width <= ingest.MAX_DIMENSION and 16 <= height <= ingest.MAX_DIMENSION):
        raise AssetRejected(f"clip size {width}x{height} is outside 16-{ingest.MAX_DIMENSION} pixels")
    try:
        duration = float(fmt.get("duration") or v.get("duration"))
    except (TypeError, ValueError):
        raise AssetRejected("the clip has no readable duration") from None
    if duration <= 0:
        raise AssetRejected("the clip has no readable duration")
    return container


def clip_container(clip: Path) -> str:
    """The demuxer ffmpeg must be forced to when it reads `clip` ('mov' or 'matroska'), from its magic bytes at use
    time, so a clip stored before the upload check existed, or a downloaded stock clip, is covered too. A container
    stored when the clip was checked must agree. Raises AssetRejected when the file is not MP4/MOV or Matroska/WebM."""
    try:
        container = ingest.FAMILY_DEMUXERS[ingest.sniff(clip)]
    except (ingest.UploadRejected, OSError) as exc:
        raise AssetRejected("this clip is not an MP4, MOV, WebM or MKV video") from exc  # the name is the caller's
    stored = _sidecar(clip).get("container")
    if stored in ingest.FAMILY_DEMUXERS.values() and stored != container:
        raise AssetRejected("this clip no longer matches the container it was checked as")
    return container


def list_clips(directory: Path) -> list[ClipEntry]:
    if not directory.is_dir():
        return []
    clips = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES)
    return [_entry(p) for p in clips]


def remove_clip(directory: Path, name: str) -> None:
    with library_lock(directory):
        clip = directory / name
        if Path(name).name != name or clip.suffix.lower() not in VIDEO_SUFFIXES or not clip.is_file():
            raise FileNotFoundError(name)
        clip.unlink()
        clip.with_suffix(".json").unlink(missing_ok=True)
