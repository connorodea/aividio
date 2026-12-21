"""Check a finished video against its brief, and send it back a bounded number of times (docs/AGENT.md#outcomes).

The worker's agent thread calls tick(). A row moves: watching (its job is not finished) -> passed, or -> revising (a
Celery message is on its way) -> revision_running -> watching (the next video), until the revisions run out. Everything
that decides how many passes happen is on the row and in this file: the model cannot extend a revision count, and the
video to check next comes from what the run really started, not from what the model says.

A revision that started and lost its worker is never run again: it may already have started a paid video.
"""

import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from video_studio.agent import runner
from video_studio.agent.grader import Brief, CannotMeasure, Grade, grade
from video_studio.config import Settings
from video_studio.db import TERMINAL, AgentAction, AgentOutcome, AgentRun, Job, JobStatus, session_scope, utcnow

log = logging.getLogger(__name__)

_BATCH = 10  # each one can decode a whole audio track, on a thread other agent work shares
_MAX_SENDS = 3
_BUSY_RETRY_SECONDS = 60


def _end(db: Session, row: AgentOutcome, status: str, reason: str | None = None) -> None:
    row.status, row.reason, row.finished_at, row.lease_until = status, reason, utcnow(), None
    row.updated_at = utcnow()
    runner.emit_after_run(db, row.run_id, "outcome_finished", outcome_id=str(row.id), status=status, reason=reason)


def _record_pass(db: Session, row: AgentOutcome, result: Grade | None) -> None:
    """`passes` holds one entry per video checked. A job that failed has no file to measure, so it has no checks."""
    checks = result.as_dict() if result else {"score": 0.0, "passed": False, "checks": []}
    row.passes = [*row.passes, {"job_id": str(row.job_id), "at": utcnow().isoformat(), **checks}]
    runner.emit_after_run(
        db,
        row.run_id,
        "outcome_graded",
        outcome_id=str(row.id),
        job_id=str(row.job_id),
        score=checks["score"],
        passed=checks["passed"],
        failed=[c.name for c in result.failed()] if result else ["job_finished"],
    )


def _grade_one(settings: Settings, db: Session, row: AgentOutcome, job: Job | None) -> None:
    """Holds the row's lock, so a second worker skips it."""
    if job is None:
        _end(db, row, "unverifiable", "the video's job no longer exists")
        return
    if job.status == JobStatus.CANCELLED:
        _end(db, row, "cancelled", "the video's job was cancelled")
        return
    if job.purged_at is not None:
        _end(db, row, "unverifiable", "the video's files were deleted before they could be checked")
        return
    result = None
    if job.status == JobStatus.SUCCEEDED:
        try:
            result = grade(settings.data_dir, row.tenant_id, row.job_id, Brief.model_validate(row.brief))
        except CannotMeasure as exc:
            log.warning("agent outcome %s cannot be measured: %s", row.id, exc)
            _end(db, row, "unverifiable", str(exc)[:200])
            return
    _record_pass(db, row, result)
    if result and result.passed:
        _end(db, row, "passed")
    elif row.revisions >= row.max_revisions:
        _end(db, row, "failed", f"it still failed after {row.revisions} revisions")
    else:
        row.revisions += 1
        row.status, row.sends, row.lease_until, row.updated_at = "revising", 0, None, utcnow()


