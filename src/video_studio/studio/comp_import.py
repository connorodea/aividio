"""Stage private source batches and atomically publish their named originals and optional composition."""

import hashlib
import logging
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from video_studio.config import get_settings
from video_studio.db import (
    Job,
    JobStatus,
    StudioProject,
    StudioProjectSource,
    Tenant,
    Upload,
    UploadStatus,
    session_scope,
    utcnow,
)
from video_studio.graphics.video_stage import MAX_STAGED_VIDEO_BYTES
from video_studio.ingest import UploadRejected, finalize, is_audio, source_path
from video_studio.pipeline import Cancelled
from video_studio.providers.base import ProviderError
from video_studio.quotas import check_upload, check_upload_storage
from video_studio.render import RenderError
from video_studio.storage import job_dir
from video_studio.studio import usage as meter
from video_studio.studio.import_reservation import RESERVATION
from video_studio.studio.import_source import SEALED_SOURCE, source_url
from video_studio.studio.source_composition import (
    FPS,
    CompositionClip,
    CompositionPlan,
    composition_frame_at,
    render_composition,
)
from video_studio.studio.sources import Source, probe
from video_studio.studio.transcript import Transcript
from video_studio.usage import current_usage, lock_tenant, plan_for


@dataclass(frozen=True)
class Media:
    id: UUID
    name: str
    source: Source
    sha256: str
    size: int


def _lock(db, attempt):
    return db.scalar(select(Job).where(Job.id == attempt.id, Job.tenant_id == attempt.tenant_id).with_for_update())


def _active(db, attempt):
    job = _lock(db, attempt)
    if job is None or job.attempts != attempt.attempts or job.status != JobStatus.RUNNING or job.cancel_requested:
        raise Cancelled("Composition import stopped.")
    return job


def _progress(attempt, fraction, stage):
    with session_scope() as db:
        job = _active(db, attempt)
        job.progress, job.stage = fraction, stage


def _fetch(attempt, stage, plan):
    from video_studio.studio.jobs import _get

    sources = {}
    remaining = MAX_STAGED_VIDEO_BYTES
    inputs = attempt.options["_composition"]["inputs"]
    staged = set(attempt.options.get("_composition_staged", []))
    for index, (name, item) in enumerate(inputs.items()):
        _progress(attempt, 0.02 + 0.16 * index / len(inputs), "download")
        if remaining <= 0:
            raise RenderError("Composition sources exceed the local staging limit.")
        raw, verified = stage / "download", stage / item["id"]
        direct = item.get("direct", False)
        cached = item["id"] in staged
        if direct or cached:
            if direct and (str(attempt.source_upload_id) != item["id"] or not attempt.options.get("_direct_sha256")):
                raise RenderError("The composition upload is unavailable.")
            original = source_path(get_settings().data_dir, attempt.tenant_id, UUID(item["id"]))
            if original.stat().st_size > min(plan.max_upload_bytes, remaining):
                raise RenderError("Composition sources exceed the local staging limit.")
            os.link(original, raw)
        else:
            url = source_url(attempt.tenant_id, {SEALED_SOURCE: item["sealed"]})
            try:
                _get(url, raw, min(plan.max_upload_bytes, remaining))
            except httpx.TransportError:
                raise ProviderError("A composition source is temporarily unavailable.", retryable=True) from None
            except Exception:
                raise RenderError("A composition source could not be downloaded.") from None
        audio = is_audio(name)
        if audio:
            info, sha = finalize(raw, verified, plan.max_upload_seconds, audio=True)
        else:
            info, sha = finalize(raw, verified, plan.max_upload_seconds, require_audio=False)
        if item.get("direct") and sha != attempt.options["_direct_sha256"]:
            raise RenderError("The signed upload changed before composition.")
        family = {".flac": "flac", ".wav": "wav", ".mp3": "mp3", ".mkv": "matroska", ".webm": "matroska"}
        if info.container != family.get(Path(name).suffix.lower(), "mov"):
            raise RenderError("A source container does not match its filename.")
        size = verified.stat().st_size
        remaining -= size
        media = Media(UUID(item["id"]), name, probe(verified, info.container), sha, size)
        with session_scope() as db:
            job = _active(db, attempt)
            pins = (job.options or {}).get("_composition_pins", {})
            if name in pins and pins[name] != sha:
                raise RenderError("A composition source changed between attempts.")
            if job.options.get("_direct_artifact") and not direct and not cached:
                tenant = lock_tenant(db, job.tenant_id)
                _store_uploads(db, tenant, [media], status=UploadStatus.PENDING)
                _install_files(get_settings(), job.tenant_id, [media])
                job.options = {
                    **job.options,
                    "_composition_staged": [*job.options.get("_composition_staged", []), item["id"]],
                }
            job.options = {**job.options, "_composition_pins": {**pins, name: sha}}
        sources[name] = media
    return sources


