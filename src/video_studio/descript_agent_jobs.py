"""Create a private title card or edit one existing Studio project.

Start a native conversation or continue an earlier editing job on the same project.
Scoped tools read, edit or undo the cut.
The native ledger records model charges. Title card generation uses a bounded design and the local media store.
"""

import hashlib
import json
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from kombu.exceptions import OperationalError as BrokerUnavailable
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from redis.exceptions import RedisError
from sqlalchemy import select

from video_studio.config import get_settings
from video_studio.db import AgentConversation, AgentRun, Job, JobStatus, StudioProject, Tenant, utcnow
from video_studio.descript_agent_models import resolve_agent_model
from video_studio.descript_callbacks import CallbackUrl, attach_callback, check_callback_replay
from video_studio.descript_http import DescriptRoute, OptionalField, error_responses, project_url
from video_studio.observability import audit
from video_studio.render import RenderError
from video_studio.studio.agent_job import KIND, completed_result
from video_studio.usage import admit


class AgentEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: OptionalField[UUID] = Field(default_factory=lambda: None)
    project_name: OptionalField[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=lambda: None
    )
    team_access: OptionalField[Literal["none", "edit", "comment", "view"]] = Field(default_factory=lambda: None)
    callback_url: CallbackUrl = Field(default_factory=lambda: None)
    conversation_id: OptionalField[UUID] = Field(default_factory=lambda: None)
    composition_id: OptionalField[Annotated[str, Field(min_length=1, max_length=2048)]] = Field(
        default_factory=lambda: None
    )
    model: OptionalField[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=lambda: None)
    prompt: str = Field(min_length=1, max_length=8000)

    @field_validator("prompt")
    @classmethod
    def visible_prompt(cls, text):
        if not text.strip() or "\x00" in text:
            raise ValueError("Provide a prompt.")
        return text

    @model_validator(mode="after")
    def supported(self):
        if (self.project_name is None) == (self.project_id is None):
            raise HTTPException(400, "Give exactly one project name or project ID.")
        if self.project_id is not None and self.team_access is not None:
            raise HTTPException(400, "Sharing settings apply only when creating a project.")
        if self.project_name is not None:
            if not self.project_name.strip() or not self.project_name.isprintable():
                raise HTTPException(400, "Give a printable project name.")
            if self.composition_id is not None or self.conversation_id is not None:
                raise HTTPException(400, "A new project starts its own composition and conversation.")
            if self.team_access not in (None, "none"):
                raise HTTPException(400, "Only private title card projects are supported.")
        return self


class AgentReceipt(BaseModel):
    job_id: UUID
    project_id: UUID
    project_url: str
    drive_id: UUID
    drive_name: str
    conversation_id: UUID
    resolved_model: str


class AgentSuccess(BaseModel):
    status: Literal["success"] = "success"
    agent_response: str
    project_changed: bool
    conversation_id: UUID
    resolved_model: str


class AgentFailure(BaseModel):
    status: Literal["error"] = "error"
    error_message: str
    error_code: str
    conversation_id: UUID
    resolved_model: str


class AgentStatus(BaseModel):
    job_id: UUID
    job_type: Literal["agent"] = "agent"
    job_state: Literal["queued", "running", "stopped", "cancelled"]
    drive_id: UUID
    project_id: UUID
    project_url: str
    created_at: datetime
    stopped_at: datetime | None = None
    result: AgentSuccess | AgentFailure | None = None


def agent_query(tenant):
    return (
        select(
            Job.id,
            Job.tenant_id,
            Job.status,
            Job.created_at,
            Job.finished_at,
            Job.result,
            Job.options["_title_card"]["upload_id"].as_string().label("card_upload_id"),
            Job.options["_resolved_model"].as_string().label("resolved_model"),
            AgentRun.id.label("run_id"),
            AgentRun.conversation_id,
            AgentRun.stop_reason,
            AgentRun.status.label("run_status"),
            AgentRun.finished_at.label("run_finished_at"),
            StudioProject.id.label("project_id"),
        )
        .join(AgentRun, (Job.agent_run_id == AgentRun.id) & (AgentRun.tenant_id == Job.tenant_id))
        .join(
            AgentConversation,
            (AgentConversation.id == AgentRun.conversation_id) & (AgentConversation.tenant_id == Job.tenant_id),
        )
        .join(
            StudioProject,
            (StudioProject.id == AgentConversation.project_id) & (StudioProject.tenant_id == Job.tenant_id),
        )
        .where(Job.kind == KIND, Job.tenant_id == tenant, StudioProject.deleted_at.is_(None))
    )


