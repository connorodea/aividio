"""Review the script before rendering (VS-07-007).

  POST   /v1/drafts              write a script for a topic (with an optional style), or store the user's own
  GET    /v1/drafts              this tenant's drafts, newest first
  GET    /v1/drafts/{id}
  PATCH  /v1/drafts/{id}         edit the title or script
  DELETE /v1/drafts/{id}
  POST   /v1/drafts/{id}/render  start the job; quota is charged here

A draft renders as an ordinary custom-script job, so what the video says is exactly the draft's text. Custom scripts
are not fact-checked, so a medical draft is refused at every step here, as its job would be.
"""

import logging
import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.api import (
    DbSession,
    JobCreate,
    JobOut,
    QualityTier,
    Speed,
    TenantId,
    Visuals,
    VisualStyleRef,
    VoiceId,
    _unprocessable,
    create_job,
)
from video_studio.config import get_settings
from video_studio.db import Draft, Job, JobStatus
from video_studio.observability import audit
from video_studio.providers.base import ProviderError, Script
from video_studio.validation_errors import public_errors

log = logging.getLogger(__name__)
router = APIRouter()

MAX_DRAFTS_PER_TENANT = 500
# Square and angle brackets are script markup; a written line must not be read as a note or a pause.
_MARKUP = re.compile(r"[\[\]<>]")

ScriptStyle = Literal["listicle", "story", "how-to", "news", "motivational"]


class DraftCreate(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    # The user's own script, stored as written. Without it the server's script writer writes one.
    script: str | None = Field(default=None, max_length=5000)
    style: ScriptStyle | None = None

    @field_validator("topic")
    @classmethod
    def _clean(cls, v: str) -> str:
        return JobCreate._clean(v)

    @field_validator("script")
    @classmethod
    def _valid_script(cls, v: str | None) -> str | None:
        return JobCreate._valid_script(v)

    @model_validator(mode="after")
    def _style_needs_a_writer(self) -> "DraftCreate":
        if self.script is not None and self.style is not None:
            raise ValueError("style applies only when the server writes the script; leave it out with script")
        return self


class DraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=3, max_length=500)
    script: str | None = Field(default=None, max_length=5000)

    @field_validator("title")
    @classmethod
    def _clean(cls, v: str | None) -> str | None:
        return JobCreate._clean(v)

    @field_validator("script")
    @classmethod
    def _valid_script(cls, v: str | None) -> str | None:
        return JobCreate._valid_script(v)

    @model_validator(mode="after")
    def _something_to_change(self) -> "DraftUpdate":
        if self.title is None and self.script is None:
            raise ValueError("give a title or a script to change")
        return self


class DraftRender(BaseModel):
    """The job options of POST /v1/jobs that apply to a script. The draft supplies the title and the words."""

    model_config = ConfigDict(extra="forbid")
    template: str = "bold"
    transition: str = "auto"
    effects: bool = True
    voice: VoiceId = None
    speed: Speed = None
    visuals: Visuals = None
    visual_style: VisualStyleRef = Field(default=None, validation_alias=AliasChoices("visual_style", "style"))
    quality_tier: QualityTier = Field(default=None, validation_alias=AliasChoices("quality_tier", "model_tier"))
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None


class DraftOut(BaseModel):
    id: uuid.UUID
    topic: str
    title: str
    script: str
    style: str | None
    provider: str
    job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


def _out(draft: Draft) -> DraftOut:
    return DraftOut.model_validate(draft, from_attributes=True)


def _owned(db: Session, tenant_id: uuid.UUID, draft_id: uuid.UUID, *, lock: bool = False) -> Draft:
    query = select(Draft).where(Draft.id == draft_id, Draft.tenant_id == tenant_id)
    draft = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if draft is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "draft not found")
    return draft


def _refuse_medical(title: str, script: str | None, field: str) -> None:
    from video_studio.research import unresearched_medical
    from video_studio.script_text import parse_script

    if get_settings().research == "off":
        return
    parsed = parse_script(script) if script is not None else None
    spoken = [*parsed.sentences, *(n for n in parsed.notes or [] if n)] if parsed else []
    why = unresearched_medical([title, *spoken])
    if why:
        raise _unprocessable(
            field,
            f"This is about a medical subject ({why}). A draft you can edit is not fact-checked, so medical ones are "
            "refused. Start the video straight from the topic and the script is researched for you.",
        )


def _as_markup(script: Script) -> str:
    """A written script as editable text: one scene per sentence, each with its footage search term as a [note],
    so the visuals keep following the writer's search terms after the script becomes the user's own."""
    terms = [t for t in (" ".join(_MARKUP.sub(" ", t).split()) for t in script.search_terms) if t]
    sentences = [s for s in (" ".join(_MARKUP.sub(" ", s).split()) for s in script.sentences) if s]
    scenes = []
    for i, sentence in enumerate(sentences):
        note = f"[{terms[i * len(terms) // len(sentences)]}] " if terms else ""
        scenes.append(f"{note}{sentence}")
    return "\n\n".join(scenes)