def _budget(db, tenant, duration):
    plan = plan_for(tenant)
    if (
        duration > plan.max_video_seconds * 1000
        or current_usage(db, tenant, utcnow(), include_reserved=True).render_seconds_used + duration / 1000
        > plan.monthly_render_seconds
    ):
        raise RenderError("The composition exceeds this workspace's render allowance.")


def _store_uploads(db, tenant, files, *, master=None, master_ms=None, status=UploadStatus.READY):
    plan = plan_for(tenant)
    held = db.scalar(
        select(func.coalesce(func.sum(Upload.size_bytes), 0)).where(
            Upload.tenant_id == tenant.id,
            Upload.status.in_([UploadStatus.PENDING, UploadStatus.COMPLETING, UploadStatus.READY]),
        )
    )
    if (
        any(not check_upload(plan, media.size).allowed for media in files)
        or not check_upload_storage(plan, held, sum(media.size for media in files)).allowed
    ):
        raise RenderError("The completed import exceeds the workspace storage allowance.")
    for media in files:
        if db.get(Upload, media.id):
            raise RenderError("A reserved source is already in use.")
        db.add(
            Upload(
                id=media.id,
                tenant_id=tenant.id,
                filename=media.name,
                content_type="audio/flac" if media.source.container == "flac" else None,
                size_bytes=media.size,
                received_bytes=media.size,
                sha256=media.sha256,
                container=media.source.container,
                width=media.source.width if media.source.has_video else None,
                height=media.source.height if media.source.has_video else None,
                has_audio=media.source.has_audio,
                duration_ms=master_ms if media is master else media.source.duration_ms,
                status=status,
                completed_at=utcnow(),
            )
        )
    db.flush()


