"""Render saved design revisions on the existing fenced Studio worker."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from video_studio.db import Job, JobStatus, Tenant, session_scope, utcnow
from video_studio.graphics.audio_stage import AudioStageError, AudioUploadUnavailable, motion_audio_sources
from video_studio.graphics.creative_design import MAX_VALUES_BYTES, DesignReference, DesignValues
from video_studio.graphics.creative_files import read_bounded_file
from video_studio.graphics.creative_spec import CreativeSpec, Identifier, compile_scene, image_refs
from video_studio.graphics.motion_audio import MAX_AUDIO_TRACKS, AudioCue, Frame
from video_studio.graphics.motion_worker import render_creative_motion
from video_studio.graphics.render import GraphicsRenderError, render_scene
from video_studio.objectstore import from_settings, object_key
from video_studio.pipeline import Cancelled
from video_studio.raster_asset import MAX_IMAGE_SOURCE_BYTES
from video_studio.render import RenderError
from video_studio.storage import DOWNLOADABLE, job_dir
from video_studio.studio import usage as meter
from video_studio.usage import CREATIVE_RENDER_KIND, RESERVED_RENDER_MS, plan_for

if TYPE_CHECKING:
    from video_studio.studio.jobs import Context

MAX_RENDER_REQUEST_BYTES = MAX_VALUES_BYTES + 8 * 1024
RenderFormat = Literal["png", "jpeg", "mp4"]
OUTPUTS = {"png": "output.png", "jpeg": "output.jpg", "mp4": "output.mp4"}


class RenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    library_id: Identifier
    reference: DesignReference
    values: DesignValues = Field(default_factory=DesignValues)
    format: RenderFormat
    frame: Frame | None = None
    transparent: Annotated[bool, Field(strict=True)] = False
    audio: tuple[AudioCue, ...] = Field(default=(), max_length=MAX_AUDIO_TRACKS)

    @model_validator(mode="after")
    def _check_options(self) -> RenderRequest:
        if self.format == "mp4" and self.frame is not None:
            raise ValueError("video renders use the complete composition")
        if self.transparent and self.format != "png":
            raise ValueError("only PNG supports transparency")
        if self.audio and self.format != "mp4":
            raise ValueError("only MP4 supports audio cues")
        return self


@dataclass(frozen=True)
class RenderInputs:
    composition: CreativeSpec
    text: dict[str, str]
    images: dict[str, Path]
    duration_ms: int

    @property
    def reservation_ms(self) -> int:
        return max(1, self.duration_ms)


def _inputs(db: Session, tenant_id: UUID, request: RenderRequest) -> RenderInputs:
    from video_studio.creative_element_api import ResolveRequest, _get_revision, _verify_assets, bind_element

    ref = request.reference
    element = _get_revision(db, tenant_id, request.library_id, ref.design_id, ref.revision)
    resolved = bind_element(element, ResolveRequest(sha256=ref.sha256, values=request.values))
    composition = resolved.composition
    if request.frame is not None and request.frame >= composition.frame_count:
        raise HTTPException(422, "frame is outside the composition")
    duration_ms = 0
    if request.format == "mp4":
        if min(composition.width, composition.height) < 240 or composition.fps < 12:
            raise HTTPException(422, "MP4 requires at least 240x240 pixels and 12 fps")
        duration_ms = round(composition.frame_count * 1000 / composition.fps)
        validate_audio(db, tenant_id, request.audio, composition)
    pins = image_refs(composition)
    images = _verify_assets(tenant_id, resolved.assets, pins, pins)
    return RenderInputs(composition, resolved.text, images, duration_ms)


def validate_audio(
    db: Session,
    tenant_id: UUID,
    cues: tuple[AudioCue, ...],
    composition: CreativeSpec,
    *,
    lock: bool = False,
) -> None:
    try:
        _, uploads = motion_audio_sources(db, tenant_id, cues, lock=lock)
    except AudioUploadUnavailable:
        raise HTTPException(404, "audio upload not found") from None
    except AudioStageError:
        raise HTTPException(422, "invalid pinned audio inputs") from None
    for cue in cues:
        length = round(cue.end_frame * 1000 / composition.fps) - round(cue.start_frame * 1000 / composition.fps)
        if cue.end_frame > composition.frame_count or length > uploads[UUID(cue.asset_id)].duration_ms:
            raise HTTPException(422, "audio cue exceeds the composition or upload duration")


def validate_input(db: Session, tenant_id: UUID, request: RenderRequest) -> RenderInputs:
    inputs = _inputs(db, tenant_id, request)
    plan = plan_for(db.get_one(Tenant, tenant_id))
    if inputs.duration_ms > plan.max_video_seconds * 1000:
        raise HTTPException(422, "render exceeds the workspace duration limit")
    return inputs


def _render(ctx: Context, request: RenderRequest, output: Path) -> RenderInputs:
    store = from_settings(ctx.settings) if ctx.settings.storage_backend == "s3" else None
    with session_scope() as db:
        try:
            inputs = _inputs(db, ctx.job.tenant_id, request)
            images = {
                asset_id: read_bounded_file(path, MAX_IMAGE_SOURCE_BYTES, "creative image")
                for asset_id, path in inputs.images.items()
            }
            if inputs.duration_ms > ctx.max_output_ms or inputs.reservation_ms != ctx.options[RESERVED_RENDER_MS]:
                raise RenderError("render no longer fits the reserved duration")
            ctx.stage("render", 0.1, "rendering saved design")
            if request.format == "mp4":
                render_creative_motion(
                    db,
                    ctx.job.tenant_id,
                    ctx.settings.data_dir,
                    output,
                    inputs.composition,
                    request.audio,
                    variables=inputs.text,
                    resolved_images=images,
                    object_store=store,
                    timeout_s=ctx.timeout,
                )
            else:
                scene = compile_scene(
                    inputs.composition,
                    inputs.text,
                    still_frame=request.frame or 0,
                    resolved_images=images,
                    transparent=request.transparent,
                )
                render_scene(scene, output, timeout_s=ctx.timeout)
        except (HTTPException, ValueError, GraphicsRenderError):
            raise RenderError("creative render inputs or output could not be verified") from None
    return inputs


def run(ctx: Context) -> dict:
    """Publish the file and its usage while the job row still belongs to this attempt."""
    ctx.stage("validate", 0.02, "checking saved design and assets")
    options = {key: value for key, value in ctx.options.items() if key != RESERVED_RENDER_MS}
    request = RenderRequest.model_validate(options)
    file_name = OUTPUTS[request.format]
    output = ctx.dir / file_name
    inputs = _render(ctx, request, output)
    ctx.stage("publish", 0.95, "saving verified output")
    with output.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    charges = [meter.charge("renders", 1)]
    result = {
        "kind": CREATIVE_RENDER_KIND,
        "design": request.reference.model_dump(mode="json"),
        "library_id": request.library_id,
        "file": file_name,
        "sha256": digest,
        "width": inputs.composition.width,
        "height": inputs.composition.height,
        "duration_ms": inputs.duration_ms,
        "quota_duration_ms": inputs.reservation_ms,
        "size_bytes": output.stat().st_size,
        "charged": charges,
    }
    try:
        with session_scope() as db:
            job = db.scalar(
                select(Job).where(Job.id == ctx.job.id, Job.tenant_id == ctx.job.tenant_id).with_for_update()
            )
            if (
                job is None
                or job.status != JobStatus.RUNNING
                or job.attempts != ctx.job.attempts
                or job.cancel_requested
            ):
                raise Cancelled("publish")
            destination = job_dir(ctx.settings.data_dir, job.tenant_id, job.id) / file_name
            if ctx.settings.storage_backend == "s3":
                try:
                    from_settings(ctx.settings).put_file(
                        object_key(job.tenant_id, job.id, file_name), output, DOWNLOADABLE[file_name]
                    )
                except Exception as exc:
                    raise OSError("creative render storage is unavailable") from exc
            output.replace(destination)
            meter.record(db, job.tenant_id, charges, job.id, None)
            job.status, job.result, job.finished_at = JobStatus.SUCCEEDED, result, utcnow()
            job.progress, job.stage, job.detail, job.error = 1.0, None, "done", None
    except SQLAlchemyError as exc:
        raise OSError("creative render could not be committed") from exc
    return result
