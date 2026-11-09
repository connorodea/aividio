"""Run the agent at set times (docs/AGENT.md#schedules).

A worker thread calls tick() every few seconds while the agent is on. It turns due schedules into occurrences under row
locks, so competing workers cannot dispatch a time twice, and sends each one to Celery. A task claims its occurrence
with one conditional UPDATE, so a redelivered message does nothing. An occurrence that started and lost its worker is
never run again: it may already have started a paid video. Only one that never started is sent again.
"""

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from celery.schedules import crontab
from sqlalchemy import exists, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from video_studio.agent import runner
from video_studio.config import Settings
from video_studio.db import (
    AgentAlert,
    AgentConversation,
    AgentOccurrence,
    AgentRun,
    AgentSchedule,
    session_scope,
    utcnow,
)

log = logging.getLogger(__name__)

_BATCH = 50
_MAX_SENDS = 3
_SCAN_DAYS = 366 * 8  # long enough for a 29 February
_GAP_SAMPLES = 60
# These stop the same schedule again and again at the same cost, so waiting for repeated failures would only spend.
_PAUSE_NOW = {
    "budget": "a spending limit stopped a run",
    "unknown_usage": "the AI service did not report what a call cost",
    "unexpected_model": "the AI service answered with a different model than the one configured",
}


class BadSchedule(ValueError):
    """str() is safe to show the user."""


def parse_cron(cron: str) -> crontab:
    """Five fields: minute hour day-of-month month day-of-week (0 is Sunday). A day must match both day fields."""
    fields = cron.split()
    if len(fields) != 5:
        raise BadSchedule("cron needs five fields: minute hour day-of-month month day-of-week")
    try:
        return crontab(
            minute=fields[0], hour=fields[1], day_of_month=fields[2], month_of_year=fields[3], day_of_week=fields[4]
        )
    except Exception as exc:  # the parser's own error type, from text the user wrote
        raise BadSchedule("cron is not valid") from exc


def parse_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception as exc:  # unknown name, a directory such as "America", or a path-like key
        raise BadSchedule("time_zone is not a known IANA name, such as America/Denver") from exc


def next_after(cron: crontab, zone: ZoneInfo, after: datetime) -> datetime | None:
    """The first matching wall-clock time strictly after `after`, in UTC, or None if there is none within eight years.

    A time the clock skips in spring runs at the same offset as before the change, so an hour later on the clock. A time
    the clock repeats in autumn runs once, the first time."""
    start = after.astimezone(zone).date()
    for offset in range(_SCAN_DAYS):
        day = start + timedelta(days=offset)
        if (
            day.month not in cron.month_of_year
            or day.day not in cron.day_of_month
            or day.isoweekday() % 7 not in cron.day_of_week
        ):
            continue
        for hour in sorted(cron.hour):
            for minute in sorted(cron.minute):
                moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).astimezone(UTC)
                if moment > after:
                    return moment
    return None


def first_run(settings: Settings, cron_text: str, zone_name: str, now: datetime) -> datetime:
    """Check a new schedule and return its first time. Raises BadSchedule."""
    cron, zone = parse_cron(cron_text), parse_zone(zone_name)
    first = next_after(cron, zone, now)
    if first is None:
        raise BadSchedule("this cron never runs")
    limit = timedelta(minutes=settings.agent_schedule_min_interval_minutes)
    moment = first
    for _ in range(_GAP_SAMPLES):
        following = next_after(cron, zone, moment)
        if following is None:
            break
        if following - moment < limit:
            raise BadSchedule(
                f"this cron runs too often: the shortest time between runs is "
                f"{settings.agent_schedule_min_interval_minutes} minutes"
            )
        moment = following
    return first


def retry_delay(settings: Settings, schedule: AgentSchedule) -> timedelta:
    """The wait before a continuous schedule's next run, doubled for each failure in a row."""
    doubled = schedule.delay_seconds * 2 ** min(schedule.consecutive_failures, 16)
    return timedelta(seconds=min(doubled, max(settings.agent_continuous_max_backoff_seconds, schedule.delay_seconds)))


