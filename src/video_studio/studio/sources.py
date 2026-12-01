"""Where a project's media is, and what is in it.

A project's media is an upload the tenant made, or the video a job made (an animated video, or a re-voiced one). Both
are found on local disk, or fetched from the object store first when the server keeps files there.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from video_studio.config import Settings
from video_studio.db import Job, StudioProject, Upload, UploadStatus, session_scope
from video_studio.ingest import AUDIO_CODECS, VIDEO_CODECS, _fps, _rotation, ffprobe, is_audio, source_path
from video_studio.render import RenderError
from video_studio.storage import job_dir

OUTPUT_NAMES = ("output.mp4", "output.m4a")


@dataclass(frozen=True)
class Source:
    path: Path
    container: str  # the demuxer ffmpeg is told to use, never guessed from the content
    has_video: bool
    has_audio: bool
    duration_ms: int
    width: int
    height: int
    fps: float
    sha256: str | None = None
    video_codec: str | None = None
    display_aspect: tuple[int, int] | None = None


def probe(path: Path, container: str) -> Source:
    """Read a file the server holds. Dimensions are the ones a player shows: a phone video turned on its side counts
    as the other way round."""
    info = ffprobe(path, demuxer=container)
    video = next(
        (
            s
            for s in info["streams"]
            if s.get("codec_type") == "video"
            and s.get("codec_name") != "mjpeg"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio = next((s for s in info["streams"] if s.get("codec_type") == "audio"), None)
    if video is None and audio is None:
        raise RenderError("the media has no video or audio track")
    duration_ms = round(float(info["format"].get("duration") or 0) * 1000)
    if duration_ms <= 0:
        raise RenderError("the media has no length")
    width = height = 0
    fps = 30.0
    display_aspect = None
    if video is not None:
        width, height = int(video["width"]), int(video["height"])
        # ffprobe's display aspect includes non-square pixels, before applying the rotation matrix.
        aspect = (video.get("display_aspect_ratio") or "").split(":")
        if len(aspect) == 2 and all(side.isdigit() and int(side) > 0 for side in aspect):
            display_aspect = (int(aspect[0]), int(aspect[1]))
        if _rotation(video) in (90, 270):
            width, height = height, width
            if display_aspect:
                display_aspect = display_aspect[::-1]
        fps = _fps(video)
    codec = video.get("codec_name") if video is not None else None
    return Source(
        path,
        container,
        video is not None,
        audio is not None,
        duration_ms,
        width,
        height,
        fps,
        None,
        codec,
        display_aspect,
    )


def _fetch(settings: Settings, key: str, dest: Path) -> None:
    if not dest.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        dest.parent.mkdir(parents=True, exist_ok=True)
        from_settings(settings).get_file(key, dest)


def locate(settings: Settings, project: StudioProject) -> Source:
    """The project's media on local disk, probed. Raises RenderError when it is gone."""
    from video_studio.objectstore import object_key, upload_key

    if project.upload_id is not None:
        with session_scope() as db:
            upload = db.get(Upload, project.upload_id)
            if upload is None or upload.tenant_id != project.tenant_id or upload.status != UploadStatus.READY:
                raise RenderError("the project's media is no longer available")
            container, sha = upload.container or "mov", upload.sha256
        path = source_path(settings.data_dir, project.tenant_id, project.upload_id)
        _fetch(settings, upload_key(project.tenant_id, project.upload_id), path)
        if not path.exists():
            raise RenderError("the project's media file is missing")
        found = probe(path, container)
        return Source(**{**found.__dict__, "sha256": sha})
    if project.source_job_id is not None:
        with session_scope() as db:
            job = db.get(Job, project.source_job_id)
            if job is None or job.tenant_id != project.tenant_id or job.purged_at is not None:
                raise RenderError("the video this project was made from was deleted")
        directory = job_dir(settings.data_dir, project.tenant_id, project.source_job_id)
        for name in OUTPUT_NAMES:
            path = directory / name
            _fetch(settings, object_key(project.tenant_id, project.source_job_id, name), path)
            if path.exists():
                return probe(path, "mov")
        raise RenderError("the project's media file is missing")
    raise RenderError("the project has no media")


def is_audio_upload(upload: Upload) -> bool:
    return is_audio(upload.filename)


def new_name(base: str, taken: set[str]) -> str:
    """`base`, or `base (2)`, `base (3)` ... when a project of that name exists."""
    base = base[:200]
    if base not in taken:
        return base
    n = 2
    while True:
        suffix = f" ({n})"
        candidate = base[: 200 - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
        n += 1


def new_id() -> uuid.UUID:
    return uuid.uuid4()


__all__ = ["AUDIO_CODECS", "OUTPUT_NAMES", "VIDEO_CODECS", "Source", "is_audio_upload", "locate", "new_name", "probe"]
