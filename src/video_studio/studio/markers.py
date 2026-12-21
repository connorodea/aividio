"""Authored point markers pinned to the project's original master clock."""

import hashlib
import secrets
from bisect import bisect_left
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from video_studio.db import Job, JobStatus, StudioProject, Upload, UploadStatus
from video_studio.edit_ops import Edl
from video_studio.studio.sources import OUTPUT_NAMES

Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Marker(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    source_ms: int = Field(ge=0, strict=True)
    label: str = Field(min_length=1, max_length=512)

    @field_validator("label")
    @classmethod
    def visible_line(cls, label: str) -> str:
        if not label.strip() or not label.isprintable():
            raise ValueError("a marker label must be one line of printable text")
        return label


class MarkerSet(BaseModel):
    revision: Revision
    markers: list[Marker]


class ReplaceMarkers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision
    markers: list[Marker] = Field(max_length=256)

    @field_validator("markers")
    @classmethod
    def unique_ids(cls, markers: list[Marker]) -> list[Marker]:
        if len({m.id for m in markers}) != len(markers):
            raise ValueError("marker IDs must be unique within a project")
        return sorted(markers, key=lambda m: m.source_ms)


def _duration(db: Session, project: StudioProject) -> int:
    duration = None
    if project.upload_id:
        duration = db.scalar(
            select(Upload.duration_ms).where(
                Upload.id == project.upload_id,
                Upload.tenant_id == project.tenant_id,
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
            )
        )
    elif project.source_job_id:
        job = db.scalar(
            select(Job).where(
                Job.id == project.source_job_id,
                Job.tenant_id == project.tenant_id,
                Job.status == JobStatus.SUCCEEDED,
                Job.purged_at.is_(None),
            )
        )
        if job and job.result:
            if job.kind in {"video", "studio_animate"} or (
                job.kind in {"studio_render", "studio_revoice", "studio_cleanup"}
                and job.result.get("file") in OUTPUT_NAMES
            ):
                duration = job.result.get("duration_ms", project.duration_ms)
    if type(duration) is not int or duration <= 0:
        raise HTTPException(409, "markers require a ready project master with a known duration")
    return duration


def _stored(project: StudioProject) -> MarkerSet:
    if project.editorial_markers is None:
        initial = hashlib.sha256(b"studio:markers:" + project.id.bytes).hexdigest()
        return MarkerSet(revision=initial, markers=[])
    return MarkerSet.model_validate(project.editorial_markers)


def read(db: Session, project: StudioProject) -> MarkerSet:
    _duration(db, project)
    return _stored(project)


def replace(db: Session, project: StudioProject, body: ReplaceMarkers) -> MarkerSet:
    """The caller holds the project row lock until commit."""
    duration = _duration(db, project)
    if any(marker.source_ms >= duration for marker in body.markers):
        raise HTTPException(422, "each marker must occur before the end of the master")
    current = _stored(project)
    if body.markers == current.markers:
        return current
    if body.expected_revision != current.revision:
        raise HTTPException(409, "marker revision changed; read the current markers before editing")
    changed = MarkerSet(revision=secrets.token_hex(32), markers=body.markers)
    # A metadata-only edit does not invalidate a published render of this cut.
    db.execute(
        update(StudioProject)
        .where(StudioProject.id == project.id, StudioProject.tenant_id == project.tenant_id)
        .values(editorial_markers=changed.model_dump(mode="json"), updated_at=StudioProject.updated_at)
    )
    return changed


def output_markers(project: StudioProject) -> list[tuple[int, str]]:
    """Project source-anchored markers onto each kept occurrence, in playback order."""
    if not project.editorial_markers:
        return []
    points = [(m["source_ms"], m["label"]) for m in project.editorial_markers["markers"]]
    if not project.edl or not points:
        return points
    starts = [ms for ms, _ in points]
    projected = []
    for segment in Edl.from_json(project.edl).segments:
        first = bisect_left(starts, segment.src_start_ms)
        end = bisect_left(starts, segment.src_end_ms, lo=first)
        for ms, label in points[first:end]:
            projected.append((segment.out_start_ms + ms - segment.src_start_ms, label))
    return projected