def public_agent_job(row, db) -> AgentStatus:
    result = None
    error = None
    model = {"conversation_id": row.conversation_id, "resolved_model": row.resolved_model}
    stopped = row.run_finished_at
    if row.card_upload_id:
        # A design is a model response. Completion requires the generated master and render charge to commit.
        stopped = row.finished_at
        if row.status == JobStatus.SUCCEEDED:
            state = "stopped"
            result = AgentSuccess(agent_response=row.result["agent_response"], project_changed=True, **model)
        elif row.status == JobStatus.FAILED:
            state, error = "stopped", row.stop_reason if row.run_status in ("stopped", "failed") else "creation_failed"
        elif row.status == JobStatus.CANCELLED:
            state = "cancelled"
        else:
            state = "queued" if row.status == JobStatus.QUEUED else "running"
    elif row.run_status == "stopped" and row.stop_reason == "interrupted":
        state = "cancelled"
    elif row.run_status == "succeeded":
        state = "stopped"
        try:
            # A worker may have committed the actual turn before its last queue acknowledgement.
            summary = (
                row.result
                if row.status == JobStatus.SUCCEEDED and row.result
                else completed_result(db, row.tenant_id, row.project_id, row.run_id, row.conversation_id)
            )
            result = AgentSuccess(
                agent_response=summary["agent_response"], project_changed=summary["project_changed"], **model
            )
        except RenderError:
            error = "agent_execution_failed"
    elif row.run_status in ("stopped", "failed") or row.run_status == "queued" and row.status == JobStatus.FAILED:
        state = "stopped"
        stopped = stopped or row.finished_at
        error = row.stop_reason or "agent_execution_failed"
    else:
        state = "queued" if row.run_status == "queued" else "running"
    if error:
        messages = {
            "creation_failed": "The title card could not be created.",
            "abandoned": "The editing worker stopped before the run finished.",
            "budget": "The editing budget could not cover the next model call.",
            "model_unavailable": "The requested editing model is no longer available.",
            "project_unavailable": "The editing project is unavailable.",
        }
        code = error if error in messages else "agent_execution_failed"
        result = AgentFailure(
            error_message=messages.get(code, "The editing run did not complete."), error_code=code, **model
        )
    return AgentStatus(
        job_id=row.id,
        drive_id=row.tenant_id,
        project_id=row.project_id,
        project_url=project_url(row.project_id),
        created_at=row.created_at,
        stopped_at=stopped,
        job_state=state,
        result=result,
    )


def _previous_edit(db, tenant_id, conversation_id):
    # Lock the conversation before the project, as native message submission does. Only a public
    # editing job can establish a resumable conversation and the provider identity it inherited.
    previous = db.execute(
        select(
            AgentConversation.project_id,
            AgentRun.model,
            Job.options["_agent_provider"].as_string().label("provider"),
            Job.options["_title_card"]["upload_id"].as_string().label("card"),
            Job.status.label("delivery"),
        )
        .join(AgentRun, AgentRun.conversation_id == AgentConversation.id)
        .join(Job, Job.agent_run_id == AgentRun.id)
        .where(
            AgentConversation.id == conversation_id,
            AgentConversation.tenant_id == tenant_id,
            AgentRun.tenant_id == tenant_id,
            Job.tenant_id == tenant_id,
            Job.kind == KIND,
        )
        .order_by(AgentRun.started_at.desc(), AgentRun.id.desc())
        .limit(1)
        .with_for_update(of=AgentConversation)
    ).one_or_none()
    if previous is None:
        raise HTTPException(404, "The editing conversation does not exist.")
    return previous


