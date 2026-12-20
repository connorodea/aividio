"""Deliver a project-bound agent turn once, including recovery after a lost worker acknowledgement."""

import time
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select

from video_studio.db import (
    TERMINAL,
    AgentConversation,
    AgentEvent,
    AgentRun,
    Job,
    JobStatus,
    StudioProject,
    session_scope,
    utcnow,
)
from video_studio.pipeline import Cancelled
from video_studio.render import RenderError

KIND = "studio_agent_edit"


def interrupt_job(db, settings, job) -> bool:
    """Order the native conversation interruption with cancellation of its locked delivery record."""
    from video_studio.agent import runner

    run = db.scalar(select(AgentRun).where(AgentRun.id == job.agent_run_id, AgentRun.tenant_id == job.tenant_id))
    if run is None:
        raise HTTPException(409, "The editing run is unavailable.")
    if run.status == "stopped" and run.stop_reason == "interrupted":
        return True
    if not runner.interrupt_turn(db, settings, job.tenant_id, run.conversation_id, run.id):
        if (job.options or {}).get("_title_card") and run.status == "succeeded":
            # The model finished its design. Until the master commits, cancellation can still win the job lock.
            if job.status == JobStatus.QUEUED:
                from video_studio.studio.title_card import discard_unpublished

                discard_unpublished(db, job, settings)
            return True
        raise HTTPException(409, "The editing run has already ended.")
    return run.status == "stopped"


def completed_result(db, tenant, project_id, run_id, conversation_id) -> dict:
    """Reconstruct the native turn's committed answer and its own edit transitions."""
    from video_studio.studio.run_edits import run_changed

    reply = db.scalar(
        select(AgentEvent.data["reply"].as_string())
        .where(
            AgentEvent.run_id == run_id,
            AgentEvent.conversation_id == conversation_id,
            AgentEvent.kind == "run_finished",
        )
        .order_by(AgentEvent.seq.desc())
        .limit(1)
    )
    if not reply:
        raise RenderError("The editing agent did not return a response.")
    project = db.get(StudioProject, project_id)
    if project is None or project.tenant_id != tenant or project.deleted_at is not None:
        raise RenderError("The editing project is unavailable.")
    return {
        "kind": KIND,
        "project_id": str(project_id),
        "agent_response": reply,
        "project_changed": run_changed(db, tenant, project, run_id),
    }


def run_agent_job(ctx) -> dict:
    return deliver(ctx.job, ctx.settings)


def deliver(job, settings, *, title_card=False) -> dict:
    from video_studio.agent import runner

    tenant, run_id = job.tenant_id, job.agent_run_id
    with session_scope() as db:
        # Cancel and dispatch lock the native job before locking its conversation.
        active = db.scalar(select(Job).where(Job.id == job.id, Job.tenant_id == tenant).with_for_update())
        if active is None or active.attempts != job.attempts or active.status != JobStatus.RUNNING:
            raise RenderError("The editing job is no longer current.")
        row = db.execute(
            select(AgentRun, AgentConversation.project_id)
            .join(AgentConversation, AgentConversation.id == AgentRun.conversation_id)
            .where(AgentRun.id == run_id, AgentRun.tenant_id == tenant, AgentConversation.tenant_id == tenant)
        ).one_or_none()
        if row is None or row.project_id is None:
            raise RenderError("The editing run is unavailable.")
        native, project_id = row
        conversation_id = native.conversation_id
        valid_target = runner.project_available(db, tenant, project_id)
        same_model = (settings.agent_provider, settings.agent_model_id) == (
            job.options["_agent_provider"],
            native.model,
        )
        refusal = None
        if not valid_target:
            refusal = "project_unavailable"
        elif not same_model or runner.unavailable_reason(settings) or not settings.agent_max_tool_calls_per_run:
            refusal = "model_unavailable"
        if active.cancel_requested:
            interrupt_job(db, settings, active)
        started = runner.activate_reserved(db, tenant, conversation_id, run_id, refusal)
    if started:
        if title_card:
            runner.run_turn(
                settings, tenant, conversation_id, run_id, can_ask=False, title_card=job.options["_title_card"]
            )
        else:
            runner.run_turn(settings, tenant, conversation_id, run_id, can_ask=False)
    # A prior worker may have committed the reservation or even the final answer before it lost its lease.
    # Observe its exact run. Reissuing its turn could replay an edit or incur a second provider charge.
    while True:
        runner.reap_if_dead(settings, tenant, conversation_id)
        with session_scope() as db:
            native = db.get_one(AgentRun, run_id)
            if native.status == "succeeded":
                return completed_result(db, tenant, project_id, run_id, conversation_id)
            if native.status != "running":
                if native.stop_reason == "interrupted":
                    raise Cancelled("editing")
                raise RenderError("The editing run did not complete.")
        time.sleep(1)


def recover_deliveries(settings) -> None:
    """Close native turns stranded by a worker crash after the delivery record has already become terminal."""
    from video_studio.agent import runner

    cutoff = utcnow() - timedelta(seconds=2 * settings.agent_max_run_seconds)
    with session_scope() as db:
        ids = list(
            db.scalars(
                select(Job.id)
                .join(AgentRun, AgentRun.id == Job.agent_run_id)
                .where(
                    Job.kind == KIND,
                    Job.status.in_(TERMINAL),
                    AgentRun.tenant_id == Job.tenant_id,
                    or_(
                        AgentRun.status == "queued",
                        and_(
                            AgentRun.status == "running",
                            func.coalesce(AgentRun.resumed_at, AgentRun.started_at) < cutoff,
                        ),
                    ),
                )
                .order_by(Job.created_at)
                .limit(100)
            )
        )
    for job_id in ids:
        with session_scope() as db:
            job = db.scalar(select(Job).where(Job.id == job_id, Job.status.in_(TERMINAL)).with_for_update())
            if job is None:
                continue
            run = db.scalar(
                select(AgentRun).where(AgentRun.id == job.agent_run_id, AgentRun.tenant_id == job.tenant_id)
            )
            if run is None:
                continue
            if run.status == "queued":
                if job.status == JobStatus.CANCELLED:
                    runner.interrupt_turn(db, settings, job.tenant_id, run.conversation_id, run.id)
                else:
                    runner.activate_reserved(db, job.tenant_id, run.conversation_id, run.id, "delivery_failed")
            elif run.status == "running":
                runner.reap_if_dead(settings, job.tenant_id, run.conversation_id)