def _write(topic: str, style: str | None) -> tuple[str, str, str]:
    """(title, script markup, provider name) from the server's script writer."""
    from video_studio.pipeline import build_script_provider
    from video_studio.script_text import validate_script

    provider = build_script_provider(get_settings())
    try:
        written = provider.generate(topic, style=style) if style else provider.generate(topic)
        text = _as_markup(written)
        validate_script(text)
    except (ProviderError, ValueError) as exc:
        # The writer's own errors can name server settings, so the caller gets a plain message.
        log.warning("draft writer failed: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the script could not be written right now; try again in a minute"
        ) from exc
    title = " ".join(written.title.split())
    return (title if len(title) >= 3 else topic), text, provider.name


@router.post("/v1/drafts", status_code=status.HTTP_201_CREATED, response_model=DraftOut)
def create_draft(body: DraftCreate, tenant_id: TenantId, db: DbSession) -> DraftOut:
    held = db.execute(select(func.count()).select_from(Draft).where(Draft.tenant_id == tenant_id)).scalar_one()
    if held >= MAX_DRAFTS_PER_TENANT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, f"you have {held} drafts, the most allowed; delete some first"
        )
    # Before the writer runs: a medical topic must not spend a paid script call.
    _refuse_medical(body.topic, None, "topic")
    field = "script" if body.script is not None else "topic"
    if body.script is not None:
        title, text, provider = body.topic, body.script, "custom"
    else:
        title, text, provider = _write(body.topic, body.style)
    _refuse_medical(title, text, field)
    draft = Draft(tenant_id=tenant_id, topic=body.topic, title=title, script=text, style=body.style, provider=provider)
    db.add(draft)
    db.commit()
    audit("draft.created", draft_id=str(draft.id), provider=provider)
    return _out(draft)


@router.get("/v1/drafts", response_model=list[DraftOut])
def list_drafts(tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50) -> list[DraftOut]:
    query = select(Draft).where(Draft.tenant_id == tenant_id).order_by(Draft.created_at.desc()).limit(limit)
    return [_out(d) for d in db.execute(query).scalars()]


@router.get("/v1/drafts/{draft_id}", response_model=DraftOut)
def get_draft(draft_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DraftOut:
    return _out(_owned(db, tenant_id, draft_id))


def _job_key(draft: Draft) -> str:
    return f"draft:{draft.id}:{draft.render_attempt}"


def _current_job(db: Session, draft: Draft) -> Job | None:
    """The job of this attempt, found by key so it is seen even if linking it to the draft never happened."""
    return db.execute(
        select(Job).where(Job.tenant_id == draft.tenant_id, Job.idempotency_key == _job_key(draft))
    ).scalar_one_or_none()


def _still_counts(job: Job | None) -> bool:
    return job is not None and job.status not in (JobStatus.FAILED, JobStatus.CANCELLED)


@router.patch("/v1/drafts/{draft_id}", response_model=DraftOut)
def update_draft(draft_id: uuid.UUID, body: DraftUpdate, tenant_id: TenantId, db: DbSession) -> DraftOut:
    draft = _owned(db, tenant_id, draft_id, lock=True)
    job = _current_job(db, draft)
    if _still_counts(job):
        raise HTTPException(status.HTTP_409_CONFLICT, f"this draft is already a video (job {job.id})")
    title = body.title if body.title is not None else draft.title
    script = body.script if body.script is not None else draft.script
    _refuse_medical(title, script, "script" if body.script is not None else "title")
    draft.title, draft.script = title, script
    db.commit()
    audit("draft.updated", draft_id=str(draft.id))
    return _out(draft)


@router.delete("/v1/drafts/{draft_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_draft(draft_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    db.delete(_owned(db, tenant_id, draft_id))
    db.commit()
    audit("draft.deleted", draft_id=str(draft_id))


@router.post("/v1/drafts/{draft_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def render_draft(draft_id: uuid.UUID, body: DraftRender, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Start the draft's one job. Two requests at once make one job: the row lock orders them, and the key makes the
    later one find the earlier one's job. A failed or cancelled job lets the draft be edited and rendered again."""
    draft = _owned(db, tenant_id, draft_id, lock=True)
    job = _current_job(db, draft)
    if _still_counts(job):
        draft.job_id = job.id
        db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, f"this draft is already a video (job {job.id})")
    if job is not None:
        draft.render_attempt += 1
    _refuse_medical(draft.title, draft.script, "script")
    try:
        request = JobCreate(topic=draft.title, script=draft.script, **body.model_dump(exclude_unset=True))
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            public_errors(exc.errors(include_url=False, include_context=False, include_input=False)),
        ) from exc
    out = create_job(request, tenant_id, db, _job_key(draft))
    draft.job_id = out.id
    db.commit()
    audit("draft.rendered", draft_id=str(draft.id), job_id=str(out.id))
    return out