def _install_files(settings, tenant_id, files):
    for media in files:
        dest = source_path(settings.data_dir, tenant_id, media.id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Only this job owns these reserved UUIDs. A previous interrupted commit can leave this link behind.
        dest.unlink(missing_ok=True)
        os.link(media.source.path, dest)


def _publish(attempt, settings, sources, master, rendered, transcript):
    files = [*sources.values(), master]
    with session_scope() as db:
        job = _active(db, attempt)
        tenant = lock_tenant(db, attempt.tenant_id)
        project = db.scalar(
            select(StudioProject)
            .where(
                StudioProject.id == UUID(job.options[RESERVATION]),
                StudioProject.tenant_id == tenant.id,
                StudioProject.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if (
            project is None
            or project.upload_id
            or project.source_job_id
            or project.edl is not None
            or project.transcript is not None
            or db.scalar(
                select(StudioProjectSource.project_id).where(StudioProjectSource.project_id == project.id).limit(1)
            )
        ):
            raise RenderError("The reserved project changed before the composition was ready.")
        _budget(db, tenant, rendered["duration_ms"])
        fresh_files = files
        if job.options.get("_direct_artifact"):
            originals = {media.id: media for media in sources.values()}
            rows = db.scalars(
                select(Upload)
                .where(Upload.tenant_id == job.tenant_id, Upload.id.in_(originals))
                .order_by(Upload.id)
                .with_for_update()
            ).all()
            if len(rows) != len(originals) or any(
                row.status != UploadStatus.PENDING
                or row.deleted_at is not None
                or row.sha256 != originals[row.id].sha256
                for row in rows
            ):
                raise RenderError("A verified composition source is no longer available.")
            for row in rows:
                row.status = UploadStatus.READY
            fresh_files = [master]
        _store_uploads(db, tenant, fresh_files, master=master, master_ms=rendered["duration_ms"])
        for media in sources.values():
            db.add(StudioProjectSource(project_id=project.id, upload_id=media.id, name=media.name))
        project.upload_id, project.duration_ms, project.transcript = (
            master.id,
            rendered["duration_ms"],
            transcript.to_json(),
        )
        media_ms = sum(media.source.duration_ms for media in sources.values())
        charges = [
            meter.charge("renders", 1),
            {"kind": "media_minutes", "unit": "minute", "quantity": meter.minutes(media_ms)},
        ]
        meter.record(db, tenant.id, charges, job.id, project.id)
        job.result = {
            **rendered,
            "project_id": str(project.id),
            "upload_id": str(master.id),
            "media_ms": media_ms,
            "composition_sources": {name: media.source.duration_ms for name, media in sources.items()},
            "composition_name": job.options["_composition"]["name"],
            "charged": charges,
            "sha256": master.sha256,
        }
        job.status, job.progress, job.finished_at, job.stage, job.error = JobStatus.SUCCEEDED, 1, utcnow(), None, None
        db.flush()
        _install_files(settings, tenant.id, fresh_files)
    return JobStatus.SUCCEEDED


def _attach_sources(attempt, settings, stage, sources):
    from fastapi import HTTPException

    from video_studio.studio.existing_sources import available_names, ready_project
    from video_studio.studio.jobs import Context, transcribe_source

    spec = attempt.options["_composition"]
    media_ms = sum(media.source.duration_ms for media in sources.values())
    if media_ms > 240_000:
        raise RenderError("The combined source duration exceeds four minutes.")
    transcripts = {}
    current_stage = "transcribe"

    def set_stage(name):
        nonlocal current_stage
        current_stage = name

    for index, media in enumerate(sources.values()):
        folder = stage / f"speech-{media.id}"
        folder.mkdir()
        ctx = Context(
            attempt,
            settings,
            folder,
            set_stage,
            lambda: False,
            lambda fraction, _: _progress(attempt, fraction, current_stage),
            media.source.duration_ms,
        )
        ctx.options = {**ctx.options, "language": spec["inputs"][media.name]["language"]}
        interval = (0.2 + 0.75 * index / len(sources), 0.2 + 0.75 * (index + 1) / len(sources))
        transcript = (
            transcribe_source(ctx, media.source, folder, interval) if media.source.has_audio else Transcript(())
        )
        transcripts[media.name] = transcript.to_json()
    with session_scope() as db:
        job = _active(db, attempt)
        tenant = lock_tenant(db, attempt.tenant_id)
        try:
            project = ready_project(db, tenant.id, UUID(job.options[RESERVATION]), lock=True)
            original = available_names(db, project, sources, publishing=True)
        except HTTPException:
            raise RenderError("The project or its source names are no longer available.") from None
        _store_uploads(db, tenant, sources.values())
        # Once any named membership exists, the implicit original must also have a membership.
        # project_uploads excludes a rendered master from that fallback.
        if original is not None:
            db.add(StudioProjectSource(project_id=project.id, upload_id=original.asset_id, name=original.name))
        for media in sources.values():
            db.add(StudioProjectSource(project_id=project.id, upload_id=media.id, name=media.name))
        charges = [{"kind": "media_minutes", "unit": "minute", "quantity": meter.minutes(media_ms)}]
        meter.record(db, tenant.id, charges, job.id, project.id)
        project.updated_at = utcnow()
        job.result = {
            "project_id": str(project.id),
            "media_ms": media_ms,
            "source_durations_ms": {name: media.source.duration_ms for name, media in sources.items()},
            "source_asset_ids": {name: str(media.id) for name, media in sources.items()},
            "source_transcripts": transcripts,
            "charged": charges,
        }
        job.status, job.progress, job.finished_at, job.stage, job.error = JobStatus.SUCCEEDED, 1, utcnow(), None, None
        db.flush()
        _install_files(settings, tenant.id, sources.values())
    return JobStatus.SUCCEEDED


def _audible_ranges(graph: CompositionPlan, sources: dict[UUID, Source]) -> list[tuple[int, int]]:
    if any(clip.mute for clip in graph.clips):
        return []
    ranges = []
    source_ms = end = 0
    for clip in graph.clips:
        source = sources[clip.asset_id]
        start = end
        source_ms += source.duration_ms
        end = round(composition_frame_at(source_ms) * 1000 / FPS)
        if source.has_audio:
            if ranges and ranges[-1][1] == start:
                start = ranges.pop()[0]
            ranges.append((start, end))
    return ranges


def _clip_words_to_audio(transcript: Transcript, ranges: list[tuple[int, int]]) -> Transcript:
    # Speech recognition can extend the first or last word into the synthesized silence.
    words = []
    labels = [] if transcript.speaker_labels is not None else None
    for index, word in enumerate(transcript.words):
        start, end = max(
            ((max(start, word.start_ms), min(end, word.end_ms)) for start, end in ranges),
            key=lambda span: span[1] - span[0],
        )
        if start < end:
            words.append(replace(word, start_ms=start, end_ms=end))
            if labels is not None:
                labels.append(transcript.speaker_labels[index])
    return replace(transcript, words=tuple(words), speaker_labels=None if labels is None else tuple(labels))


def _render(attempt, settings, stage):
    from video_studio.studio.jobs import Context, transcribe_source

    spec = attempt.options["_composition"]
    with session_scope() as db:
        _active(db, attempt)
        plan = plan_for(db.get_one(Tenant, attempt.tenant_id))
    sources = _fetch(attempt, stage, plan)
    if spec.get("existing_project"):
        return _attach_sources(attempt, settings, stage, sources)
    graph = CompositionPlan(
        width=spec["width"],
        height=spec["height"],
        clips=tuple(CompositionClip(asset_id=sources[c["media"]].id, mute=c["mute"]) for c in spec["clips"]),
    )
    with session_scope() as db:
        _active(db, attempt)
        _budget(
            db,
            db.get_one(Tenant, attempt.tenant_id),
            sum(sources[c["media"]].source.duration_ms for c in spec["clips"]),
        )
    path = stage / "composition.mp4"
    last = 0.0

    def progress(fraction):
        nonlocal last
        if time.monotonic() - last >= 0.5 or fraction >= 1:
            _progress(attempt, 0.2 + 0.52 * fraction, "compose")
            last = time.monotonic()

    source_by_id = {media.id: media.source for media in sources.values()}
    result = render_composition(
        graph,
        source_by_id,
        path,
        timeout_s=min(3600, settings.render_timeout_s),
        progress=progress,
    )
    with path.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    master = Media(UUID(spec["master_id"]), "composition.mp4", probe(path, "mov"), sha, path.stat().st_size)
    audible = _audible_ranges(graph, source_by_id)
    if not audible:
        transcript = Transcript(())
    else:
        current_stage = "transcribe"

        def set_stage(name):
            nonlocal current_stage
            current_stage = name

        ctx = Context(
            attempt,
            settings,
            stage,
            set_stage,
            lambda: False,
            lambda fraction, _: _progress(attempt, fraction, current_stage),
            plan.max_video_seconds * 1000,
        )
        transcript = transcribe_source(ctx, master.source, stage, (0.75, 0.96))
        if audible != [(0, result["duration_ms"])]:
            transcript = _clip_words_to_audio(transcript, audible)
    return _publish(attempt, settings, sources, master, result, transcript)


def discard_unpublished(db, job, settings, *, scratch=True, terminal=True):
    """Caller holds the job lock. Clean reserved files whose database publication never committed."""
    mixed_terminal = terminal and job.options.get("_direct_artifact")
    try:
        _discard_staged_files(db, job, settings, scratch)
    except OSError:
        if not mixed_terminal:
            raise
        job.options = {**job.options, "_direct_cleanup_pending": utcnow().isoformat()}
        return
    if mixed_terminal:
        from video_studio.direct_upload import release_pending

        release_pending(db, job)


def _discard_staged_files(db, job, settings, scratch):
    spec = job.options["_composition"]
    ids = [UUID(item["id"]) for item in spec["inputs"].values()]
    if "master_id" in spec:
        ids.append(UUID(spec["master_id"]))
    for uid in ids:
        if db.get(Upload, uid) is None:
            dest = source_path(settings.data_dir, job.tenant_id, uid)
            dest.unlink(missing_ok=True)
            if dest.parent.is_dir() and not any(dest.parent.iterdir()):
                dest.parent.rmdir()
    if scratch:
        work = job_dir(settings.data_dir, job.tenant_id, job.id) / "work"
        for directory in work.glob("composition-*"):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)


def run_claimed(attempt, settings, final_attempt):
    if settings.storage_backend != "local":
        return _stop(attempt, settings, "Composition imports require the local media store.", retry=False)
    retry = False
    try:
        work = job_dir(settings.data_dir, attempt.tenant_id, attempt.id) / "work"
        work.mkdir(parents=True, exist_ok=True)
        with session_scope() as db:
            current = _active(db, attempt)
            discard_unpublished(db, current, settings, terminal=False)
        with tempfile.TemporaryDirectory(dir=work, prefix="composition-") as stage:
            return _render(attempt, settings, Path(stage))
    except Cancelled:
        reason = "Composition import stopped."
    except (RenderError, UploadRejected):
        reason = "The composition sources or output could not be verified."
    except (ProviderError, OSError, SQLAlchemyError) as exc:
        retry = not final_attempt and getattr(exc, "retryable", True)
        reason = "The composition import could not complete."
    except Exception as exc:
        logging.getLogger(__name__).error("Composition import failed (%s)", type(exc).__name__)
        reason = "The composition import could not complete."
    return _stop(attempt, settings, reason, retry=retry)


def _stop(attempt, settings, reason, *, retry):
    from video_studio.jobs import RetryableJobError

    with session_scope() as db:
        job = _lock(db, attempt)
        if job is None:
            return JobStatus.FAILED
        if job.attempts != attempt.attempts or job.status != JobStatus.RUNNING:
            return job.status
        if settings.storage_backend == "local":
            discard_unpublished(db, job, settings, terminal=job.cancel_requested or not retry)
        if job.cancel_requested:
            job.status, job.finished_at = JobStatus.CANCELLED, utcnow()
            return job.status
        job.error = reason
        if retry:
            job.status = JobStatus.QUEUED
        else:
            job.status, job.finished_at = JobStatus.FAILED, utcnow()
            return job.status
    raise RetryableJobError(reason)
