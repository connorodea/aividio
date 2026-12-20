"""Compose verified original uploads into a separate editable project.

The Studio endpoint restricts admission to the source project inventory.
Both direct qualification and the generic worker use the same fenced publication.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from video_studio.creator.media import sha256_file
from video_studio.db import (
    TERMINAL,
    Job,
    JobStatus,
    StudioProject,
    StudioProjectSource,
    Tenant,
    Upload,
    UploadStatus,
    utcnow,
)
from video_studio.effects import file_problem
from video_studio.graphics.audio_stage import AudioStageError, _copy_pinned
from video_studio.graphics.video_stage import MAX_STAGED_VIDEO_BYTES
from video_studio.ingest import FAMILY_DEMUXERS, clean_filename, source_path
from video_studio.jobs import STALE_AFTER_S, max_attempts
from video_studio.quotas import check_upload, check_upload_storage
from video_studio.storage import job_dir
from video_studio.studio import usage as meter
from video_studio.studio.editing_workflow import digest
from video_studio.studio.project_media import project_uploads, source_file
from video_studio.studio.source_composition import FPS, MAX_FRAMES, CompositionPlan, render_composition
from video_studio.studio.sources import probe
from video_studio.usage import RESERVED_RENDER_MS, admit, current_usage, plan_for

KIND = "owned_composition"


class CompositionError(ValueError):
    """A safe failure message for this private operator service."""


class CompositionUnavailable(CompositionError):
    """The project or requested source is unavailable."""


class CompositionConflict(CompositionError):
    """Another request already used this idempotency key."""


class CompositionRetry(CompositionError):
    """The current attempt committed a retryable failure."""


class CompositionQuota(CompositionError):
    """The tenant cannot admit another composition."""

    def __init__(self, reason: str, retry_after_s: int):
        super().__init__(reason)
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class Receipt:
    job_id: UUID
    project_id: UUID
    replayed: bool = field(default=False, compare=False)


def _tenant(db: Session, tenant_id: UUID) -> Tenant:
    tenant = db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update(key_share=True))
    if tenant is None:
        raise CompositionError("tenant unavailable")
    return tenant


def _job(db: Session, tenant_id: UUID, job_id: UUID) -> Job:
    job = db.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id, Job.kind == KIND).with_for_update())
    if job is None:
        raise CompositionError("composition unavailable")
    return job


def _project(db: Session, job: Job) -> StudioProject:
    project = db.scalar(
        select(StudioProject)
        .where(
            StudioProject.id == UUID(job.options["project_id"]),
            StudioProject.tenant_id == job.tenant_id,
            StudioProject.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if project is None:
        raise CompositionError("composition project unavailable")
    return project


def _pins(db: Session, tenant_id: UUID, graph: CompositionPlan) -> dict:
    ids = {clip.asset_id for clip in graph.clips}
    if len(ids) > 2:
        raise CompositionError("a private composition accepts at most two distinct videos")
    return source_pins(db, tenant_id, ids)


def source_pins(db: Session, tenant_id: UUID, ids: set[UUID]) -> dict:
    """Lock and validate distinct uploads within the shared staging byte budget."""
    rows = db.scalars(
        select(Upload)
        .where(
            Upload.tenant_id == tenant_id,
            Upload.id.in_(ids),
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
        .order_by(Upload.id)
        .with_for_update()
    ).all()
    if len(rows) != len(ids):
        raise CompositionError("source unavailable")
    pins = {}
    for row in rows:
        if (
            row.container not in FAMILY_DEMUXERS.values()
            or not re.fullmatch(r"[0-9a-f]{64}", row.sha256 or "")
            or row.size_bytes <= 0
            or row.received_bytes != row.size_bytes
            or (row.duration_ms or 0) <= 0
            or not 16 <= (row.width or 0) <= 4096
            or not 16 <= (row.height or 0) <= 4096
            or row.has_audio is None
        ):
            raise CompositionError("source unavailable")
        pins[str(row.id)] = {
            "sha256": row.sha256,
            "size_bytes": row.size_bytes,
            "duration_ms": row.duration_ms,
            "container": row.container,
            "width": row.width,
            "height": row.height,
            "has_audio": row.has_audio,
        }
    if sum(pin["size_bytes"] for pin in pins.values()) > MAX_STAGED_VIDEO_BYTES:
        raise CompositionError("source snapshots exceed the local staging limit")
    return pins


def stage_sources(data_dir, tenant_id, pins, directory, heartbeat):
    sources = {}
    for ref, pin in pins.items():
        heartbeat()
        upload_id = UUID(ref)
        snapshot = directory / ref
        _copy_pinned(source_path(data_dir, tenant_id, upload_id), snapshot, pin["size_bytes"], pin["sha256"])
        source = probe(snapshot, pin["container"])
        if not source.has_video or any(
            getattr(source, key) != pin[key] for key in ("duration_ms", "has_audio", "width", "height")
        ):
            raise CompositionError("source bytes disagree with admitted metadata")
        sources[upload_id] = source
    return sources


def _current(job: Job, number: int) -> None:
    if job.status != JobStatus.RUNNING or job.attempts != number or job.cancel_requested:
        raise CompositionError("composition attempt is no longer current")


def _attempt_master(job: Job, number: int) -> UUID:
    # The persisted job ID and attempt identify the storage path even after transaction rollback.
    return uuid5(job.id, f"master-{number}")


def _discard_attempts(db: Session, job: Job, data_dir: Path, through: int) -> None:
    root = job_dir(data_dir, job.tenant_id, job.id)
    for number in range(1, through + 1):
        master_id = _attempt_master(job, number)
        path = source_path(data_dir, job.tenant_id, master_id)
        if path.parent.exists() and db.get(Upload, master_id) is None:
            path.unlink(missing_ok=True)
            if not any(path.parent.iterdir()):
                path.parent.rmdir()
        for work in root.glob(f"attempt-{number}-*"):
            if work.is_dir() and not work.is_symlink():
                shutil.rmtree(work)


def discard_unpublished(db: Session, job: Job, data_dir: Path) -> None:
    """Retire only this locked job's uncommitted output and release its source reservations."""
    if job.kind != KIND or job.status == JobStatus.SUCCEEDED:
        return
    try:
        _discard_attempts(db, job, data_dir, job.attempts)
    except OSError:
        logging.getLogger(__name__).warning("Will retry composition file cleanup for %s", job.id, exc_info=True)
        job.options = {**job.options, "_cleanup_pending": True}
    else:
        if "_cleanup_pending" in job.options:
            job.options = {k: v for k, v in job.options.items() if k != "_cleanup_pending"}
    project = db.scalar(
        select(StudioProject)
        .where(
            StudioProject.id == UUID(job.options["project_id"]),
            StudioProject.tenant_id == job.tenant_id,
            StudioProject.upload_id.is_(None),
            StudioProject.source_job_id.is_(None),
        )
        .with_for_update()
    )
    if project is not None:
        project.deleted_at = project.deleted_at or utcnow()
        db.execute(
            delete(StudioProjectSource).where(
                StudioProjectSource.project_id == project.id, StudioProjectSource.pending_job_id == job.id
            )
        )


