"""Owned clip inputs and verified, per-attempt output artifacts."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from vidmation.config.settings import Settings
from vidmation.models.channel import Channel
from vidmation.models.video import CLIP_PLAN_KEY, Video, VideoStatus
from vidmation.services.clipsmachine.engine import ClipRequest, generate_clips

PLAN_KEY = CLIP_PLAN_KEY
ACTIVE_JOB_KEY = "clip_job_id"
RESULT_KEY = "clip_result"
MAX_SOURCE_BYTES = 4 * 1024**3
MAX_CLIP_BYTES = 512 * 1024**2


class ClipOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    num_clips: int = Field(default=3, strict=True, ge=1, le=8)
    min_duration: float = Field(default=20, strict=True, ge=1, le=180)
    max_duration: float = Field(default=60, strict=True, ge=1, le=180)
    model: Literal["tiny", "base", "small", "medium", "large", "turbo"] = "base"
    reframe: Literal["fit", "crop"] = "fit"
    captions: Literal["simple", "animated", "none"] = "simple"

    @model_validator(mode="after")
    def check_duration(self) -> ClipOptions:
        if self.min_duration > self.max_duration:
            raise ValueError("minimum duration must not exceed maximum duration")
        return self


class ClipPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_video_id: UUID
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    options: ClipOptions


class ClipArtifact(BaseModel):
    index: int = Field(ge=1, le=8)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int = Field(gt=0, le=MAX_CLIP_BYTES)
    duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    has_audio: bool


class ClipResultSet(BaseModel):
    job_id: UUID
    clips: list[ClipArtifact] = Field(min_length=1, max_length=8)


def owned_source(session: Session, source_id: UUID, owner_id: str | None, channel_id: str) -> Video | None:
    if owner_id is None:
        return None
    return session.scalar(
        select(Video)
        .join(Channel, Channel.id == Video.channel_id)
        .where(
            Video.id == str(source_id),
            Video.user_id == owner_id,
            Video.channel_id == channel_id,
            Channel.user_id == owner_id,
        )
    )


def clip_metadata(video: Video) -> dict:
    return video.script_json if isinstance(video.script_json, dict) else {}


def clip_plan(video: Video) -> ClipPlan:
    return ClipPlan.model_validate(clip_metadata(video).get(PLAN_KEY))


def source_path(settings: Settings, source: Video) -> Path:
    if source.status not in (VideoStatus.READY, VideoStatus.UPLOADED) or not source.file_path:
        raise ValueError("The selected source video has no completed render")
    expected = settings.output_dir.resolve() / f"{UUID(source.id)}_final.mp4"
    if expected.is_symlink() or Path(source.file_path).resolve() != expected or not expected.is_file():
        raise ValueError("The selected source render is unavailable")
    return expected


def fingerprint(path: Path, limit: int, copy: BinaryIO | None = None) -> tuple[str, int]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Clip media is unavailable")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            size += len(chunk)
            if size > limit:
                raise ValueError("Clip media exceeds its size limit")
            digest.update(chunk)
            if copy is not None:
                copy.write(chunk)
    if not size:
        raise ValueError("Clip media is empty")
    return digest.hexdigest(), size


def attempt_directory(settings: Settings, video_id: str, job_id: str) -> Path:
    path = settings.data_dir.resolve() / "clip-artifacts" / str(UUID(video_id)) / str(UUID(job_id))
    if path.resolve() != path:
        raise ValueError("Clip workspace is unavailable")
    return path


def clip_filename(index: int) -> str:
    return f"clip-{index:02}.mp4"


def verified_artifact(path: Path, index: int, options: ClipOptions) -> ClipArtifact:
    digest, size = fingerprint(path, MAX_CLIP_BYTES)
    try:
        data = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-i",
                    str(path),
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                ],
                timeout=15,
                stderr=subprocess.PIPE,
            )
        )
        streams = data["streams"]
        video = next(s for s in streams if s["codec_type"] == "video")
        width, height = video["width"], video["height"]
        duration = float(data["format"]["duration"])
        audio = any(s["codec_type"] == "audio" for s in streams)
        if (
            video["codec_name"] != "h264"
            or "mp4" not in data["format"]["format_name"].split(",")
            or width * 16 != height * 9
            or not options.min_duration - 0.5 <= duration <= options.max_duration + 0.5
            or (options.captions != "none" and not audio)
        ):
            raise ValueError("Clip does not match its video, duration or audio requirements")
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-f",
                "null",
                "-",
            ],
            check=True,
            timeout=120,
            capture_output=True,
        )
        return ClipArtifact(
            index=index,
            sha256=digest,
            size_bytes=size,
            duration_seconds=duration,
            width=width,
            height=height,
            has_audio=audio,
        )
    except (KeyError, StopIteration, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Clip engine returned an invalid video") from exc


def render_clips(source: Path, plan: ClipPlan, attempt: Path) -> list[ClipArtifact]:
    """Copy and recheck a pinned source before the optional engine can open it."""
    destination = attempt / "clips"
    if destination.exists() or destination.is_symlink():
        raise ValueError("Clip attempt already has output")
    with TemporaryDirectory(prefix=".clip-render-", dir=attempt) as tmp:
        staging = Path(tmp)
        snapshot = staging / "source.mp4"
        with snapshot.open("xb") as handle:
            digest, _ = fingerprint(source, MAX_SOURCE_BYTES, handle)
        if digest != plan.source_sha256:
            raise ValueError("The selected source render changed")
        engine_dir = staging / "engine"
        engine_dir.mkdir()
        try:
            result = generate_clips(
                ClipRequest(source=str(snapshot), out_dir=str(engine_dir), **plan.options.model_dump())
            )
        except Exception as exc:
            raise ValueError("Clip engine failed to render media") from exc
        if not 1 <= len(result.clip_files) <= plan.options.num_clips:
            raise ValueError("Clip engine returned an unexpected number of outputs")
        publish = staging / "publish"
        publish.mkdir()
        seen = set()
        artifacts = []
        for index, name in enumerate(result.clip_files, 1):
            supplied = Path(name)
            path = supplied if supplied.is_absolute() else engine_dir / supplied
            resolved = path.resolve()
            if path.is_symlink() or not resolved.is_relative_to(engine_dir) or resolved in seen:
                raise ValueError("Clip engine returned an invalid output path")
            seen.add(resolved)
            artifact = verified_artifact(resolved, index, plan.options)
            resolved.replace(publish / clip_filename(index))
            artifacts.append(artifact)
        publish.rename(destination)
    return artifacts


def discard_clips(attempt: Path, count: int) -> None:
    """Discard the worker's unpublished media after a cancelled attempt."""
    directory = attempt / "clips"
    if not directory.is_symlink() and directory.is_dir():
        for index in range(1, count + 1):
            (directory / clip_filename(index)).unlink(missing_ok=True)
        directory.rmdir()