def submit_agent(body, tenant_id, db, key):
    from video_studio.agent import runner
    from video_studio.agent_api import new_conversation
    from video_studio.descript_export import _select_composition
    from video_studio.studio.title_card import KEY, brief
    from video_studio.studio_api import _unique_name, owned_project
    from video_studio.worker import enqueue

    settings = get_settings()
    decision = admit(db, tenant_id, utcnow())
    previous = _previous_edit(db, tenant_id, body.conversation_id) if body.conversation_id is not None else None
    card = brief(body.prompt) if body.project_name is not None else None
    if card:
        project = None
        identity = ["create", body.project_name, body.model or "auto", body.prompt]
    else:
        project = owned_project(db, tenant_id, body.project_id, lock=True)
        if previous is not None and previous.project_id != project.id:
            raise HTTPException(400, "The editing conversation belongs to a different project.")
        _select_composition(project.id, body.composition_id, missing_status=404)
        identity = [str(project.id), body.model or "auto", body.prompt]
    if previous is not None:
        identity.extend([str(body.conversation_id), "explicit" if body.model is not None else "inherited"])
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    existing = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key)) if key else None
    if existing:
        if existing.kind != KIND or (existing.options or {}).get("_request_digest") != digest:
            raise HTTPException(409, "Idempotency key reused with a different request.")
        check_callback_replay(db, existing.id, tenant_id, body.callback_url)
        job = existing
        run = db.get_one(AgentRun, job.agent_run_id)
        conversation_id = run.conversation_id
        if card:
            conversation = db.get_one(AgentConversation, conversation_id)
            project = owned_project(db, tenant_id, conversation.project_id)
    else:
        if previous is not None and previous.card and previous.delivery != JobStatus.SUCCEEDED:
            raise HTTPException(409, "The conversation's title card is not ready.")
        model = resolve_agent_model(settings, db, tenant_id, body.model, prompt=body.prompt, title_card=card)
        if not decision.allowed:
            raise HTTPException(429, decision.reason, headers={"Retry-After": str(decision.retry_after_s or 60)})
        if card:
            from video_studio.studio.comp_import import _budget

            if settings.storage_backend != "local":
                raise HTTPException(400, "Title card projects require local storage.")
            try:
                _budget(db, db.get_one(Tenant, tenant_id), card["seconds"] * 1000)
            except RenderError:
                raise HTTPException(429, "The title card exceeds the workspace render allowance.") from None
            project = StudioProject(tenant_id=tenant_id, name=_unique_name(db, tenant_id, body.project_name))
            db.add(project)
            db.flush()
        resolved = model.resolved_model
        if previous is None:
            conversation_id = new_conversation(db, tenant_id, project_id=project.id).id
        else:
            conversation_id = body.conversation_id
            if body.model is None:
                if (previous.provider, previous.model) != (model.provider, model.provider_model):
                    raise HTTPException(403, "The previous editing model is unavailable. Choose an available model.")
                resolved = "inherited"
        try:
            run_id = runner.reserve_turn(db, settings, tenant_id, conversation_id, body.prompt, queued=True)
        except runner.RunConflict as exc:
            raise HTTPException(409, "The previous conversation turn is still active.") from exc
        job = Job(
            tenant_id=tenant_id,
            kind=KIND,
            topic="Create title card" if card else "Project edit",
            idempotency_key=key,
            agent_run_id=run_id,
            options={
                **({KEY: {**card, "upload_id": str(uuid4())}} if card else {}),
                "_agent_provider": model.provider,
                "_resolved_model": resolved,
                "_request_digest": digest,
            },
        )
        db.add(job)
        db.flush()
        attach_callback(db, job, body.callback_url)
    receipt = AgentReceipt(
        job_id=job.id,
        drive_id=tenant_id,
        drive_name=db.get_one(Tenant, tenant_id).name,
        project_id=project.id,
        project_url=project_url(project.id),
        conversation_id=conversation_id,
        resolved_model=job.options["_resolved_model"],
    )
    db.commit()
    if existing is None:
        try:
            enqueue(job.id)
        except (BrokerUnavailable, RedisError, OSError):
            audit("studio.agent_dispatch_uncertain", job_id=str(job.id))
    return receipt


def agent_job_router():
    from video_studio.api import DbSession, TenantId
    from video_studio.studio_api import IdempotencyKey

    router = APIRouter(route_class=DescriptRoute)

    @router.post(
        "/jobs/agent", status_code=201, operation_id="agentEditJob", responses=error_responses(400, 402, 403, 404, 409)
    )
    def create_agent_edit(
        body: AgentEditRequest, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
    ) -> AgentReceipt:
        """Create a private title card or edit a private project in a new or resumed conversation."""
        return submit_agent(body, tenant_id, db, idempotency_key)

    return router
