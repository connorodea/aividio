"""Talk to the agent (docs/AGENT.md).

  GET  /v1/agent/status                            whether it can answer, and this tenant's spend
  POST /v1/agent/conversations                     start a conversation
  GET  /v1/agent/conversations                     this tenant's conversations
  GET  /v1/agent/conversations/{id}                one, with its messages
  POST /v1/agent/conversations/{id}/messages       send a message; wait for the answer, or ?wait=false and follow it
  GET  /v1/agent/conversations/{id}/events         what happened, in order, after a given seq
  GET  /v1/agent/conversations/{id}/runs           what each message cost and how it ended
  GET  /v1/agent/conversations/{id}/actions        every tool call the model asked for, and what became of it
  GET  /v1/agent/conversations/{id}/outcomes       each video's checks against its brief, and its revisions
  POST /v1/agent/conversations/{id}/outcomes/{outcome}/cancel  stop checking and revising that video
  POST /v1/agent/conversations/{id}/runs/{run}/answer  say yes or no to what a waiting run asked
  POST /v1/agent/conversations/{id}/runs/{run}/interrupt  stop a run at its next step
  POST /v1/agent/conversations/{id}/runs/{run}/steer   give a running run more words
  PUT  /v1/agent/conversations/{id}/grants         which destructive tools the agent may use here
  PUT  /v1/agent/conversations/{id}/tool-modes     which tools stop to ask the user first
  GET  /v1/agent/tools                             what it can do, and what needs a grant

Off by default: while the server has no VS_AGENT_ENABLED or key, the POST routes answer 503 and make no model call.
"""

import contextvars
import threading
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.agent import budget, runner, tools
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import (
    AgentAction,
    AgentConversation,
    AgentEvent,
    AgentLedgerEntry,
    AgentMessage,
    AgentOutcome,
    AgentRun,
    utcnow,
)
from video_studio.observability import audit

router = APIRouter()

_background_lock = threading.Lock()
_background_runs = 0


def _take_background_slot(limit: int) -> None:
    global _background_runs
    with _background_lock:
        if _background_runs >= limit:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "the agent is busy with other requests; try again in a minute",
                headers={"Retry-After": "60"},
            )
        _background_runs += 1


def _release_background_slot() -> None:
    global _background_runs
    with _background_lock:
        _background_runs -= 1


def _in_background(work: Callable[[], Any]) -> None:
    """Runs on a daemon thread, so a restart does not wait for it. The run's row then expires (see runner._reap)."""

    def body() -> None:
        try:
            work()
        finally:
            _release_background_slot()

    context = contextvars.copy_context()
    try:
        threading.Thread(target=context.run, args=(body,), name="agent-run", daemon=True).start()
    except BaseException:
        _release_background_slot()
        raise


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, max_length=200)
    project_id: uuid.UUID | None = None


class MessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=8000)


class GrantsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tools: list[str] = Field(max_length=50, description="the whole list: anything left out is taken back")


class AnswerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: bool


class SteerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=8000)


class ToolModesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    modes: dict[str, Literal["auto", "ask", "check_first"]] = Field(
        max_length=100, description="the whole setting: a tool left out goes back to auto"
    )

    @field_validator("modes", mode="before")
    @classmethod
    def _known_tools(cls, v: object) -> object:
        if isinstance(v, Mapping):
            known = {t.name for t in tools.TOOLS}
            if any(not isinstance(k, str) or k not in known for k in v):
                raise ValueError("not a tool name; see GET /v1/agent/tools")
        return v


class ToolOut(BaseModel):
    name: str
    description: str
    paid: bool
    needs_grant: bool
    always_ask: bool = False


