"""Agent slice: conversations, their runs and actions, answers to waiting runs, and schedules, via the REST handlers."""

import uuid
from datetime import datetime

import strawberry
from fastapi import Response
from strawberry.scalars import JSON

from video_studio import agent_api, agent_schedule_api
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


def _limit(limit: int, top: int = 100) -> int:
    if not 1 <= limit <= top:
        raise ArgumentError(f"limit must be between 1 and {top}")
    return limit


@strawberry.type
class AgentStatus:
    available: bool
    reason: str | None
    model: str
    tenant_month_usd: float


@strawberry.type
class AgentTool:
    name: str
    description: str
    paid: bool
    needs_grant: bool


@strawberry.type
class AgentMessage:
    seq: int
    role: str
    content: JSON
    created_at: datetime


@strawberry.type
class AgentConversation:
    id: uuid.UUID
    title: str | None
    granted_tools: list[str]
    tool_modes: JSON
    approved_tools: list[str]
    created_at: datetime
    updated_at: datetime
    messages: list[AgentMessage] | None = None

    @classmethod
    def of(cls, out: agent_api.ConversationOut) -> "AgentConversation":
        raw = getattr(out, "messages", None)
        messages = None if raw is None else [from_rest(AgentMessage, m) for m in raw]
        return from_rest(cls, out, messages=messages)


@strawberry.type
class AgentAsk:
    id: str
    name: str
    input: JSON


@strawberry.type
class AgentRun:
    id: uuid.UUID
    conversation_id: uuid.UUID
    status: str
    stop_reason: str | None
    error: str | None
    model: str
    asks: list[AgentAsk] | None
    interrupted_at: datetime | None
    steers_waiting: int
    tool_calls: int
    model_calls: int
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    claude_usd: float
    claude_unsettled_usd: float
    started_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, out: agent_api.RunOut) -> "AgentRun":
        asks = None if out.asks is None else [from_rest(AgentAsk, a) for a in out.asks]
        return from_rest(cls, out, asks=asks)


@strawberry.type
class AgentTurn:
    run: AgentRun
    reply: str | None

    @classmethod
    def of(cls, out: agent_api.TurnOut) -> "AgentTurn":
        return from_rest(cls, out, run=AgentRun.of(out.run))


@strawberry.type
class AgentAction:
    id: uuid.UUID
    run_id: uuid.UUID
    tool: str
    outcome: str
    status_code: int | None
    arguments: JSON | None
    created_at: datetime
    finished_at: datetime | None


@strawberry.type
class AgentSchedule:
    id: uuid.UUID
    name: str
    prompt: str
    cron: str
    time_zone: str
    missed_policy: str
    mode: str
    delay_seconds: int | None
    max_runs: int | None
    runs_done: int
    status: str
    pause_reason: str | None
    granted_tools: list[str]
    max_usd_per_run: float | None
    max_paid_actions: int | None
    next_run_at: datetime | None
    consecutive_failures: int
    created_at: datetime
    updated_at: datetime


@strawberry.type
class AgentQuery:
    @strawberry.field
    def agent_status(self, info: Info) -> AgentStatus:
        out = rest(agent_api.agent_status, info.context.tenant_id, info.context.db)
        return from_rest(AgentStatus, out)

    @strawberry.field
    def agent_tools(self, info: Info) -> list[AgentTool]:
        return [from_rest(AgentTool, t) for t in rest(agent_api.list_tools, info.context.tenant_id)]

    @strawberry.field
    def agent_conversations(self, info: Info, limit: int = 50) -> list[AgentConversation]:
        outs = rest(agent_api.list_conversations, info.context.tenant_id, info.context.db, limit=_limit(limit))
        return [AgentConversation.of(o) for o in outs]

    @strawberry.field
    def agent_conversation(self, info: Info, id: uuid.UUID) -> AgentConversation:
        return AgentConversation.of(rest(agent_api.get_conversation, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def agent_runs(self, info: Info, conversation_id: uuid.UUID, limit: int = 50) -> list[AgentRun]:
        outs = rest(agent_api.list_runs, conversation_id, info.context.tenant_id, info.context.db, limit=_limit(limit))
        return [AgentRun.of(o) for o in outs]

    @strawberry.field
    def agent_actions(
        self, info: Info, conversation_id: uuid.UUID, run_id: uuid.UUID | None = None, limit: int = 100
    ) -> list[AgentAction]:
        outs = rest(
            agent_api.list_actions,
            conversation_id,
            info.context.tenant_id,
            info.context.db,
            run_id=run_id,
            limit=_limit(limit, 200),
        )
        return [from_rest(AgentAction, o) for o in outs]

    @strawberry.field
    def agent_schedules(self, info: Info, limit: int = 50) -> list[AgentSchedule]:
        outs = rest(agent_schedule_api.list_schedules, info.context.tenant_id, info.context.db, limit=_limit(limit))
        return [from_rest(AgentSchedule, o) for o in outs]

    @strawberry.field
    def agent_schedule(self, info: Info, id: uuid.UUID) -> AgentSchedule:
        out = rest(agent_schedule_api.get_schedule, id, info.context.tenant_id, info.context.db)
        return from_rest(AgentSchedule, out)


@strawberry.type
class AgentMutation:
    @strawberry.mutation
    def create_agent_conversation(self, info: Info, title: str | None = None) -> AgentConversation:
        req = body(agent_api.ConversationCreate, title=title)
        return AgentConversation.of(rest(agent_api.create_conversation, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def send_agent_message(self, info: Info, conversation_id: uuid.UUID, text: str) -> AgentTurn:
        req = body(agent_api.MessageCreate, text=text)
        return AgentTurn.of(
            rest(
                agent_api.send_message,
                conversation_id,
                req,
                info.context.tenant_id,
                info.context.db,
                Response(),  # REST sets 202 only for wait=false; the GraphQL mutation always waits
            )
        )

    @strawberry.mutation
    def answer_agent_run(self, info: Info, conversation_id: uuid.UUID, run_id: uuid.UUID, approve: bool) -> AgentTurn:
        req = body(agent_api.AnswerCreate, approve=approve)
        return AgentTurn.of(
            rest(
                agent_api.answer_run,
                conversation_id,
                run_id,
                req,
                info.context.tenant_id,
                info.context.db,
                Response(),  # as send_agent_message: the GraphQL mutation always waits
            )
        )


QUERY = AgentQuery
MUTATION = AgentMutation
