"""Multi-speaker podcast/dialogue videos and AI news scripts API (VS-10-011).

  GET    /v1/dialogues/voices          list valid speaker voices and default speaker presets for this server
  POST   /v1/dialogues                 create a multi-speaker dialogue or source-cited AI news script
  GET    /v1/dialogues                 list this tenant's dialogue/news scripts, newest first
  GET    /v1/dialogues/{id}            read one dialogue/news script
  PATCH  /v1/dialogues/{id}            edit title, speakers, turns/markup, or sources before rendering
  DELETE /v1/dialogues/{id}            delete a dialogue/news script
  POST   /v1/dialogues/{id}/render     queue a video job with per-speaker voices and cited news description

Every endpoint requires tenant authentication (`TenantId`), enforces strict cross-tenant 404 isolation,
refuses medical scripts (consistent with /v1/drafts), requires `consent_attestation` for any custom
Voicebox voice, and charges render quota only on `/render`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.api import (
    DbSession,
    JobCreate,
    JobOut,
    TenantId,
    Visuals,
    _unprocessable,
    create_job_with_options,
)
from video_studio.config import get_settings
from video_studio.db import DialogueScript, Job, JobStatus
from video_studio.dialogue import (
    MAX_FEED_URLS,
    MAX_SOURCES,
    MAX_SPEAKERS,
    MAX_TURNS,
    DialogueMode,
    DialogueTurn,
    NewsSource,
    SpeakerSpec,
    available_speaker_voices,
    build_news_description,
    default_speakers,
    fetch_news_feeds,
    format_dialogue_markup,
    generate_dialogue_turns,
    generate_news_turns,
    normalize_sources,
    parse_dialogue_markup,
    validate_dialogue_bundle,
    validate_public_https_url,
)
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.validation_errors import public_errors

log = logging.getLogger(__name__)
router = APIRouter()

MAX_DIALOGUES_PER_TENANT = 500


class DialogueCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=3, max_length=500)
    mode: DialogueMode = "dialogue"
    title: str | None = Field(default=None, min_length=3, max_length=500)
    speakers: list[SpeakerSpec] | None = Field(default=None, min_length=1, max_length=MAX_SPEAKERS)
    turns: list[DialogueTurn] | None = Field(default=None, min_length=2, max_length=MAX_TURNS)
    markup: str | None = Field(default=None, max_length=6000)
    sources: list[NewsSource] | None = Field(default=None, max_length=MAX_SOURCES)
    feed_urls: list[str] | None = Field(default=None, min_length=1, max_length=MAX_FEED_URLS)
    turn_count: int | None = Field(default=None, ge=2, le=12)

    @field_validator("topic", "title")
    @classmethod
    def _clean(cls, v: str | None) -> str | None:
        return JobCreate._clean(v)

    @field_validator("feed_urls")
    @classmethod
    def _check_feeds(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return [validate_public_https_url(url) for url in v]

    @model_validator(mode="after")
    def _no_conflicting_turns(self) -> DialogueCreate:
        if self.turns is not None and self.markup is not None:
            raise ValueError("give turns or markup, not both")
        if self.turn_count is not None and (self.turns is not None or self.markup is not None):
            raise ValueError("turn_count applies only when the server generates the script")
        return self


class DialogueUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=3, max_length=500)
    speakers: list[SpeakerSpec] | None = Field(default=None, min_length=1, max_length=MAX_SPEAKERS)
    turns: list[DialogueTurn] | None = Field(default=None, min_length=2, max_length=MAX_TURNS)
    markup: str | None = Field(default=None, max_length=6000)
    sources: list[NewsSource] | None = Field(default=None, max_length=MAX_SOURCES)

    @field_validator("title")
    @classmethod
    def _clean(cls, v: str | None) -> str | None:
        return JobCreate._clean(v)

    @model_validator(mode="after")
    def _something_and_not_both(self) -> DialogueUpdate:
        if self.turns is not None and self.markup is not None:
            raise ValueError("give turns or markup, not both")
        if all(x is None for x in (self.title, self.speakers, self.turns, self.markup, self.sources)):
            raise ValueError("give at least one field to update: title, speakers, turns, markup, or sources")
        return self


class DialogueRender(BaseModel):
    """Render options for POST /v1/dialogues/{id}/render. Speaker voices come from the dialogue script."""

    model_config = ConfigDict(extra="forbid")

    template: str = "bold"
    transition: str = "auto"
    effects: bool = True
    visuals: Visuals = None
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None
    show_speaker_labels: bool = True


class DialogueVoicesOut(BaseModel):
    tts_provider: str
    default_dialogue_speakers: list[SpeakerSpec]
    default_news_speakers: list[SpeakerSpec]
    voices: list[dict[str, str]]
    consent_required_prefixes: list[str]


class DialogueOut(BaseModel):
    id: uuid.UUID
    mode: DialogueMode
    topic: str
    title: str
    speakers: list[SpeakerSpec]
    turns: list[DialogueTurn]
    sources: list[NewsSource]
    description: str
    provider: str
    job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


def _out(row: DialogueScript) -> DialogueOut:
    return DialogueOut(
        id=row.id,
        mode=row.mode,  # type: ignore[arg-type]
        topic=row.topic,
        title=row.title,
        speakers=[SpeakerSpec.model_validate(s) for s in (row.speakers or [])],
        turns=[DialogueTurn.model_validate(t) for t in (row.turns or [])],
        sources=[NewsSource.model_validate(s) for s in (row.sources or [])],
        description=row.description or "",
        provider=row.provider,
        job_id=row.job_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _owned(db: Session, tenant_id: uuid.UUID, dialogue_id: uuid.UUID, *, lock: bool = False) -> DialogueScript:
    query = select(DialogueScript).where(DialogueScript.id == dialogue_id, DialogueScript.tenant_id == tenant_id)
    row = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dialogue script not found")
    return row


def _refuse_medical(title: str, turns: list[DialogueTurn], field: str) -> None:
    from video_studio.research import unresearched_medical

    if get_settings().research == "off":
        return
    texts = [title, *[t.text for t in turns], *[t.visual_note for t in turns if t.visual_note]]
    why = unresearched_medical(texts)
    if why:
        raise _unprocessable(
            field,
            f"This is about a medical subject ({why}). Editable dialogue and news scripts are not medically "
            "fact-checked, so medical ones are refused.",
        )


def _check_voicebox_ownership(db: Session, tenant_id: uuid.UUID, speakers: list[SpeakerSpec]) -> None:
    """When any speaker uses a tenant Voicebox voice, ensure this tenant has Voicebox configured."""
    from video_studio.voicebox import PREFIX, get_connection

    if any(s.voice.startswith(PREFIX) for s in speakers):
        if get_connection(db, tenant_id) is None:
            raise _unprocessable(
                "speakers",
                "a speaker uses a voicebox: voice, but Voicebox is not configured for this tenant",
            )


def _job_key(row: DialogueScript) -> str:
    return f"dialogue:{row.id}:{row.render_attempt}"


def _current_job(db: Session, row: DialogueScript) -> Job | None:
    return db.execute(
        select(Job).where(Job.tenant_id == row.tenant_id, Job.idempotency_key == _job_key(row))
    ).scalar_one_or_none()


def _still_counts(job: Job | None) -> bool:
    return job is not None and job.status not in (JobStatus.FAILED, JobStatus.CANCELLED)


def _plain_script_for_job(turns: list[DialogueTurn]) -> str:
    """Plain script text matching CustomScriptProvider limits so JobCreate validates spoken length."""
    parts = [t.text for t in turns]
    return "\n\n".join(parts)


@router.get("/v1/dialogues/voices", response_model=DialogueVoicesOut)
def list_dialogue_voices(tenant_id: TenantId) -> DialogueVoicesOut:
    settings = get_settings()
    return DialogueVoicesOut(
        tts_provider=settings.tts_provider,
        default_dialogue_speakers=default_speakers(settings, "dialogue"),
        default_news_speakers=default_speakers(settings, "news"),
        voices=available_speaker_voices(settings),
        consent_required_prefixes=["voicebox:"],
    )


@router.post("/v1/dialogues", status_code=status.HTTP_201_CREATED, response_model=DialogueOut)
def create_dialogue(body: DialogueCreate, tenant_id: TenantId, db: DbSession) -> DialogueOut:
    held = db.execute(
        select(func.count()).select_from(DialogueScript).where(DialogueScript.tenant_id == tenant_id)
    ).scalar_one()
    if held >= MAX_DIALOGUES_PER_TENANT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"you have {held} dialogue scripts, the most allowed; delete some first",
        )
    settings = get_settings()
    _refuse_medical(body.topic, [], "topic")

    speakers = list(body.speakers) if body.speakers is not None else default_speakers(settings, body.mode)
    _check_voicebox_ownership(db, tenant_id, speakers)

    collected_sources: list[NewsSource] = list(body.sources or [])
    if body.feed_urls:
        try:
            fetched = fetch_news_feeds(body.feed_urls, body.topic)
        except ProviderError as exc:
            log.warning("news feed fetch failed: %s", exc)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"could not fetch news feed: {exc}",
            ) from exc
        except ValueError as exc:
            raise _unprocessable("feed_urls", str(exc)) from exc
        collected_sources.extend(fetched)
    sources = normalize_sources(collected_sources)

    if body.mode == "news" and not sources:
        raise _unprocessable(
            "sources",
            "news mode requires at least one public https source (supply sources or feed_urls)",
        )

    provider_name = "custom"
    generated_title = body.topic
    if body.turns is not None:
        turns = list(body.turns)
    elif body.markup is not None:
        try:
            turns = parse_dialogue_markup(body.markup, speakers)
        except ValueError as exc:
            raise _unprocessable("markup", str(exc)) from exc
    elif body.mode == "news":
        provider_name = "news_briefing"
        generated_title, turns = generate_news_turns(body.topic, speakers, sources, turn_count=body.turn_count)
    else:
        provider_name = "dialogue_deterministic"
        generated_title, turns = generate_dialogue_turns(body.topic, speakers, turn_count=body.turn_count or 6)

    title = body.title or generated_title
    try:
        validate_dialogue_bundle(
            settings, tenant_id=tenant_id, mode=body.mode, speakers=speakers, turns=turns, sources=sources
        )
    except ValueError as exc:
        raise _unprocessable("turns", str(exc)) from exc

    _refuse_medical(title, turns, "turns")
    description = build_news_description(title, speakers, turns, sources)

    row = DialogueScript(
        tenant_id=tenant_id,
        mode=body.mode,
        topic=body.topic,
        title=title,
        speakers=[s.model_dump(mode="json") for s in speakers],
        turns=[t.model_dump(mode="json") for t in turns],
        sources=[s.model_dump(mode="json") for s in sources],
        description=description,
        provider=provider_name,
    )
    db.add(row)
    db.commit()
    audit("dialogue.created", dialogue_id=str(row.id), mode=row.mode, speakers=len(speakers), sources=len(sources))
    return _out(row)


@router.get("/v1/dialogues", response_model=list[DialogueOut])
def list_dialogues(
    tenant_id: TenantId,
    db: DbSession,
    mode: Annotated[DialogueMode | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[DialogueOut]:
    query = select(DialogueScript).where(DialogueScript.tenant_id == tenant_id)
    if mode is not None:
        query = query.where(DialogueScript.mode == mode)
    query = query.order_by(DialogueScript.created_at.desc()).limit(limit)
    return [_out(r) for r in db.execute(query).scalars()]


@router.get("/v1/dialogues/{dialogue_id}", response_model=DialogueOut)
def get_dialogue(dialogue_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DialogueOut:
    return _out(_owned(db, tenant_id, dialogue_id))


@router.patch("/v1/dialogues/{dialogue_id}", response_model=DialogueOut)
def update_dialogue(dialogue_id: uuid.UUID, body: DialogueUpdate, tenant_id: TenantId, db: DbSession) -> DialogueOut:
    row = _owned(db, tenant_id, dialogue_id, lock=True)
    job = _current_job(db, row)
    if _still_counts(job):
        raise HTTPException(status.HTTP_409_CONFLICT, f"this dialogue script is already a video (job {job.id})")

    settings = get_settings()
    title = body.title if body.title is not None else row.title
    speakers = (
        list(body.speakers)
        if body.speakers is not None
        else [SpeakerSpec.model_validate(s) for s in (row.speakers or [])]
    )
    _check_voicebox_ownership(db, tenant_id, speakers)
    sources = (
        normalize_sources(list(body.sources))
        if body.sources is not None
        else [NewsSource.model_validate(s) for s in (row.sources or [])]
    )
    if body.turns is not None:
        turns = list(body.turns)
    elif body.markup is not None:
        try:
            turns = parse_dialogue_markup(body.markup, speakers)
        except ValueError as exc:
            raise _unprocessable("markup", str(exc)) from exc
    else:
        turns = [DialogueTurn.model_validate(t) for t in (row.turns or [])]

    try:
        validate_dialogue_bundle(
            settings,
            tenant_id=tenant_id,
            mode=row.mode,  # type: ignore[arg-type]
            speakers=speakers,
            turns=turns,
            sources=sources,
        )
    except ValueError as exc:
        raise _unprocessable("turns", str(exc)) from exc

    _refuse_medical(title, turns, "turns" if (body.turns or body.markup) else "title")

    row.title = title
    row.speakers = [s.model_dump(mode="json") for s in speakers]
    row.turns = [t.model_dump(mode="json") for t in turns]
    row.sources = [s.model_dump(mode="json") for s in sources]
    row.description = build_news_description(title, speakers, turns, sources)
    db.commit()
    audit("dialogue.updated", dialogue_id=str(row.id))
    return _out(row)


@router.delete("/v1/dialogues/{dialogue_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_dialogue(dialogue_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    db.delete(_owned(db, tenant_id, dialogue_id))
    db.commit()
    audit("dialogue.deleted", dialogue_id=str(dialogue_id))


@router.post("/v1/dialogues/{dialogue_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def render_dialogue(dialogue_id: uuid.UUID, body: DialogueRender, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Queue a multi-speaker video job for this dialogue/news script. Quota is charged here."""
    row = _owned(db, tenant_id, dialogue_id, lock=True)
    job = _current_job(db, row)
    if _still_counts(job):
        row.job_id = job.id
        db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, f"this dialogue script is already a video (job {job.id})")
    if job is not None:
        row.render_attempt += 1

    settings = get_settings()
    speakers = [SpeakerSpec.model_validate(s) for s in (row.speakers or [])]
    turns = [DialogueTurn.model_validate(t) for t in (row.turns or [])]
    sources = [NewsSource.model_validate(s) for s in (row.sources or [])]
    _check_voicebox_ownership(db, tenant_id, speakers)
    try:
        validate_dialogue_bundle(
            settings,
            tenant_id=tenant_id,
            mode=row.mode,  # type: ignore[arg-type]
            speakers=speakers,
            turns=turns,
            sources=sources,
        )
    except ValueError as exc:
        raise _unprocessable("speakers", str(exc)) from exc

    _refuse_medical(row.title, turns, "turns")
    description = row.description or build_news_description(row.title, speakers, turns, sources)

    job_kwargs = body.model_dump(exclude_unset=True)
    show_speaker_labels = bool(job_kwargs.pop("show_speaker_labels", body.show_speaker_labels))
    try:
        request = JobCreate(topic=row.title, script=_plain_script_for_job(turns), **job_kwargs)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            public_errors(exc.errors(include_url=False, include_context=False, include_input=False)),
        ) from exc

    dialogue_payload = {
        "dialogue_id": str(row.id),
        "mode": row.mode,
        "title": row.title,
        "speakers": [s.model_dump(mode="json", exclude={"consent_attestation"}) for s in speakers],
        "turns": [t.model_dump(mode="json") for t in turns],
        "sources": [s.model_dump(mode="json") for s in sources],
        "description": description,
        "markup": format_dialogue_markup(turns, speakers),
        "show_speaker_labels": show_speaker_labels,
    }
    out = create_job_with_options(request, tenant_id, db, _job_key(row), extra_options={"dialogue": dialogue_payload})
    row.job_id = out.id
    db.commit()
    audit("dialogue.rendered", dialogue_id=str(row.id), job_id=str(out.id), mode=row.mode)
    return out