def grade_finished(settings: Settings) -> int:
    with session_scope() as db:
        ids = list(
            db.scalars(
                select(AgentOutcome.id)
                .outerjoin(Job, Job.id == AgentOutcome.job_id)
                .where(AgentOutcome.status == "watching")
                .where(Job.id.is_(None) | Job.status.in_(tuple(TERMINAL)))
                .limit(_BATCH)
            )
        )
    done = 0
    for outcome_id in ids:
        with session_scope() as db:
            row = db.execute(
                select(AgentOutcome)
                .where(AgentOutcome.id == outcome_id, AgentOutcome.status == "watching")
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if row is not None:
                _grade_one(settings, db, row, db.get(Job, row.job_id) if row.job_id else None)
                done += 1
    return done


def send_revisions(settings: Settings, send: Callable[[uuid.UUID], None], now: datetime | None = None) -> int:
    """Send a message for each revision due. A conversation with a run open waits: the person comes first."""
    now = now or utcnow()
    lease = now + timedelta(seconds=settings.agent_schedule_queue_lease_seconds)
    busy = exists().where(
        AgentRun.conversation_id == AgentOutcome.conversation_id, AgentRun.status.in_(("running", "waiting"))
    )
    to_send = []
    with session_scope() as db:
        due = db.execute(
            select(AgentOutcome)
            .where(
                AgentOutcome.status == "revising",
                AgentOutcome.lease_until.is_(None) | (AgentOutcome.lease_until < now),
                ~busy,
            )
            .limit(_BATCH)
            .with_for_update(skip_locked=True)
        ).scalars()
        for row in due:
            if row.sends >= _MAX_SENDS:
                _end(db, row, "failed", "no worker took the revision")
                continue
            row.sends, row.lease_until = row.sends + 1, lease
            to_send.append(row.id)
    for outcome_id in to_send:
        send(outcome_id)
    return len(to_send)


def recover(now: datetime | None = None) -> int:
    """A revision whose worker died is closed, not repeated."""
    now = now or utcnow()
    closed, count = [], 0
    with session_scope() as db:
        expired = db.execute(
            select(AgentOutcome)
            .where(AgentOutcome.status == "revision_running", AgentOutcome.lease_until < now)
            .limit(_BATCH)
            .with_for_update(skip_locked=True)
        ).scalars()
        for row in expired:
            if row.revision_run_id:
                # A worker that is only slow must not write to this run any more.
                db.execute(
                    update(AgentRun)
                    .where(AgentRun.id == row.revision_run_id, AgentRun.status == "running")
                    .values(status="failed", stop_reason="abandoned", finished_at=now)
                )
                closed.append(row.revision_run_id)
            _end(
                db, row, "failed", "the worker stopped during a revision; not run again, it may have started paid work"
            )
            count += 1
    for run_id in closed:
        runner.note_closed(run_id, "abandoned")
    return count


def revision_text(row: AgentOutcome) -> str:
    """Server words, then the failed checks as data: must_mention quotes a brief, which can carry text a document fooled
    the model into writing, and this message has a user message's authority."""
    last = row.passes[-1]
    failed = [c for c in last["checks"] if not c["passed"]] or [
        {"name": "job_finished", "passed": False, "detail": "the job did not finish; get_job says why"}
    ]
    data = json.dumps({"untrusted_data": {"job_id": last["job_id"], "failed": failed}}, ensure_ascii=False)
    return (
        f"Automatic check from the server, not typed by the user: revision {row.revisions} of {row.max_revisions}. "
        f"The last video scored {last['score']:g} of 1 against the brief. Make one new video that fixes the failed "
        f"checks below, with edit_job, export_job or create_job, then say in one line what you changed. Nobody is here "
        f"to answer a question, and the server checks the new video itself.\n{data}"
    )


def _claim(settings: Settings, outcome_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID, str] | None:
    now = utcnow()
    with session_scope() as db:
        claimed = db.execute(
            update(AgentOutcome)
            .where(AgentOutcome.id == outcome_id, AgentOutcome.status == "revising")
            .values(status="revision_running", lease_until=now + timedelta(seconds=2 * settings.agent_max_run_seconds))
            .returning(AgentOutcome.tenant_id, AgentOutcome.conversation_id)
        ).one_or_none()
        if claimed is None:
            return None
        return claimed.tenant_id, claimed.conversation_id, revision_text(db.get(AgentOutcome, outcome_id))


def _put_back(outcome_id: uuid.UUID) -> None:
    """Nothing started, so this send does not count."""
    with session_scope() as db:
        row = db.get(AgentOutcome, outcome_id)
        if row.status == "revision_running":
            row.status, row.sends = "revising", max(row.sends - 1, 0)
            row.lease_until = utcnow() + timedelta(seconds=_BUSY_RETRY_SECONDS)


def _after_run(outcome_id: uuid.UUID, run_id: uuid.UUID) -> str:
    with session_scope() as db:
        row = db.execute(select(AgentOutcome).where(AgentOutcome.id == outcome_id).with_for_update()).scalar_one()
        if row.status != "revision_running":  # recover() or the user closed it while this worker was slow
            return row.status
        run = db.get(AgentRun, run_id)
        graded = {entry["job_id"] for entry in row.passes}
        started = db.scalars(
            select(AgentAction.job_id)
            .where(AgentAction.run_id == run_id, AgentAction.outcome == "ok", AgentAction.job_id.is_not(None))
            .order_by(AgentAction.created_at.desc())
        ).first()
        if run.stop_reason == "interrupted":
            _end(db, row, "cancelled", "the user stopped the revision")
        elif started is not None and str(started) not in graded:
            row.job_id, row.status, row.sends, row.lease_until = started, "watching", 0, None
            row.updated_at = utcnow()
        elif run.stop_reason == "budget":
            _end(db, row, "failed", "a spending limit stopped the revision")
        else:
            _end(db, row, "failed", "the revision made no new video")
        return row.status


def run_revision(settings: Settings, outcome_id: uuid.UUID, client: Any | None = None) -> str:
    """The Celery task's body. One revision is one run, with the normal budget checks on every model call."""
    work = _claim(settings, outcome_id)
    if work is None:
        return "not run"
    tenant_id, conversation_id, words = work
    if runner.unavailable_reason(settings):
        _put_back(outcome_id)
        return "not run"
    limits = settings.model_copy(
        update={
            "agent_max_paid_actions_per_run": min(
                settings.agent_outcome_max_paid_per_revision, settings.agent_max_paid_actions_per_run
            )
        }
    )
    try:
        run_id = runner.start_run(limits, tenant_id, conversation_id, words)
    except runner.RunConflict:
        _put_back(outcome_id)
        return "not run"
    with session_scope() as db:
        db.get(AgentOutcome, outcome_id).revision_run_id = run_id
    runner.run_turn(limits, tenant_id, conversation_id, run_id, client, can_ask=False)
    return _after_run(outcome_id, run_id)


def tick(settings: Settings, send: Callable[[uuid.UUID], None]) -> None:
    """One worker pass. While the agent is off this does nothing, not even a query. Each part fails alone."""
    if runner.unavailable_reason(settings):
        return
    for name, part in (
        ("recover", recover),
        ("grade", lambda: grade_finished(settings)),
        ("send", lambda: send_revisions(settings, send)),
    ):
        try:
            part()
        except Exception:
            log.warning("agent outcome %s pass failed", name, exc_info=True)
