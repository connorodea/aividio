"""Notes the agent keeps for one account across conversations (docs/AGENT.md#memory).

  GET    /v1/agent/memory             this tenant's notes, oldest first
  POST   /v1/agent/memory             add one
  DELETE /v1/agent/memory/{note_id}   delete one

Works while the agent is off, so a user can always read and delete what is kept. A note goes to the model provider on
every model call, so it is short, on one line, and refused if it looks like a credential.
"""

import re
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import AgentNote, Tenant
from video_studio.observability import audit

router = APIRouter()

NOTE_MAX_CHARS = 300
_LOOKS_SECRET = re.compile(
    r"\b(?:vs|sk|pk|rk|ghp|gho|xox[a-z])[_-]\S{8,}|\bbearer\s+\S{8,}|[A-Za-z0-9_+/=-]{32,}", re.I
)


class NoteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=NOTE_MAX_CHARS)


class NoteOut(BaseModel):
    id: uuid.UUID
    text: str
    source: Literal["user", "agent"]
    run_id: uuid.UUID | None
    created_at: datetime


def _clean(text: str) -> str:
    line = " ".join(text.split())
    if not line:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "a note cannot be blank")
    if any(ord(c) < 32 or ord(c) == 127 for c in line):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "a note cannot hold control characters")
    # The text is never echoed: this error goes back to the model and into stored history.
    if _LOOKS_SECRET.search(line):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "a note cannot hold a key, token or other long code")
    return line


def add_note(
    db: Session, tenant_id: uuid.UUID, text: str, source: Literal["user", "agent"], run_id: uuid.UUID | None = None
) -> NoteOut:
    """The tenant's row lock makes the limit exact. The same text again returns the note already kept."""
    line = _clean(text)
    db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True))
    rows = db.execute(select(AgentNote).where(AgentNote.tenant_id == tenant_id)).scalars().all()
    same = next((row for row in rows if row.text == line), None)
    if same is None:
        limit = get_settings().agent_memory_max_notes
        if len(rows) >= limit:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{limit} notes are already kept; delete one first")
        same = AgentNote(tenant_id=tenant_id, text=line, source=source, run_id=run_id)
        db.add(same)
    db.commit()
    audit("agent.note_added", note_id=str(same.id), source=same.source, length=len(line))
    return NoteOut.model_validate(same, from_attributes=True)


@router.get("/v1/agent/memory", response_model=list[NoteOut])
def list_notes(tenant_id: TenantId, db: DbSession) -> list[NoteOut]:
    query = select(AgentNote).where(AgentNote.tenant_id == tenant_id).order_by(AgentNote.created_at, AgentNote.id)
    return [NoteOut.model_validate(row, from_attributes=True) for row in db.execute(query).scalars()]


@router.post("/v1/agent/memory", status_code=status.HTTP_201_CREATED, response_model=NoteOut)
def create_note(body: NoteCreate, tenant_id: TenantId, db: DbSession) -> NoteOut:
    return add_note(db, tenant_id, body.text, "user")


@router.delete("/v1/agent/memory/{note_id}", response_model=NoteOut)
def delete_note(note_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> NoteOut:
    row = db.execute(
        select(AgentNote).where(AgentNote.id == note_id, AgentNote.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "note not found")
    out = NoteOut.model_validate(row, from_attributes=True)
    db.delete(row)
    db.commit()
    audit("agent.note_deleted", note_id=str(note_id))
    return out