class ActionOut(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    tool: str
    outcome: str
    status_code: int | None
    arguments: dict | None
    batch_id: uuid.UUID | None
    created_at: datetime
    finished_at: datetime | None


class EventOut(BaseModel):
    seq: int
    run_id: uuid.UUID
    kind: str
    data: dict
    created_at: datetime


class ConversationOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID | None = None
    title: str | None
    granted_tools: list[str]
    tool_modes: dict[str, str]
    approved_tools: list[str]
    created_at: datetime
    updated_at: datetime


class MessageOut(BaseModel):
    seq: int
    role: str
    content: list
    created_at: datetime


class ConversationDetail(ConversationOut):
    messages: list[MessageOut]


class AskOut(BaseModel):
    id: str
    name: str
    input: Any


class RunOut(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    status: str
    stop_reason: str | None
    error: str | None
    model: str
    # While status is waiting: the tool calls that run, exactly as shown here, if the user says yes.
    asks: list[AskOut] | None = None
    # Set once the user has asked this run to stop. Corrections it has not read yet.
    interrupted_at: datetime | None = None
    steers_waiting: int = 0
    tool_calls: int
    model_calls: int
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    # Provider-reported charges, and reservations whose charge is not known yet. Video provider costs are not here.
    claude_usd: float
    claude_unsettled_usd: float
    started_at: datetime
    finished_at: datetime | None


class TurnOut(BaseModel):
    run: RunOut
    reply: str | None


class AgentStatus(BaseModel):
    available: bool
    reason: str | None
    model: str
    tenant_month_usd: float


def _usd(micros: int) -> float:
    return micros / budget.MICROS


def _require_available() -> None:
    reason = runner.unavailable_reason(get_settings())
    if reason:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


def _owned(db: Session, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> AgentConversation:
    row = db.execute(
        select(AgentConversation).where(
            AgentConversation.id == conversation_id, AgentConversation.tenant_id == tenant_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found")
    return row


def _run_out(db: Session, run: AgentRun) -> RunOut:
    entries = db.execute(select(AgentLedgerEntry).where(AgentLedgerEntry.run_id == run.id)).scalars().all()
    settled = [e for e in entries if e.state == "settled"]
    return RunOut(
        id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        stop_reason=run.stop_reason,
        error=run.error,
        model=run.model,
        asks=run.pending["asks"] if run.pending else None,
        interrupted_at=run.interrupted_at,
        steers_waiting=len(run.steers or []),
        tool_calls=run.tool_calls,
        model_calls=len(entries),
        input_tokens=sum(e.input_tokens or 0 for e in settled),
        output_tokens=sum(e.output_tokens or 0 for e in settled),
        cache_write_tokens=sum(e.cache_write_tokens or 0 for e in settled),
        cache_read_tokens=sum(e.cache_read_tokens or 0 for e in settled),
        claude_usd=_usd(sum(e.actual_micros or 0 for e in settled)),
        claude_unsettled_usd=_usd(sum(e.reserved_micros for e in entries if e.state in ("reserved", "uncertain"))),
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


@router.get("/v1/agent/status", response_model=AgentStatus)
def agent_status(tenant_id: TenantId, db: DbSession) -> AgentStatus:
    """The deployment's budget is the operator's, so a tenant sees only its own spend."""
    settings = get_settings()
    return AgentStatus(
        available=runner.unavailable_reason(settings) is None,
        reason=runner.unavailable_reason(settings),
        model=settings.agent_model_id,
        tenant_month_usd=_usd(budget.spent_micros(db, utcnow(), tenant_id)),
    )


def new_conversation(
    db: Session, tenant_id: uuid.UUID, *, title: str | None = None, project_id: uuid.UUID | None = None
) -> AgentConversation:
    """Create and flush a native chat in the caller's transaction; its project binding is set exactly once."""
    if project_id is not None:
        from video_studio.studio_api import owned_project

        owned_project(db, tenant_id, project_id, lock=True)
    row = AgentConversation(tenant_id=tenant_id, title=title, project_id=project_id)
    db.add(row)
    db.flush()
    return row


@router.post("/v1/agent/conversations", status_code=status.HTTP_201_CREATED, response_model=ConversationOut)
def create_conversation(body: ConversationCreate, tenant_id: TenantId, db: DbSession) -> ConversationOut:
    _require_available()
    row = new_conversation(db, tenant_id, title=body.title, project_id=body.project_id)
    db.commit()
    audit("agent.conversation_created", conversation_id=str(row.id))
    return ConversationOut.model_validate(row, from_attributes=True)


@router.get("/v1/agent/conversations", response_model=list[ConversationOut])
def list_conversations(
    tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> list[ConversationOut]:
    query = (
        select(AgentConversation)
        .where(AgentConversation.tenant_id == tenant_id)
        .order_by(AgentConversation.updated_at.desc())
        .limit(limit)
    )
    return [ConversationOut.model_validate(r, from_attributes=True) for r in db.execute(query).scalars()]


@router.get("/v1/agent/conversations/{conversation_id}", response_model=ConversationDetail)
def get_conversation(conversation_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ConversationDetail:
    row = _owned(db, tenant_id, conversation_id)
    messages = db.execute(
        select(AgentMessage).where(AgentMessage.conversation_id == row.id).order_by(AgentMessage.seq)
    ).scalars()
    return ConversationDetail(
        id=row.id,
        project_id=row.project_id,
        title=row.title,
        granted_tools=row.granted_tools,
        tool_modes=row.tool_modes,
        approved_tools=row.approved_tools,
        created_at=row.created_at,
        updated_at=row.updated_at,
        messages=[MessageOut.model_validate(m, from_attributes=True) for m in messages],
    )


@router.post("/v1/agent/conversations/{conversation_id}/messages", response_model=TurnOut)
def send_message(
    conversation_id: uuid.UUID,
    body: MessageCreate,
    tenant_id: TenantId,
    db: DbSession,
    response: Response,
    wait: bool = True,
) -> TurnOut:
    """Waits for the answer: a failure or an exhausted budget is a 200 whose run says so, with a plain reply. With
    wait=false answers 202 at once, and GET .../events follows the run."""
    _require_available()
    settings = get_settings()
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(db, settings, tenant_id, operation="agent.message")
    # The model call runs for up to a couple of minutes, so this request must not sit on an open transaction.
    db.commit()
    if not wait:
        _take_background_slot(settings.agent_max_background_runs)
    try:
        run_id = runner.start_run(settings, tenant_id, conversation_id, body.text)
    except runner.RunConflict as exc:
        if not wait:
            _release_background_slot()
        words = (
            "the agent is waiting for your answer to its question"
            if isinstance(exc, runner.RunWaiting)
            else "this conversation is still answering a message"
        )
        raise HTTPException(status.HTTP_409_CONFLICT, words) from exc
    except runner.ConversationGone as exc:
        if not wait:
            _release_background_slot()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found") from exc
    except Exception:
        if not wait:
            _release_background_slot()
        raise
    if not wait:
        _in_background(lambda: runner.run_turn(settings, tenant_id, conversation_id, run_id))
        response.status_code = status.HTTP_202_ACCEPTED
        return TurnOut(run=_run_out(db, db.get(AgentRun, run_id)), reply=None)
    turn = runner.run_turn(settings, tenant_id, conversation_id, run_id)
    db.commit()
    return TurnOut(run=_run_out(db, db.get(AgentRun, run_id)), reply=turn.reply)


@router.get("/v1/agent/conversations/{conversation_id}/events", response_model=list[EventOut])
def list_events(
    conversation_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[EventOut]:
    """Everything after seq `after`, oldest first. Poll with the last seq you saw. Works while the agent is off. A poll
    rather than a held connection: each open stream would take one of the API's few threads on an 8 GB server."""
    row = _owned(db, tenant_id, conversation_id)
    runner.reap_if_dead(get_settings(), tenant_id, row.id)
    events = db.execute(
        select(AgentEvent)
        .where(AgentEvent.conversation_id == row.id, AgentEvent.seq > after)
        .order_by(AgentEvent.seq)
        .limit(limit)
    ).scalars()
    return [EventOut.model_validate(e, from_attributes=True) for e in events]


@router.post("/v1/agent/conversations/{conversation_id}/runs/{run_id}/interrupt", response_model=RunOut)
def interrupt_run(conversation_id: uuid.UUID, run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> RunOut:
    """Works while the agent is off, so a run can always be stopped. Asking twice is the same as asking once."""
    db.commit()
    try:
        runner.request_interrupt(get_settings(), tenant_id, conversation_id, run_id)
    except runner.ConversationGone as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found") from exc
    except runner.RunEnded as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "this run has already ended") from exc
    audit("agent.interrupt", run_id=str(run_id))
    return _run_out(db, db.get(AgentRun, run_id))


@router.post("/v1/agent/conversations/{conversation_id}/runs/{run_id}/steer", response_model=RunOut)
def steer_run(
    conversation_id: uuid.UUID, run_id: uuid.UUID, body: SteerCreate, tenant_id: TenantId, db: DbSession
) -> RunOut:
    """The caller's words, never the model's: no tool reaches this route. They wait for the run's next step."""
    _require_available()
    db.commit()
    try:
        runner.add_steer(tenant_id, conversation_id, run_id, body.text)
    except runner.ConversationGone as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found") from exc
    except runner.RunWaiting as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "the agent is waiting for your answer to its question") from exc
    except runner.RunEnded as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "this run has already ended or is stopping") from exc
    except runner.RunConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except runner.TooManySteers as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "the agent has not read your last messages yet; wait a moment"
        ) from exc
    audit("agent.steer", run_id=str(run_id))
    return _run_out(db, db.get(AgentRun, run_id))


@router.post("/v1/agent/conversations/{conversation_id}/runs/{run_id}/answer", response_model=TurnOut)
def answer_run(
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    body: AnswerCreate,
    tenant_id: TenantId,
    db: DbSession,
    response: Response,
    wait: bool = True,
) -> TurnOut:
    """Yes runs the tool calls the run showed; no tells the model they did not run. Either way the run then carries on
    and waits for the answer, or with wait=false answers 202, as send_message does. The model has no tool that reaches
    this route."""
    _require_available()
    settings = get_settings()
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(db, settings, tenant_id, operation="agent.answer")
    db.commit()
    if not wait:
        _take_background_slot(settings.agent_max_background_runs)
    try:
        pending = runner.claim_answer(tenant_id, conversation_id, run_id, body.approve)
    except runner.ConversationGone as exc:
        if not wait:
            _release_background_slot()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found") from exc
    except runner.NotWaiting as exc:
        if not wait:
            _release_background_slot()
        raise HTTPException(status.HTTP_409_CONFLICT, "this run is not waiting for an answer") from exc
    except Exception:
        if not wait:
            _release_background_slot()
        raise
    audit(
        "agent.answer",
        run_id=str(run_id),
        approve=body.approve,
        tools=[ask["name"] for ask in pending["asks"]],
    )
    if not wait:
        _in_background(lambda: runner.run_turn(settings, tenant_id, conversation_id, run_id, answered=pending))
        response.status_code = status.HTTP_202_ACCEPTED
        return TurnOut(run=_run_out(db, db.get(AgentRun, run_id)), reply=None)
    turn = runner.run_turn(settings, tenant_id, conversation_id, run_id, answered=pending)
    db.commit()
    return TurnOut(run=_run_out(db, db.get(AgentRun, run_id)), reply=turn.reply)


class OutcomeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID
    job_id: uuid.UUID | None
    brief: dict
    status: str
    reason: str | None
    revisions: int
    max_revisions: int
    passes: list[dict]
    created_at: datetime
    finished_at: datetime | None


@router.get("/v1/agent/conversations/{conversation_id}/outcomes", response_model=list[OutcomeOut])
def list_outcomes(
    conversation_id: uuid.UUID, tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> list[AgentOutcome]:
    row = _owned(db, tenant_id, conversation_id)
    return list(
        db.scalars(
            select(AgentOutcome)
            .where(AgentOutcome.conversation_id == row.id)
            .order_by(AgentOutcome.created_at.desc())
            .limit(limit)
        )
    )


@router.post("/v1/agent/conversations/{conversation_id}/outcomes/{outcome_id}/cancel", response_model=OutcomeOut)
def cancel_outcome(
    conversation_id: uuid.UUID, outcome_id: uuid.UUID, tenant_id: TenantId, db: DbSession
) -> AgentOutcome:
    """No more checks or revisions start. Works while the agent is off. A run already going is not stopped by this:
    that is what .../interrupt is for. Any video it started keeps going."""
    conversation = _owned(db, tenant_id, conversation_id)
    row = db.execute(
        select(AgentOutcome)
        .where(AgentOutcome.id == outcome_id, AgentOutcome.conversation_id == conversation.id)
        .with_for_update()
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "no such outcome")
    if row.finished_at is None:
        row.status, row.reason, row.finished_at, row.lease_until = "cancelled", "the user cancelled it", utcnow(), None
        row.updated_at = utcnow()
        runner.emit_after_run(
            db, row.run_id, "outcome_finished", outcome_id=str(row.id), status=row.status, reason=row.reason
        )
    return row


@router.get("/v1/agent/conversations/{conversation_id}/runs", response_model=list[RunOut])
def list_runs(
    conversation_id: uuid.UUID, tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> list[RunOut]:
    row = _owned(db, tenant_id, conversation_id)
    runs = db.execute(
        select(AgentRun).where(AgentRun.conversation_id == row.id).order_by(AgentRun.started_at.desc()).limit(limit)
    ).scalars()
    return [_run_out(db, r) for r in runs]


@router.get("/v1/agent/conversations/{conversation_id}/actions", response_model=list[ActionOut])
def list_actions(
    conversation_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    run_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[ActionOut]:
    row = _owned(db, tenant_id, conversation_id)
    query = select(AgentAction).where(AgentAction.conversation_id == row.id)
    if run_id is not None:
        query = query.where(AgentAction.run_id == run_id)
    actions = db.execute(query.order_by(AgentAction.created_at.desc()).limit(limit)).scalars()
    return [ActionOut.model_validate(a, from_attributes=True) for a in actions]


@router.put("/v1/agent/conversations/{conversation_id}/grants", response_model=ConversationOut)
def set_grants(conversation_id: uuid.UUID, body: GrantsUpdate, tenant_id: TenantId, db: DbSession) -> ConversationOut:
    """The caller's decision, never the model's: no tool reaches this route. Works while the agent is off, so a grant
    can always be taken back."""
    row = _owned(db, tenant_id, conversation_id)
    if row.project_id is not None and body.tools:
        raise HTTPException(422, "Project editing conversations do not accept tool grants.")
    allowed = tools.grantable()
    unknown = sorted(set(body.tools) - set(allowed))
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"not a tool that takes a grant; choose from {', '.join(allowed)}"
        )
    row.granted_tools = sorted(set(body.tools))
    db.commit()
    audit("agent.grants_changed", conversation_id=str(row.id), tools=row.granted_tools)
    return ConversationOut.model_validate(row, from_attributes=True)


@router.put("/v1/agent/conversations/{conversation_id}/tool-modes", response_model=ConversationOut)
def set_tool_modes(
    conversation_id: uuid.UUID, body: ToolModesUpdate, tenant_id: TenantId, db: DbSession
) -> ConversationOut:
    """The caller's decision, never the model's. Works while the agent is off. Saving clears earlier check_first yeses,
    so the agent asks again. A call already waiting keeps its question."""
    row = _owned(db, tenant_id, conversation_id)
    known = {t.name for t in tools.for_project(row.project_id)}
    if set(body.modes) - known:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a tool available to this conversation.")
    row.tool_modes = {name: mode for name, mode in sorted(body.modes.items()) if mode != "auto"}
    row.approved_tools = []
    db.commit()
    audit("agent.tool_modes_changed", conversation_id=str(row.id), modes=row.tool_modes)
    return ConversationOut.model_validate(row, from_attributes=True)


@router.get("/v1/agent/tools", response_model=list[ToolOut])
def list_tools(_tenant_id: TenantId, conversation_id: uuid.UUID | None = None) -> list[ToolOut]:
    project_id = None
    if conversation_id is not None:
        from video_studio.db import session_scope

        with session_scope() as db:
            project_id = _owned(db, _tenant_id, conversation_id).project_id
            if project_id and not runner.project_available(db, _tenant_id, project_id):
                return []
    return [
        ToolOut(name=t.name, description=t.description, paid=t.paid, needs_grant=t.needs_grant, always_ask=t.always_ask)
        for t in tools.for_project(project_id)
    ]