class OwnedCompositions:
    def __init__(self, sessions: sessionmaker[Session], data_dir: Path):
        self.sessions = sessions
        self.data_dir = data_dir.resolve()
        with sessions() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise CompositionError("qualification requires PostgreSQL row locks")

    def admit(
        self,
        tenant_id: UUID,
        name: str,
        graph: CompositionPlan,
        idempotency_key: str | None = None,
        *,
        source_project_id: UUID | None = None,
        session: Session | None = None,
    ) -> Receipt:
        """The owner of a supplied request session commits admission before dispatch."""
        name = name.strip()
        if not 1 <= len(name) <= 200 or (idempotency_key is not None and not 1 <= len(idempotency_key) <= 128):
            raise CompositionError("invalid project name or idempotency key")
        plan_json = graph.model_dump(mode="json")
        request = {"name": name, "graph": plan_json}
        if source_project_id is not None:
            request["source_project_id"] = str(source_project_id)
        request_digest = digest(request)
        with self.sessions.begin() if session is None else nullcontext(session) as db:
            tenant = _tenant(db, tenant_id)
            if idempotency_key is not None:
                prior = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
                if prior is not None:
                    if prior.kind != KIND or (prior.options or {}).get("_request_digest") != request_digest:
                        raise CompositionConflict("idempotency key already used for a different request")
                    return Receipt(prior.id, UUID(prior.options["project_id"]), replayed=True)
            source_names = {}
            if source_project_id is not None:
                project = db.scalar(
                    select(StudioProject)
                    .where(
                        StudioProject.id == source_project_id,
                        StudioProject.tenant_id == tenant_id,
                        StudioProject.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
                if project is None:
                    raise CompositionUnavailable("source project unavailable")
                wanted = {clip.asset_id for clip in graph.clips}
                rows = db.execute(
                    project_uploads(tenant_id).where(StudioProject.id == project.id, Upload.id.in_(wanted))
                )
                source_names = {row.asset_id: source_file(row).name for row in rows}
                if source_names.keys() != wanted:
                    raise CompositionUnavailable("project source unavailable")
            pins = _pins(db, tenant_id, graph)
            duration_ms = sum(pins[str(clip.asset_id)]["duration_ms"] for clip in graph.clips)
            seconds = duration_ms / 1000
            plan = plan_for(tenant)
            if seconds > min(plan.max_video_seconds, MAX_FRAMES / FPS):
                raise CompositionError("composition duration exceeds the limit")
            decision = admit(db, tenant_id, utcnow(), requested_ms=duration_ms)
            if not decision.allowed:
                raise CompositionQuota(decision.reason or "job quota exceeded", decision.retry_after_s or 60)
            receipt = Receipt(uuid4(), uuid4())
            db.add(StudioProject(id=receipt.project_id, tenant_id=tenant_id, name=name))
            db.add(
                Job(
                    id=receipt.job_id,
                    tenant_id=tenant_id,
                    kind=KIND,
                    topic=name,
                    idempotency_key=idempotency_key,
                    options={
                        "project_id": str(receipt.project_id),
                        "_request_digest": request_digest,
                        RESERVED_RENDER_MS: duration_ms,
                        "_graph": plan_json,
                        **({"source_project_id": str(source_project_id)} if source_project_id else {}),
                        "_source_pins": pins,
                    },
                )
            )
            db.flush()
            names = set()
            for ref in pins:
                upload = db.get_one(Upload, UUID(ref))
                display_name = source_names.get(upload.id) or clean_filename(upload.filename)
                if display_name in names:
                    raise CompositionError("source filenames conflict in this project")
                names.add(display_name)
                db.add(
                    StudioProjectSource(
                        project_id=receipt.project_id,
                        upload_id=upload.id,
                        name=display_name,
                        pending_job_id=receipt.job_id,
                    )
                )
        return receipt

    def cancel(self, tenant_id: UUID, job_id: UUID) -> JobStatus:
        with self.sessions.begin() as db:
            job = _job(db, tenant_id, job_id)
            if job.status not in TERMINAL:
                job.cancel_requested, job.status, job.finished_at = True, JobStatus.CANCELLED, utcnow()
                discard_unpublished(db, job, self.data_dir)
            return job.status

    def _claim(self, tenant_id: UUID, job_id: UUID) -> tuple[int, dict] | None:
        with self.sessions.begin() as db:
            job = _job(db, tenant_id, job_id)
            now = utcnow()
            if job.status == JobStatus.SUCCEEDED:
                return None
            if job.status in TERMINAL:
                raise CompositionError("composition has stopped")
            if job.cancel_requested:
                job.status, job.finished_at = JobStatus.CANCELLED, now
                reason = "composition has stopped"
            elif (
                job.status == JobStatus.RUNNING
                and job.heartbeat_at
                and now - job.heartbeat_at < timedelta(seconds=STALE_AFTER_S)
            ):
                raise CompositionError("composition already has an active attempt")
            elif job.attempts < max_attempts():
                job.attempts += 1
                job.status, job.started_at, job.heartbeat_at = JobStatus.RUNNING, job.started_at or now, now
                job.error, job.progress = None, 0
                return job.attempts, job.options
            else:
                reason = "composition attempt limit reached"
                job.status, job.error, job.finished_at = JobStatus.FAILED, reason, now
            discard_unpublished(db, job, self.data_dir)
        raise CompositionError(reason)

    def run(self, tenant_id: UUID, job_id: UUID, *, timeout_s: int = 900) -> dict:
        """Claim and execute, or verify and return an already-published result on redelivery."""
        if type(timeout_s) is not int or not 1 <= timeout_s <= 3600:
            raise CompositionError("render timeout must be between 1 and 3600 seconds")
        claim = self._claim(tenant_id, job_id)
        if claim is None:
            return self.verify(tenant_id, job_id)
        number, options = claim
        return self.run_claimed(tenant_id, job_id, number, options, timeout_s=timeout_s)

    def run_claimed(self, tenant_id, job_id, number, options, *, timeout_s=900, final_attempt=False):
        """Render the attempt already claimed by the caller."""
        next_update = 0.0

        def heartbeat(fraction: float, *, force: bool = False) -> None:
            nonlocal next_update
            if force or time.monotonic() >= next_update:
                with self.sessions.begin() as db:
                    job = _job(db, tenant_id, job_id)
                    _current(job, number)
                    job.heartbeat_at, job.progress = utcnow(), min(fraction, 0.99)
                next_update = time.monotonic() + 1

        try:
            graph = CompositionPlan.model_validate(options["_graph"])
            with self.sessions.begin() as db:
                job = _job(db, tenant_id, job_id)
                _current(job, number)
                _discard_attempts(db, job, self.data_dir, number - 1)
                if _pins(db, tenant_id, graph) != options["_source_pins"]:
                    raise CompositionError("source changed since admission")
                root = job_dir(self.data_dir, tenant_id, job_id)
                root.mkdir(parents=True, exist_ok=True)
                scratch = tempfile.TemporaryDirectory(prefix=f"attempt-{number}-", dir=root)
            with scratch as work:
                directory = Path(work)
                sources = stage_sources(
                    self.data_dir, tenant_id, options["_source_pins"], directory, lambda: heartbeat(0, force=True)
                )
                candidate = directory / "master.mp4"
                summary = render_composition(graph, sources, candidate, timeout_s=timeout_s, progress=heartbeat)
                sha = sha256_file(candidate)
                candidate.chmod(0o400)
                return self._publish(tenant_id, job_id, number, graph, candidate, summary, sha)
        except Exception as exc:
            retryable = isinstance(exc, (OSError, SQLAlchemyError))
            retry_committed = False
            safe = "source unavailable" if isinstance(exc, AudioStageError) else "composition execution failed"
            with self.sessions.begin() as db:
                job = _job(db, tenant_id, job_id)
                if job.status == JobStatus.RUNNING and job.attempts == number:
                    if job.cancel_requested:
                        job.status, job.finished_at = JobStatus.CANCELLED, utcnow()
                    elif retryable and not final_attempt and number < max_attempts():
                        job.status, job.error = JobStatus.QUEUED, safe
                        retry_committed = True
                    else:
                        job.status, job.error, job.finished_at = JobStatus.FAILED, safe, utcnow()
                    job.detail = None
                    if job.status in TERMINAL:
                        discard_unpublished(db, job, self.data_dir)
            if retry_committed:
                raise CompositionRetry(safe) from exc
            if isinstance(exc, CompositionError):
                raise
            raise CompositionError(safe) from exc

    def _publish(self, tenant_id, job_id, number, graph, candidate, summary, sha) -> dict:
        with self.sessions.begin() as db:
            job = _job(db, tenant_id, job_id)
            _current(job, number)
            tenant = _tenant(db, tenant_id)
            project = _project(db, job)
            if project.upload_id or project.source_job_id or _pins(db, tenant_id, graph) != job.options["_source_pins"]:
                raise CompositionError("project or source changed before publication")
            plan = plan_for(tenant)
            size = summary["size_bytes"]
            held = (
                db.scalar(
                    select(func.sum(Upload.size_bytes)).where(
                        Upload.tenant_id == tenant_id,
                        Upload.status.in_((UploadStatus.PENDING, UploadStatus.COMPLETING, UploadStatus.READY)),
                    )
                )
                or 0
            )
            if not check_upload(plan, size).allowed or not check_upload_storage(plan, held, size).allowed:
                raise CompositionError("master exceeds upload storage quota")
            seconds = summary["duration_ms"] / 1000
            if (
                seconds > plan.max_video_seconds
                or current_usage(
                    db, tenant, utcnow(), include_reserved=True, exclude_reservation=job.id
                ).render_seconds_used
                + seconds
                > plan.monthly_render_seconds
            ):
                raise CompositionError("master exceeds render quota")
            # A new immutable address for every winning attempt. The DB is the single publication pointer.
            artifact_id = _attempt_master(job, number)
            dest = source_path(self.data_dir, tenant_id, artifact_id)
            db.add(
                Upload(
                    id=artifact_id,
                    tenant_id=tenant_id,
                    filename="composition.mp4",
                    content_type="video/mp4",
                    status=UploadStatus.READY,
                    completed_at=utcnow(),
                    size_bytes=size,
                    received_bytes=size,
                    sha256=sha,
                    container="mov",
                    duration_ms=summary["duration_ms"],
                    width=summary["width"],
                    height=summary["height"],
                    has_audio=True,
                )
            )
            db.flush()
            project.upload_id, project.duration_ms = artifact_id, summary["duration_ms"]
            retained = db.scalars(
                update(StudioProjectSource)
                .where(StudioProjectSource.project_id == project.id, StudioProjectSource.pending_job_id == job.id)
                .values(pending_job_id=None)
                .returning(StudioProjectSource.upload_id)
            ).all()
            if set(retained) != {clip.asset_id for clip in graph.clips}:
                raise CompositionError("reserved project sources changed before publication")
            result = {
                **summary,
                "project_id": str(project.id),
                "composition_id": str(project.id),
                "master_upload_id": str(artifact_id),
                "sha256": sha,
                "graph": graph.model_dump(mode="json"),
            }
            meter.record(
                db,
                tenant_id,
                [meter.charge("renders", 1), meter.charge("media_minutes", meter.minutes(summary["duration_ms"]))],
                job.id,
                project.id,
            )
            job.result, job.status, job.progress, job.finished_at = result, JobStatus.SUCCEEDED, 1, utcnow()
            job.detail = None
            db.flush()
            dest.parent.mkdir(parents=True, exist_ok=False)
            try:
                os.link(candidate, dest)
            except OSError:
                dest.parent.rmdir()
                raise
            # A crash after commit must not strand pinned input copies.
            shutil.rmtree(candidate.parent)
            return result

    def verify(self, tenant_id: UUID, job_id: UUID) -> dict:
        with self.sessions.begin() as db:
            job = _job(db, tenant_id, job_id)
            if job.status != JobStatus.SUCCEEDED:
                raise CompositionError("composition has no published master")
            project = _project(db, job)
            result = job.result
            master = db.get(Upload, project.upload_id) if project.upload_id else None
            if (
                master is None
                or master.tenant_id != tenant_id
                or master.status != UploadStatus.READY
                or master.deleted_at
                or str(master.id) != result["master_upload_id"]
                or master.sha256 != result["sha256"]
                or master.size_bytes != result["size_bytes"]
                or master.received_bytes != master.size_bytes
                or (project.duration_ms, master.duration_ms) != (result["duration_ms"], result["duration_ms"])
                or (master.width, master.height, master.has_audio) != (result["width"], result["height"], True)
                or result["project_id"] != str(project.id)
                or result["composition_id"] != str(project.id)
                or job.options["_graph"] != result["graph"]
            ):
                raise CompositionError("published master unavailable")
            path = source_path(self.data_dir, tenant_id, master.id)
        if path.is_symlink() or file_problem(path, result["sha256"], result["size_bytes"]):
            raise CompositionError("published master bytes changed")
        return result