def _stop(db: Session, schedule: AgentSchedule, status: str, reason: str) -> None:
    """The server stopped this schedule. The alert is in the same transaction, so a stop always tells the owner."""
    schedule.status, schedule.next_run_at = status, None
    if status == "paused":
        schedule.pause_reason = reason
    db.add(
        AgentAlert(tenant_id=schedule.tenant_id, schedule_id=schedule.id, schedule_name=schedule.name, reason=reason)
    )
    log.warning("agent schedule %s %s: %s", schedule.id, status, reason)


def _record(
    db: Session,
    schedule: AgentSchedule,
    scheduled_for: datetime,
    status: str,
    detail: str | None,
    lease_until: datetime | None = None,
) -> Any:
    """Insert the occurrence, or nothing if this time already has one. Returns its id only when this call made it.
    A queued one carries its lease from the start, so a worker that dies before sending it is covered by recover()."""
    return db.scalar(
        insert(AgentOccurrence)
        .values(
            id=uuid.uuid4(),
            schedule_id=schedule.id,
            tenant_id=schedule.tenant_id,
            scheduled_for=scheduled_for,
            status=status,
            detail=detail,
            sends=1 if status == "queued" else 0,
            lease_until=lease_until,
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(index_elements=["schedule_id", "scheduled_for"])
        .returning(AgentOccurrence.id)
    )


def _advance(settings: Settings, db: Session, schedule: AgentSchedule, now: datetime) -> uuid.UUID | None:
    """Handle one due schedule, holding its row. Returns the occurrence to send, if any."""
    scheduled_for = schedule.next_run_at
    continuous = schedule.mode == "continuous"
    schedule.updated_at = now
    if continuous:
        schedule.next_run_at = None  # the end of this run sets it, so runs can never overlap or queue up
    else:
        schedule.next_run_at = next_after(parse_cron(schedule.cron), parse_zone(schedule.time_zone), now)
        if schedule.next_run_at is None:
            _stop(db, schedule, "paused", "this cron has no more times to run")
    occurrence = AgentOccurrence
    still_open = db.scalar(
        select(exists().where(occurrence.schedule_id == schedule.id, occurrence.status.in_(("queued", "running"))))
    )
    # A continuous schedule names no wall-clock time, so a late run has missed nothing.
    late = not continuous and now - scheduled_for > timedelta(seconds=settings.agent_schedule_grace_seconds)
    if still_open:
        if continuous:  # resumed during a run: the end of that run sets the next time
            return None
        _record(db, schedule, scheduled_for, "skipped", "the previous occurrence had not finished")
        return None
    if late and schedule.missed_policy == "skip":
        _record(db, schedule, scheduled_for, "missed", "the server was not running the agent at this time")
        return None
    lease = now + timedelta(seconds=settings.agent_schedule_queue_lease_seconds)
    detail = "late: one run for every missed time" if late else None
    return _record(db, schedule, scheduled_for, "queued", detail, lease)


def _mark_sent(occurrence_ids: list[uuid.UUID], settings: Settings, now: datetime) -> None:
    lease = now + timedelta(seconds=settings.agent_schedule_queue_lease_seconds)
    with session_scope() as db:
        db.execute(
            update(AgentOccurrence)
            .where(AgentOccurrence.id.in_(occurrence_ids), AgentOccurrence.status == "queued")
            .values(sends=AgentOccurrence.sends + 1, lease_until=lease)
        )


def dispatch_due(settings: Settings, send: Callable[[uuid.UUID], None], now: datetime | None = None) -> int:
    """Turn every due schedule into an occurrence and send it. A lost send is found by recover()."""
    now = now or utcnow()
    to_send: list[uuid.UUID] = []
    with session_scope() as db:
        due = db.execute(
            select(AgentSchedule)
            .where(AgentSchedule.status == "active", AgentSchedule.next_run_at <= now)
            .order_by(AgentSchedule.next_run_at)
            .limit(_BATCH)
            .with_for_update(skip_locked=True)
        ).scalars()
        for schedule in due:
            occurrence_id = _advance(settings, db, schedule, now)
            if occurrence_id:
                to_send.append(occurrence_id)
    for occurrence_id in to_send:
        send(occurrence_id)
    return len(to_send)


def _note_outcome(db: Session, settings: Settings, schedule_id: uuid.UUID, ok: bool, stop_reason: str | None) -> None:
    """Keep count of failures, and pause the schedule if it should not spend again. The reason stays on the schedule."""
    schedule = db.execute(select(AgentSchedule).where(AgentSchedule.id == schedule_id).with_for_update()).scalar_one()
    now = utcnow()
    continuous = schedule.mode == "continuous"
    schedule.consecutive_failures = 0 if ok else schedule.consecutive_failures + 1
    schedule.updated_at = now
    if continuous:
        schedule.runs_done += 1  # a failed run counts too, so failures cannot make a schedule run without end
    if schedule.status != "active":
        return
    if not ok:
        reason = _PAUSE_NOW.get(stop_reason or "")
        if reason is None and schedule.consecutive_failures >= settings.agent_schedule_max_failures:
            reason = f"{schedule.consecutive_failures} occurrences in a row did not succeed"
        if reason:
            _stop(db, schedule, "paused", reason)
            return
    if continuous:
        if schedule.runs_done >= schedule.max_runs:
            _stop(db, schedule, "finished", f"it finished all {schedule.max_runs} runs")
        else:
            schedule.next_run_at = now + retry_delay(settings, schedule)


def recover(settings: Settings, send: Callable[[uuid.UUID], None], now: datetime | None = None) -> int:
    """Close or resend occurrences whose lease ran out. Returns how many were closed as lost."""
    now = now or utcnow()
    resend: list[uuid.UUID] = []
    closed: list[uuid.UUID] = []
    lost = 0
    with session_scope() as db:
        expired = db.execute(
            select(AgentOccurrence)
            .where(AgentOccurrence.status.in_(("queued", "running")), AgentOccurrence.lease_until < now)
            .limit(_BATCH)
            .with_for_update(skip_locked=True)
        ).scalars()
        for occurrence in expired:
            if occurrence.status == "queued" and occurrence.sends < _MAX_SENDS:
                resend.append(occurrence.id)
                continue
            started = occurrence.status == "running"
            occurrence.status, occurrence.finished_at = "lost", now
            occurrence.detail = (
                "the worker stopped during this run; it was not run again because it may have started paid work"
                if started
                else "no worker took this occurrence"
            )
            if occurrence.run_id:
                # A worker that is only slow must not write to this run any more.
                db.execute(
                    update(AgentRun)
                    .where(AgentRun.id == occurrence.run_id, AgentRun.status == "running")
                    .values(status="failed", stop_reason="abandoned", finished_at=now)
                )
                closed.append(occurrence.run_id)
            _note_outcome(db, settings, occurrence.schedule_id, False, None)
            lost += 1
    for run_id in closed:
        runner.note_closed(run_id, "abandoned")
    if resend:
        _mark_sent(resend, settings, now)
    for occurrence_id in resend:
        send(occurrence_id)
    return lost


def _claim(settings: Settings, occurrence_id: uuid.UUID) -> dict | None:
    """Take a queued occurrence for this worker and make its conversation, or None if there is nothing to run."""
    now = utcnow()
    lease = now + timedelta(seconds=2 * settings.agent_max_run_seconds)
    with session_scope() as db:
        claimed = db.execute(
            update(AgentOccurrence)
            .where(AgentOccurrence.id == occurrence_id, AgentOccurrence.status == "queued")
            .values(status="running", started_at=now, lease_until=lease)
            .returning(AgentOccurrence.schedule_id)
        ).scalar_one_or_none()
        if claimed is None:
            return None
        occurrence = db.get(AgentOccurrence, occurrence_id)
        schedule = db.get(AgentSchedule, claimed)
        stop = None
        if schedule.status != "active":
            stop = "cancelled", f"the schedule was {schedule.status} before this occurrence started"
        elif reason := runner.unavailable_reason(settings):
            stop = "skipped", reason
        if stop:
            occurrence.status, occurrence.detail = stop
            occurrence.finished_at = now
            if schedule.mode == "continuous" and schedule.status == "active":
                schedule.next_run_at = now + retry_delay(
                    settings, schedule
                )  # no run ended, so nothing else would set it
            return None
        conversation = AgentConversation(
            tenant_id=schedule.tenant_id, title=schedule.name, granted_tools=list(schedule.granted_tools)
        )
        db.add(conversation)
        db.flush()
        occurrence.conversation_id = conversation.id
        return {
            "schedule_id": schedule.id,
            "tenant_id": schedule.tenant_id,
            "conversation_id": conversation.id,
            "prompt": schedule.prompt,
            "max_usd_per_run": schedule.max_usd_per_run,
            "max_paid_actions": schedule.max_paid_actions,
        }


def _capped(settings: Settings, max_usd: float | None, max_paid: int | None) -> Settings:
    """A schedule can only lower the server's limits for a run."""
    changes: dict[str, Any] = {}
    if max_usd is not None:
        changes["agent_max_usd_per_run"] = min(max_usd, settings.agent_max_usd_per_run)
    if max_paid is not None:
        changes["agent_max_paid_actions_per_run"] = min(max_paid, settings.agent_max_paid_actions_per_run)
    return settings.model_copy(update=changes)


def _finish(
    settings: Settings, occurrence_id: uuid.UUID, schedule_id: uuid.UUID, status: str, stop_reason: str | None
) -> None:
    with session_scope() as db:
        occurrence = db.execute(
            select(AgentOccurrence).where(AgentOccurrence.id == occurrence_id).with_for_update()
        ).scalar_one()
        if occurrence.status != "running":  # recover() closed it while this worker was slow
            return
        occurrence.status, occurrence.finished_at = status, utcnow()
        occurrence.detail = stop_reason[:200] if stop_reason else None
        # A person stopping a run is not a failure, so it does not count toward pausing the schedule.
        _note_outcome(db, settings, schedule_id, status == "succeeded" or stop_reason == "interrupted", stop_reason)


def run_occurrence(settings: Settings, occurrence_id: uuid.UUID, client: Any | None = None) -> str:
    """The Celery task's body. Every occurrence starts a new conversation, so its prompt carries no growing history."""
    work = _claim(settings, occurrence_id)
    if work is None:
        return "not run"
    limits = _capped(settings, work["max_usd_per_run"], work["max_paid_actions"])
    status, stop_reason = "failed", "error"
    try:
        run_id = runner.start_run(limits, work["tenant_id"], work["conversation_id"], work["prompt"])
        with session_scope() as db:
            db.get(AgentOccurrence, occurrence_id).run_id = run_id
        runner.run_turn(limits, work["tenant_id"], work["conversation_id"], run_id, client, can_ask=False)
        with session_scope() as db:
            run = db.get(AgentRun, run_id)
            status, stop_reason = run.status, run.stop_reason
    except Exception:
        log.exception("agent occurrence %s failed", occurrence_id)
    _finish(settings, occurrence_id, work["schedule_id"], status, stop_reason)
    return status


def tick(settings: Settings, send: Callable[[uuid.UUID], None]) -> None:
    """One worker pass. While the agent is off this does nothing, not even a query. Each part fails alone."""
    if runner.unavailable_reason(settings):
        return
    for part in (recover, dispatch_due):
        try:
            part(settings, send)
        except Exception:
            log.warning("agent schedule %s pass failed", part.__name__, exc_info=True)
