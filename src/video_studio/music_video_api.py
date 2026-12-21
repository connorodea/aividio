"""Music videos HTTP API (`/v1/music-videos`) — beat-synced cuts (librosa, ISC) and ASR lyric captions (VS-10-010).

All routes require tenant authentication (`TenantId`) and enforce strict 404 cross-tenant isolation.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio import music_video as mv
from video_studio import storage, usage, worker
from video_studio.api import DbSession, JobOut, TenantId
from video_studio.api import _out as _job_out
from video_studio.config import get_settings
from video_studio.db import CaptionFont as DbCaptionFont
from video_studio.db import Job, JobStatus, MusicVideo, utcnow
from video_studio.observability import audit

router = APIRouter()
log = logging.getLogger(__name__)

MAX_MUSIC_VIDEOS_PER_TENANT = 500


class MusicVideoCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=500)
    audio_media_id: uuid.UUID | None = None
    licensed_track_id: str | None = Field(default=None, min_length=1, max_length=120)
    scene_media_ids: list[uuid.UUID] | None = Field(default=None, max_length=mv.MAX_SCENE_MEDIA_IDS)
    fps: int = Field(default=mv.DEFAULT_FPS, ge=mv.MIN_FPS, le=mv.MAX_FPS)
    width: int = Field(default=mv.DEFAULT_WIDTH, ge=240, le=4096)
    height: int = Field(default=mv.DEFAULT_HEIGHT, ge=240, le=4096)
    cut_every_n_beats: int = Field(default=mv.DEFAULT_CUT_EVERY_N_BEATS, ge=1, le=32)
    start_beat: int = Field(default=0, ge=0, le=1000)
    transition: str = mv.DEFAULT_TRANSITION
    caption_style: str = mv.DEFAULT_CAPTION_STYLE
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None
    visuals: Literal["stock", "ai", "procedural"] = "stock"
    lyrics_language: str | None = Field(default=None, max_length=16)
    max_duration_s: float | None = Field(default=None, ge=1.0, le=600.0)
    sync_lyrics: bool = False


class MusicVideoUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=2, max_length=500)
    scene_media_ids: list[uuid.UUID] | None = Field(default=None, max_length=mv.MAX_SCENE_MEDIA_IDS)
    fps: int | None = Field(default=None, ge=mv.MIN_FPS, le=mv.MAX_FPS)
    width: int | None = Field(default=None, ge=240, le=4096)
    height: int | None = Field(default=None, ge=240, le=4096)
    cut_every_n_beats: int | None = Field(default=None, ge=1, le=32)
    start_beat: int | None = Field(default=None, ge=0, le=1000)
    transition: str | None = None
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None
    visuals: Literal["stock", "ai", "procedural"] | None = None
    lyrics_language: str | None = Field(default=None, max_length=16)
    max_duration_s: float | None = Field(default=None, ge=1.0, le=600.0)


class MusicVideoAnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fps: int | None = Field(default=None, ge=mv.MIN_FPS, le=mv.MAX_FPS)
    cut_every_n_beats: int | None = Field(default=None, ge=1, le=32)
    start_beat: int | None = Field(default=None, ge=0, le=1000)
    sr: int = Field(default=mv.DEFAULT_SR, ge=8000, le=48000)
    hop_length: int = Field(default=mv.DEFAULT_HOP_LENGTH, ge=64, le=4096)


class MusicVideoSyncLyricsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str | None = Field(default=None, max_length=16)


class MusicVideoRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fps: int | None = Field(default=None, ge=mv.MIN_FPS, le=mv.MAX_FPS)
    cut_every_n_beats: int | None = Field(default=None, ge=1, le=32)
    start_beat: int | None = Field(default=None, ge=0, le=1000)
    transition: str | None = None
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None
    resync_lyrics: bool = False


class MusicVideoOut(BaseModel):
    id: uuid.UUID
    title: str
    audio_source_kind: str
    audio_media_id: uuid.UUID | None
    licensed_track_id: str | None
    audio_provenance: dict[str, Any]
    beat_analysis: mv.BeatAnalysisOut
    beat_cuts: list[mv.BeatCutOut]
    alignment: mv.BeatAlignmentReport
    lyrics: mv.LyricsDataOut
    options: dict[str, Any]
    job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class MusicVideoBeatsOut(BaseModel):
    music_video_id: uuid.UUID
    beat_analysis: mv.BeatAnalysisOut
    beat_cuts: list[mv.BeatCutOut]
    alignment: mv.BeatAlignmentReport


def _raise_for_mv_error(exc: mv.MusicVideoError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _owned(db: Session, tenant_id: uuid.UUID, music_video_id: uuid.UUID, *, lock: bool = False) -> MusicVideo:
    query = select(MusicVideo).where(MusicVideo.id == music_video_id, MusicVideo.tenant_id == tenant_id)
    row = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "music video not found")
    return row


def _check_caption_font(db: Session, tenant_id: uuid.UUID, font_id: uuid.UUID | None) -> str | None:
    if font_id is None:
        return None
    font = db.get(DbCaptionFont, font_id)
    if font is None or font.tenant_id != tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "caption font not found")
    return str(font.id)


def _active_job(db: Session, row: MusicVideo) -> Job | None:
    if row.job_id is None:
        return None
    job = db.get(Job, row.job_id)
    if job is not None and job.tenant_id == row.tenant_id and job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        return job
    return None


def _out(row: MusicVideo) -> MusicVideoOut:
    opts = dict(row.options or {})
    fps = int(opts.get("fps", mv.DEFAULT_FPS))
    analysis = mv.BeatAnalysisOut.model_validate(row.beat_analysis or {})
    cuts = [mv.BeatCutOut.model_validate(c) for c in (row.beat_cuts or [])]
    alignment_raw = mv.verify_beat_alignment(row.beat_cuts or [], analysis.beat_times, fps=fps)
    lyrics = mv.LyricsDataOut.model_validate(row.lyrics or {})
    return MusicVideoOut(
        id=row.id,
        title=row.title,
        audio_source_kind=row.audio_source_kind,
        audio_media_id=row.audio_media_id,
        licensed_track_id=row.licensed_track_id,
        audio_provenance=dict(row.audio_provenance or {}),
        beat_analysis=analysis,
        beat_cuts=cuts,
        alignment=mv.BeatAlignmentReport.model_validate(alignment_raw),
        lyrics=lyrics,
        options=opts,
        job_id=row.job_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/v1/music-videos/capabilities")
def music_video_capabilities(tenant_id: TenantId) -> dict[str, Any]:
    _ = tenant_id
    return mv.capabilities(get_settings())


@router.post("/v1/music-videos", status_code=status.HTTP_201_CREATED, response_model=MusicVideoOut)
def create_music_video(body: MusicVideoCreate, tenant_id: TenantId, db: DbSession) -> MusicVideoOut:
    settings = get_settings()
    held = db.execute(
        select(func.count()).select_from(MusicVideo).where(MusicVideo.tenant_id == tenant_id)
    ).scalar_one()
    if held >= MAX_MUSIC_VIDEOS_PER_TENANT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"you have {held} music videos, the most allowed; delete some first",
        )
    title = " ".join(body.title.split()).strip()
    if len(title) < 2:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "title must be at least 2 characters")

    try:
        opts = mv.validate_options(
            fps=body.fps,
            width=body.width,
            height=body.height,
            cut_every_n_beats=body.cut_every_n_beats,
            start_beat=body.start_beat,
            transition=body.transition,
            caption_style=body.caption_style,
            caption_emoji=body.caption_emoji,
            visuals=body.visuals,
            lyrics_language=body.lyrics_language,
            max_duration_s=body.max_duration_s,
        )
        audio = mv.resolve_audio_source(
            tenant_id,
            settings,
            audio_media_id=body.audio_media_id,
            licensed_track_id=body.licensed_track_id,
        )
        scene_items = mv.resolve_scene_media_items(tenant_id, settings, body.scene_media_ids)
        font_str = _check_caption_font(db, tenant_id, body.caption_font)
        scene_ids = [str(item.media_id) for item in scene_items]
        opts["scene_media_ids"] = scene_ids
        opts["caption_font"] = font_str

        analysis = mv.analyze_song_beats(audio.path, max_duration_s=opts["max_duration_s"])
        beat_cuts = mv.plan_beat_cuts(
            analysis["beat_times"],
            analysis["duration_s"],
            fps=opts["fps"],
            cut_every_n_beats=opts["cut_every_n_beats"],
            start_beat=opts["start_beat"],
            scene_media_ids=scene_ids,
            transition=opts["transition"],
        )
        lyrics_data: dict[str, Any] = mv.LyricsDataOut(
            synced=False,
            timing_source="asr",
            language=opts["lyrics_language"],
        ).model_dump()
        if body.sync_lyrics:
            lyrics_data = mv.transcribe_song_lyrics(
                audio.path,
                settings,
                duration_ms=beat_cuts[-1]["end_ms"],
                language=opts["lyrics_language"],
            )
    except mv.MusicVideoError as exc:
        _raise_for_mv_error(exc)

    now = utcnow()
    row = MusicVideo(
        tenant_id=tenant_id,
        title=title,
        audio_source_kind=audio.source_kind,
        audio_media_id=audio.media_id,
        licensed_track_id=audio.licensed_track_id,
        audio_provenance=audio.provenance,
        beat_analysis=analysis,
        beat_cuts=beat_cuts,
        lyrics=lyrics_data,
        options=opts,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    audit("music_video.created", music_video_id=str(row.id), audio_source_kind=audio.source_kind)
    return _out(row)


@router.get("/v1/music-videos", response_model=list[MusicVideoOut])
def list_music_videos(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[MusicVideoOut]:
    rows = db.execute(
        select(MusicVideo).where(MusicVideo.tenant_id == tenant_id).order_by(MusicVideo.created_at.desc()).limit(limit)
    ).scalars()
    return [_out(r) for r in rows]


@router.get("/v1/music-videos/{music_video_id}", response_model=MusicVideoOut)
def get_music_video(music_video_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> MusicVideoOut:
    return _out(_owned(db, tenant_id, music_video_id))


@router.patch("/v1/music-videos/{music_video_id}", response_model=MusicVideoOut)
def update_music_video(
    music_video_id: uuid.UUID,
    body: MusicVideoUpdate,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicVideoOut:
    settings = get_settings()
    row = _owned(db, tenant_id, music_video_id, lock=True)
    active = _active_job(db, row)
    if active is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"music video is currently rendering (job {active.id})")

    fields = body.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "provide at least one field to update")

    opts = dict(row.options or {})
    new_title = row.title
    if "title" in fields and body.title is not None:
        cleaned = " ".join(body.title.split()).strip()
        if len(cleaned) < 2:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "title must be at least 2 characters")
        new_title = cleaned

    try:
        merged = mv.validate_options(
            fps=fields.get("fps", opts.get("fps", mv.DEFAULT_FPS)),
            width=fields.get("width", opts.get("width", mv.DEFAULT_WIDTH)),
            height=fields.get("height", opts.get("height", mv.DEFAULT_HEIGHT)),
            cut_every_n_beats=fields.get(
                "cut_every_n_beats", opts.get("cut_every_n_beats", mv.DEFAULT_CUT_EVERY_N_BEATS)
            ),
            start_beat=fields.get("start_beat", opts.get("start_beat", 0)),
            transition=fields.get("transition", opts.get("transition", mv.DEFAULT_TRANSITION)),
            caption_style=fields.get("caption_style", opts.get("caption_style", mv.DEFAULT_CAPTION_STYLE)),
            caption_emoji=fields.get("caption_emoji", opts.get("caption_emoji")),
            visuals=fields.get("visuals", opts.get("visuals", "stock")),
            lyrics_language=fields.get("lyrics_language", opts.get("lyrics_language")),
            max_duration_s=fields.get("max_duration_s", opts.get("max_duration_s")),
        )
        if "scene_media_ids" in fields:
            scene_items = mv.resolve_scene_media_items(tenant_id, settings, body.scene_media_ids)
            merged["scene_media_ids"] = [str(item.media_id) for item in scene_items]
        else:
            merged["scene_media_ids"] = list(opts.get("scene_media_ids") or [])

        if "caption_font" in fields:
            merged["caption_font"] = _check_caption_font(db, tenant_id, body.caption_font)
        else:
            merged["caption_font"] = opts.get("caption_font")

        analysis = dict(row.beat_analysis or {})
        duration_s = float(analysis.get("duration_s") or 0.0)
        beat_times = list(analysis.get("beat_times") or [])
        if (
            "max_duration_s" in fields
            and merged["max_duration_s"] is not None
            and duration_s > merged["max_duration_s"]
        ):
            duration_s = float(merged["max_duration_s"])
            beat_times = [t for t in beat_times if float(t) <= duration_s]
            analysis["duration_s"] = round(duration_s, 4)
            analysis["beat_times"] = beat_times
            analysis["beat_count"] = len(beat_times)

        beat_cuts = mv.plan_beat_cuts(
            beat_times,
            duration_s,
            fps=merged["fps"],
            cut_every_n_beats=merged["cut_every_n_beats"],
            start_beat=merged["start_beat"],
            scene_media_ids=merged["scene_media_ids"],
            transition=merged["transition"],
        )
    except mv.MusicVideoError as exc:
        _raise_for_mv_error(exc)

    row.title = new_title
    row.options = merged
    row.beat_analysis = analysis
    row.beat_cuts = beat_cuts
    row.updated_at = utcnow()
    db.commit()
    audit("music_video.updated", music_video_id=str(row.id))
    return _out(row)


@router.delete("/v1/music-videos/{music_video_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_music_video(music_video_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    row = _owned(db, tenant_id, music_video_id)
    db.delete(row)
    db.commit()
    audit("music_video.deleted", music_video_id=str(music_video_id))


@router.post("/v1/music-videos/{music_video_id}/analyze", response_model=MusicVideoOut)
def analyze_music_video(
    music_video_id: uuid.UUID,
    body: MusicVideoAnalyzeRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicVideoOut:
    settings = get_settings()
    row = _owned(db, tenant_id, music_video_id, lock=True)
    active = _active_job(db, row)
    if active is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"music video is currently rendering (job {active.id})")

    opts = dict(row.options or {})
    if body.fps is not None:
        opts["fps"] = body.fps
    if body.cut_every_n_beats is not None:
        opts["cut_every_n_beats"] = body.cut_every_n_beats
    if body.start_beat is not None:
        opts["start_beat"] = body.start_beat

    try:
        audio = mv.resolve_audio_source(
            tenant_id,
            settings,
            audio_media_id=row.audio_media_id,
            licensed_track_id=row.licensed_track_id,
        )
        analysis = mv.analyze_song_beats(
            audio.path,
            sr=body.sr,
            hop_length=body.hop_length,
            max_duration_s=opts.get("max_duration_s"),
        )
        beat_cuts = mv.plan_beat_cuts(
            analysis["beat_times"],
            analysis["duration_s"],
            fps=int(opts.get("fps", mv.DEFAULT_FPS)),
            cut_every_n_beats=int(opts.get("cut_every_n_beats", mv.DEFAULT_CUT_EVERY_N_BEATS)),
            start_beat=int(opts.get("start_beat", 0)),
            scene_media_ids=list(opts.get("scene_media_ids") or []),
            transition=str(opts.get("transition", mv.DEFAULT_TRANSITION)),
        )
    except mv.MusicVideoError as exc:
        _raise_for_mv_error(exc)

    row.options = opts
    row.beat_analysis = analysis
    row.beat_cuts = beat_cuts
    row.updated_at = utcnow()
    db.commit()
    audit("music_video.analyzed", music_video_id=str(row.id), tempo_bpm=analysis["tempo_bpm"])
    return _out(row)


@router.post("/v1/music-videos/{music_video_id}/sync-lyrics", response_model=MusicVideoOut)
def sync_music_video_lyrics(
    music_video_id: uuid.UUID,
    body: MusicVideoSyncLyricsRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicVideoOut:
    settings = get_settings()
    row = _owned(db, tenant_id, music_video_id, lock=True)
    active = _active_job(db, row)
    if active is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"music video is currently rendering (job {active.id})")

    opts = dict(row.options or {})
    language = body.language if body.language is not None else opts.get("lyrics_language")
    try:
        audio = mv.resolve_audio_source(
            tenant_id,
            settings,
            audio_media_id=row.audio_media_id,
            licensed_track_id=row.licensed_track_id,
        )
        duration_ms = (
            int(row.beat_cuts[-1]["end_ms"])
            if row.beat_cuts
            else max(1000, int(round(float((row.beat_analysis or {}).get("duration_s") or 1.0) * 1000)))
        )
        lyrics_data = mv.transcribe_song_lyrics(
            audio.path,
            settings,
            duration_ms=duration_ms,
            language=language,
        )
    except mv.MusicVideoError as exc:
        _raise_for_mv_error(exc)

    if body.language is not None:
        opts["lyrics_language"] = body.language
        row.options = opts
    row.lyrics = lyrics_data
    row.updated_at = utcnow()
    db.commit()
    audit("music_video.lyrics_synced", music_video_id=str(row.id), word_count=lyrics_data["word_count"])
    return _out(row)


@router.get("/v1/music-videos/{music_video_id}/beats", response_model=MusicVideoBeatsOut)
def get_music_video_beats(music_video_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> MusicVideoBeatsOut:
    row = _owned(db, tenant_id, music_video_id)
    out = _out(row)
    return MusicVideoBeatsOut(
        music_video_id=out.id,
        beat_analysis=out.beat_analysis,
        beat_cuts=out.beat_cuts,
        alignment=out.alignment,
    )


@router.get("/v1/music-videos/{music_video_id}/lyrics")
def get_music_video_lyrics(
    music_video_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    format: Annotated[Literal["json", "srt", "vtt"], Query()] = "json",
) -> Response:
    row = _owned(db, tenant_id, music_video_id)
    lyrics = mv.LyricsDataOut.model_validate(row.lyrics or {})
    if format == "srt":
        return PlainTextResponse(mv.lyrics_to_srt(lyrics.model_dump()), media_type="application/x-subrip")
    if format == "vtt":
        return PlainTextResponse(mv.lyrics_to_vtt(lyrics.model_dump()), media_type="text/vtt; charset=utf-8")
    return Response(content=lyrics.model_dump_json(), media_type="application/json")


@router.post("/v1/music-videos/{music_video_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def render_music_video(
    music_video_id: uuid.UUID,
    body: MusicVideoRenderRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> JobOut:
    settings = get_settings()
    try:
        storage.check_writable(settings.data_dir)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage unavailable",
            headers={"Retry-After": "30"},
        ) from exc

    row = _owned(db, tenant_id, music_video_id, lock=True)

    if idempotency_key:
        existing = db.execute(
            select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing is not None:
            if (existing.options or {}).get("music_video_id") != str(row.id):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key already used for a different request",
                )
            return _job_out(existing)

    active = _active_job(db, row)
    if active is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"music video already has an active render (job {active.id})")

    opts = dict(row.options or {})
    overrides = body.model_dump(exclude_unset=True)
    try:
        merged = mv.validate_options(
            fps=overrides.get("fps", opts.get("fps", mv.DEFAULT_FPS)),
            width=opts.get("width", mv.DEFAULT_WIDTH),
            height=opts.get("height", mv.DEFAULT_HEIGHT),
            cut_every_n_beats=overrides.get(
                "cut_every_n_beats", opts.get("cut_every_n_beats", mv.DEFAULT_CUT_EVERY_N_BEATS)
            ),
            start_beat=overrides.get("start_beat", opts.get("start_beat", 0)),
            transition=overrides.get("transition", opts.get("transition", mv.DEFAULT_TRANSITION)),
            caption_style=overrides.get("caption_style", opts.get("caption_style", mv.DEFAULT_CAPTION_STYLE)),
            caption_emoji=overrides.get("caption_emoji", opts.get("caption_emoji")),
            visuals=opts.get("visuals", "stock"),
            lyrics_language=opts.get("lyrics_language"),
            max_duration_s=opts.get("max_duration_s"),
        )
        merged["scene_media_ids"] = list(opts.get("scene_media_ids") or [])
        if "caption_font" in overrides:
            merged["caption_font"] = _check_caption_font(db, tenant_id, body.caption_font)
        else:
            merged["caption_font"] = opts.get("caption_font")

        mv.resolve_audio_source(
            tenant_id,
            settings,
            audio_media_id=row.audio_media_id,
            licensed_track_id=row.licensed_track_id,
        )
        mv.resolve_scene_media_items(tenant_id, settings, merged["scene_media_ids"])
    except mv.MusicVideoError as exc:
        _raise_for_mv_error(exc)

    now = utcnow()
    decision = usage.admit(db, tenant_id, now)
    if not decision.allowed:
        headers = {"Retry-After": str(decision.retry_after_s)} if decision.retry_after_s else None
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, decision.reason or "quota exceeded", headers=headers)

    row.render_attempt += 1
    row.options = merged
    row.updated_at = now

    job_key = idempotency_key or f"music_video:{row.id}:{row.render_attempt}"
    job_options = {
        **merged,
        "music_video_id": str(row.id),
        "audio_source_kind": row.audio_source_kind,
        "audio_media_id": str(row.audio_media_id) if row.audio_media_id else None,
        "licensed_track_id": row.licensed_track_id,
        "resync_lyrics": bool(body.resync_lyrics),
    }
    job = Job(
        tenant_id=tenant_id,
        kind=mv.MUSIC_VIDEO_JOB_KIND,
        topic=row.title,
        template="bold",
        idempotency_key=job_key,
        options=job_options,
    )
    db.add(job)
    db.flush()
    row.job_id = job.id
    db.commit()

    try:
        worker.enqueue(job.id)
    except Exception as exc:
        log.warning("music video %s enqueue failed: %s", row.id, exc)
        db.delete(job)
        row.job_id = None
        db.commit()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "the job queue is unavailable; try again shortly",
            headers={"Retry-After": "10"},
        ) from exc

    audit("music_video.render_queued", music_video_id=str(row.id), job_id=str(job.id))
    return _job_out(job)
