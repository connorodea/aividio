"""Magic Clips API (S11 & VS-07-003): discover and render vertical captioned Shorts from a long video.

POST /v1/clips/suggest   {srt | segments, min_seconds 15-300, max_seconds 15-300, count 1-20}
POST /v1/clips           {upload_id, count, min_seconds, max_seconds, srt | segments, caption_style, language, name}
GET  /v1/clips           [?upload_id=&batch_id=&limit=]  -> clips sorted by score descending
GET  /v1/clips/{batch_id}                                -> Magic Clips batch + child jobs sorted by score descending
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from video_studio.api import DbSession, TenantId, _enqueue_all, _require_storage, _unprocessable
from video_studio.caption_styles import STYLES as CAPTION_STYLES
from video_studio.clips import MAX_CLIP_S, MIN_CLIP_S, Segment, check_bounds, find_clips, parse_srt
from video_studio.config import get_settings
from video_studio.db import Batch, Job, JobStatus, Upload, UploadStatus, utcnow
from video_studio.ingest import source_path, upload_kind
from video_studio.magic_clips import (
    MAX_CLIP_COUNT,
    AudioTranscriber,
    MagicClipsError,
    MagicClipsNotFoundError,
    MagicClipsQuotaExceededError,
    MagicClipsValidationError,
    _check_source_and_concurrency,
    _hook_preview,
    check_magic_clips_quota,
    clip_render_seconds,
    plan_magic_clips_batch,
    resolve_tenant_magic_clips_batch,
    serialize_cues,
)
from video_studio.observability import audit
from video_studio.spend import require_spend_capacity
from video_studio.usage import (
    MAGIC_CLIP_KIND,
    QUEUE_DEPTH_PER_SLOT,
    RESERVED_RENDER_MS,
    current_usage,
    lock_tenant,
    plan_for,
)

router = APIRouter()

_MAX_SRT_CHARS = 2_000_000
_MAX_SEGMENTS = 20_000
MAGIC_CLIPS_TEMPLATE = "magic_clips"


def _get_transcriber() -> AudioTranscriber | None:
    """Hook returning an optional custom transcriber (None uses WhisperAudioTranscriber)."""
    return None


class SegmentIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(max_length=5000)


class ClipSuggest(BaseModel):
    srt: str | None = Field(default=None, max_length=_MAX_SRT_CHARS)
    segments: list[SegmentIn] | None = Field(default=None, max_length=_MAX_SEGMENTS)
    min_seconds: int = Field(default=20, ge=MIN_CLIP_S, le=MAX_CLIP_S)
    max_seconds: int = Field(default=60, ge=MIN_CLIP_S, le=MAX_CLIP_S)
    count: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def _one_source(self) -> ClipSuggest:
        if (self.srt is None) == (self.segments is None):
            raise ValueError("send exactly one of srt or segments")
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds is above max_seconds")
        return self


class ViralityOut(BaseModel):
    total: int
    shareability: int
    hook_strength: int
    story_quality: int
    emotional_impact: int


class ClipOut(BaseModel):
    start_ms: int
    end_ms: int
    title: str
    text: str
    score: float
    reasons: list[str]
    virality: ViralityOut


class ClipSuggestOut(BaseModel):
    clips: list[ClipOut]


class MagicClipsCreate(BaseModel):
    upload_id: uuid.UUID
    count: int = Field(default=5, ge=1, le=MAX_CLIP_COUNT)
    min_seconds: int = Field(default=15, ge=MIN_CLIP_S, le=MAX_CLIP_S)
    max_seconds: int = Field(default=60, ge=MIN_CLIP_S, le=MAX_CLIP_S)
    srt: str | None = Field(default=None, max_length=_MAX_SRT_CHARS)
    segments: list[SegmentIn] | None = Field(default=None, max_length=_MAX_SEGMENTS)
    caption_style: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=16)
    name: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _validate_fields(self) -> MagicClipsCreate:
        if self.srt is not None and self.segments is not None:
            raise ValueError("send at most one of srt or segments")
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds is above max_seconds")
        from video_studio.caption_styles import is_known_style

        if self.caption_style is not None and not is_known_style(self.caption_style):
            raise ValueError(f"unknown caption_style {self.caption_style!r}; valid ids: {', '.join(CAPTION_STYLES)}")
        if self.name is not None:
            if "\x00" in self.name:
                raise ValueError("name must not contain NUL bytes")
            cleaned = self.name.strip()
            if not cleaned:
                raise ValueError("name must not be blank")
            self.name = cleaned
        return self


class MagicClipJobOut(BaseModel):
    job_id: uuid.UUID
    batch_id: uuid.UUID | None
    upload_id: uuid.UUID | None
    clip_index: int
    status: JobStatus
    progress: float
    stage: str | None
    error: str | None
    start_ms: int
    end_ms: int
    duration_ms: int
    render_seconds: int
    score: float
    reasons: list[str]
    title: str
    virality: ViralityOut
    hook_preview: str
    transcript_text: str
    caption_style: str | None
    created_at: datetime
    finished_at: datetime | None
    result: dict | None


class MagicClipsBatchOut(BaseModel):
    batch_id: uuid.UUID
    upload_id: uuid.UUID | None
    name: str
    source_duration_ms: int
    planned_render_seconds: int
    clip_count: int
    counts: dict[str, int]
    progress: float
    created_at: datetime
    clips: list[MagicClipJobOut]


class MagicClipsListOut(BaseModel):
    clips: list[MagicClipJobOut]
    total: int


def _quota_http_error(exc: MagicClipsQuotaExceededError) -> HTTPException:
    headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s is not None else None
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, exc.reason, headers=headers)


def _clip_job_out(job: Job) -> MagicClipJobOut:
    spec = (job.options or {}).get("magic_clip") or {}
    res = job.result if isinstance(job.result, dict) else None
    vir_raw = (res or {}).get("virality") or spec.get("virality") or {}
    virality = ViralityOut(
        total=int(vir_raw.get("total", 0)),
        shareability=int(vir_raw.get("shareability", 0)),
        hook_strength=int(vir_raw.get("hook_strength", 0)),
        story_quality=int(vir_raw.get("story_quality", 0)),
        emotional_impact=int(vir_raw.get("emotional_impact", 0)),
    )
    start_ms = int(spec.get("start_ms", (res or {}).get("start_ms", 0)))
    end_ms = int(spec.get("end_ms", (res or {}).get("end_ms", start_ms)))
    duration_ms = int((res or {}).get("duration_ms") or spec.get("duration_ms") or max(0, end_ms - start_ms))
    render_seconds = int(
        (res or {}).get("render_seconds") or spec.get("render_seconds") or clip_render_seconds(duration_ms)
    )
    score = float(spec.get("score", (res or {}).get("score", 0.0)))
    reasons = [str(r) for r in (spec.get("reasons") or (res or {}).get("reasons") or [])]
    title = str(spec.get("title") or (res or {}).get("title") or job.topic)
    transcript_text = str(spec.get("transcript_text") or (res or {}).get("transcript_text") or "")
    hook_preview = str(spec.get("hook_preview") or (res or {}).get("hook_preview") or _hook_preview(transcript_text))
    return MagicClipJobOut(
        job_id=job.id,
        batch_id=job.batch_id,
        upload_id=job.source_upload_id,
        clip_index=int(spec.get("clip_index", (res or {}).get("clip_index", 1))),
        status=job.status,
        progress=float(job.progress or 0.0),
        stage=job.stage,
        error=job.error,
        start_ms=start_ms,
        end_ms=end_ms,
        duration_ms=duration_ms,
        render_seconds=render_seconds,
        score=round(score, 6),
        reasons=reasons,
        title=title,
        virality=virality,
        hook_preview=hook_preview,
        transcript_text=transcript_text,
        caption_style=spec.get("caption_style"),
        created_at=job.created_at,
        finished_at=job.finished_at,
        result=res,
    )


def _sort_clip_jobs(items: list[MagicClipJobOut]) -> list[MagicClipJobOut]:
    return sorted(items, key=lambda c: (-c.score, c.start_ms, str(c.job_id)))


def _batch_out(batch: Batch, jobs: list[Job], *, source_duration_ms: int | None = None) -> MagicClipsBatchOut:
    clips_out = _sort_clip_jobs([_clip_job_out(j) for j in jobs])
    counts = {s.value: sum(j.status == s for j in jobs) for s in JobStatus}
    progress = sum(float(j.progress or 0.0) for j in jobs) / len(jobs) if jobs else 0.0
    upload_id = next((j.source_upload_id for j in jobs if j.source_upload_id is not None), None)
    if source_duration_ms is None:
        source_duration_ms = next(
            (
                int(((j.options or {}).get("magic_clip") or {}).get("source_duration_ms", 0))
                for j in jobs
                if ((j.options or {}).get("magic_clip") or {}).get("source_duration_ms")
            ),
            0,
        )
    planned_render_seconds = sum(c.render_seconds for c in clips_out)
    return MagicClipsBatchOut(
        batch_id=batch.id,
        upload_id=upload_id,
        name=batch.name,
        source_duration_ms=source_duration_ms,
        planned_render_seconds=planned_render_seconds,
        clip_count=len(clips_out),
        counts=counts,
        progress=round(progress, 4),
        created_at=batch.created_at,
        clips=clips_out,
    )


@router.post("/v1/clips/suggest", response_model=ClipSuggestOut)
def suggest_clips(body: ClipSuggest, _tenant_id: TenantId) -> ClipSuggestOut:
    """Best `count` non-overlapping windows, highest score first by position. `virality` is 0-100 per part
    (shareability, hook_strength, story_quality, emotional_impact) and a weighted total."""
    check_bounds(body.min_seconds, body.max_seconds)
    if body.srt is not None:
        try:
            segments = parse_srt(body.srt)
        except ValueError as exc:
            raise _unprocessable("srt", str(exc)) from exc
    else:
        segments = [Segment(s.start_ms, s.end_ms, s.text) for s in body.segments or []]
    if not segments:
        raise _unprocessable("srt" if body.srt is not None else "segments", "the transcript has no cues")
    clips = find_clips(segments, body.min_seconds, body.max_seconds, body.count)
    audit("clips.suggested", cues=len(segments), clips=len(clips))
    return ClipSuggestOut(clips=[ClipOut(**c.as_dict()) for c in clips])


@router.post("/v1/clips", status_code=status.HTTP_202_ACCEPTED, response_model=MagicClipsBatchOut)
def create_magic_clips(body: MagicClipsCreate, tenant_id: TenantId, db: DbSession) -> MagicClipsBatchOut:
    """Turn an uploaded long video into N child jobs, each rendering one vertical captioned Short (1080x1920)."""
    _require_storage()
    settings = get_settings()

    upload = db.scalar(
        select(Upload).where(
            Upload.id == body.upload_id,
            Upload.tenant_id == tenant_id,
            Upload.deleted_at.is_(None),
        )
    )
    if upload is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    if upload.status != UploadStatus.READY:
        raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {upload.status.value}")
    if upload_kind(upload.filename) != "video":
        raise _unprocessable("upload_id", "Magic Clips requires a video upload")

    tenant = lock_tenant(db, tenant_id)
    plan = plan_for(tenant)
    now = utcnow()
    usage = current_usage(db, tenant, now, include_reserved=True)

    # Reject over-cap long sources (e.g., 60-min video on free plan) and concurrency limit before ASR / FFmpeg work.
    if upload.duration_ms is not None and upload.duration_ms > 0:
        try:
            _check_source_and_concurrency(plan, usage, source_duration_ms=upload.duration_ms, now=now)
        except MagicClipsQuotaExceededError as exc:
            db.rollback()
            raise _quota_http_error(exc) from exc

    src_file = source_path(settings.data_dir, tenant_id, upload.id)
    if not src_file.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        from_settings(settings).get_file(upload_key(tenant_id, upload.id), src_file)

    batch_id = uuid.uuid4()
    try:
        ctx = resolve_tenant_magic_clips_batch(
            settings.data_dir,
            tenant_id,
            upload.id,
            batch_id,
            session=db,
        )
    except MagicClipsNotFoundError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except MagicClipsValidationError as exc:
        db.rollback()
        raise _unprocessable("upload_id", str(exc)) from exc
    except MagicClipsError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from exc

    effective_source_ms = max(int(upload.duration_ms or 0), ctx.source_info.duration_ms)
    try:
        _check_source_and_concurrency(plan, usage, source_duration_ms=effective_source_ms, now=now)
    except MagicClipsQuotaExceededError as exc:
        db.rollback()
        raise _quota_http_error(exc) from exc

    parsed_segments = (
        [Segment(s.start_ms, s.end_ms, s.text) for s in body.segments] if body.segments is not None else None
    )
    try:
        selected_clips, all_cues = plan_magic_clips_batch(
            ctx,
            min_s=body.min_seconds,
            max_s=body.max_seconds,
            count=body.count,
            srt_text=body.srt,
            segments=parsed_segments,
            transcriber=_get_transcriber(),
            language=body.language or "en",
        )
    except ValueError as exc:
        db.rollback()
        field = "srt" if body.srt is not None else "segments" if body.segments is not None else "upload_id"
        raise _unprocessable(field, str(exc)) from exc
    except MagicClipsError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from exc

    if not selected_clips:
        db.rollback()
        raise _unprocessable("upload_id", "no clip windows matched the requested duration bounds in this video")

    queue_cap = plan.max_concurrent_jobs * QUEUE_DEPTH_PER_SLOT
    if usage.jobs_running + len(selected_clips) > queue_cap:
        db.rollback()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"too many queued jobs: {usage.jobs_running + len(selected_clips)} "
            f"would exceed this plan's limit of {queue_cap}",
        )

    try:
        planned_render_seconds, _ = check_magic_clips_quota(
            plan,
            usage,
            source_duration_ms=effective_source_ms,
            selected_clips=selected_clips,
            now=now,
            anchor_day=tenant.created_at.day,
        )
    except MagicClipsQuotaExceededError as exc:
        db.rollback()
        raise _quota_http_error(exc) from exc

    require_spend_capacity(db, settings, tenant_id, operation="clips.create", rollback_on_deny=True)

    batch_name = (body.name or f"Magic Clips: {upload.filename}")[:200]
    batch = Batch(id=batch_id, tenant_id=tenant_id, name=batch_name, template=MAGIC_CLIPS_TEMPLATE)
    db.add(batch)
    db.flush()

    child_jobs: list[Job] = []
    for idx, cand in enumerate(selected_clips, start=1):
        start_ms = max(0, min(cand.start_ms, ctx.source_info.duration_ms - 1))
        end_ms = max(start_ms + 1, min(cand.end_ms, ctx.source_info.duration_ms))
        dur_ms = end_ms - start_ms
        render_s = clip_render_seconds(dur_ms)
        overlapping_cues = [c for c in all_cues if c.start_ms + c.duration_ms > start_ms and c.start_ms < end_ms]
        clip_spec = {
            "clip_index": idx,
            "source_duration_ms": effective_source_ms,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_ms": dur_ms,
            "render_seconds": render_s,
            "score": round(cand.score, 6),
            "reasons": list(cand.reasons),
            "title": cand.title,
            "virality": cand.virality.as_dict(),
            "hook_preview": _hook_preview(cand.text),
            "transcript_text": cand.text,
            "caption_style": body.caption_style,
            "cues": serialize_cues(overlapping_cues),
            "width": 1080,
            "height": 1920,
            "fps": 30,
        }
        child_jobs.append(
            Job(
                tenant_id=tenant_id,
                topic=(cand.title or f"Clip {idx} ({upload.filename})")[:500],
                template=MAGIC_CLIPS_TEMPLATE,
                kind=MAGIC_CLIP_KIND,
                batch_id=batch.id,
                source_upload_id=upload.id,
                options={
                    RESERVED_RENDER_MS: dur_ms,
                    "magic_clip": clip_spec,
                },
            )
        )

    db.add_all(child_jobs)
    db.commit()
    _enqueue_all(db, child_jobs)

    # Expire the request session identity map so eager execution updates are read fresh.
    db.expire_all()
    refreshed = list(
        db.scalars(
            select(Job).where(
                Job.batch_id == batch.id,
                Job.tenant_id == tenant_id,
                Job.kind == MAGIC_CLIP_KIND,
            )
        )
    )
    audit(
        "clips.batch_created",
        batch_id=str(batch.id),
        upload_id=str(upload.id),
        clips=len(refreshed),
        planned_render_seconds=planned_render_seconds,
    )
    return _batch_out(batch, refreshed, source_duration_ms=effective_source_ms)


@router.get("/v1/clips", response_model=MagicClipsListOut)
def list_magic_clips(
    tenant_id: TenantId,
    db: DbSession,
    upload_id: Annotated[uuid.UUID | None, Query()] = None,
    batch_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> MagicClipsListOut:
    """List this tenant's Magic Clips child jobs, sorted strictly by score descending (dashboard view)."""
    if upload_id is not None:
        owned_upload = db.scalar(
            select(Upload.id).where(
                Upload.id == upload_id,
                Upload.tenant_id == tenant_id,
                Upload.deleted_at.is_(None),
            )
        )
        if owned_upload is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")

    if batch_id is not None:
        owned_batch = db.scalar(
            select(Batch.id).where(
                Batch.id == batch_id,
                Batch.tenant_id == tenant_id,
                Batch.template == MAGIC_CLIPS_TEMPLATE,
            )
        )
        if owned_batch is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "clip batch not found")

    stmt = select(Job).where(Job.tenant_id == tenant_id, Job.kind == MAGIC_CLIP_KIND)
    if upload_id is not None:
        stmt = stmt.where(Job.source_upload_id == upload_id)
    if batch_id is not None:
        stmt = stmt.where(Job.batch_id == batch_id)

    rows = list(db.scalars(stmt))
    sorted_clips = _sort_clip_jobs([_clip_job_out(j) for j in rows])
    return MagicClipsListOut(clips=sorted_clips[:limit], total=len(sorted_clips))


@router.get("/v1/clips/{batch_id}", response_model=MagicClipsBatchOut)
def get_magic_clips_batch(batch_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> MagicClipsBatchOut:
    """Inspect one Magic Clips batch and its child short jobs sorted by score descending."""
    batch = db.scalar(
        select(Batch).where(
            Batch.id == batch_id,
            Batch.tenant_id == tenant_id,
            Batch.template == MAGIC_CLIPS_TEMPLATE,
        )
    )
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "clip batch not found")
    jobs = list(
        db.scalars(
            select(Job).where(
                Job.batch_id == batch.id,
                Job.tenant_id == tenant_id,
                Job.kind == MAGIC_CLIP_KIND,
            )
        )
    )
    return _batch_out(batch, jobs)
