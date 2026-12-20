"""Project cut changes attributable to a single editing-agent run."""

from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from video_studio.db import StudioEdit, StudioProject
from video_studio.edit_ops import Edl
from video_studio.studio import textedit
from video_studio.studio.transcript import Transcript


def _rows(db: Session, tenant: UUID, project: StudioProject, run_id: UUID) -> list[StudioEdit]:
    return list(
        db.scalars(
            select(StudioEdit)
            .where(
                StudioEdit.tenant_id == tenant,
                StudioEdit.project_id == project.id,
                or_(StudioEdit.agent_run_id == run_id, StudioEdit.undone_by_agent_run_id == run_id),
            )
            .order_by(StudioEdit.seq)
        )
    )


def _cut(snapshot: dict | None, duration_ms: int) -> Edl:
    return Edl.from_json(snapshot) if snapshot else textedit.whole(duration_ms)


class _Transition(NamedTuple):
    at: datetime
    undo: bool
    sequence: int
    before: Edl
    after: Edl


def _events(edits: list[StudioEdit], run_id: UUID, duration_ms: int) -> list[_Transition]:
    events = []
    for edit in edits:
        if edit.agent_run_id == run_id:
            events.append(
                _Transition(
                    edit.created_at,
                    False,
                    edit.seq,
                    _cut(edit.edl_before, duration_ms),
                    _cut(edit.edl_after, duration_ms),
                )
            )
        if edit.undone_by_agent_run_id == run_id and edit.undone_at is not None:
            events.append(
                _Transition(
                    edit.undone_at,
                    True,
                    -edit.seq,
                    _cut(edit.agent_undo_before, duration_ms),
                    _cut(edit.edl_before, duration_ms),
                )
            )
    return sorted(events, key=lambda item: item[:3])


def run_edit_effects(db: Session, tenant: UUID, project: StudioProject, run_id: UUID):
    """Return affected edit records and the net cut diff when the run's transitions join without a gap."""
    edits = _rows(db, tenant, project, run_id)
    if not edits or not project.transcript or not project.duration_ms:
        return edits, None
    if len(edits) == 1 and edits[0].agent_run_id == run_id and edits[0].undone_by_agent_run_id != run_id:
        return edits, edits[0].diff
    events = _events(edits, run_id, project.duration_ms)
    if any(previous.after != following.before for previous, following in zip(events, events[1:], strict=False)):
        # A different editor intervened. Each original edit still has its own recorded diff.
        return edits, None
    words = Transcript.from_json(project.transcript).words
    return edits, textedit.describe(words, events[0].before, events[-1].after)


def run_changed(db: Session, tenant: UUID, project: StudioProject, run_id: UUID) -> bool:
    """Whether the run actually changed playback at any point, including by undoing an earlier edit."""
    if not project.duration_ms:
        return False
    events = _events(_rows(db, tenant, project, run_id), run_id, project.duration_ms)
    return any(event.before.segments != event.after.segments for event in events)
