"""What the agent can do. Each tool calls the same route function the HTTP API runs, so tenant checks, quotas, research
guardrails and idempotency apply unchanged. The tenant comes from the run, never from the model: no tool has a
tenant, key, URL or shell parameter, and unknown arguments are refused. What a tool returns can quote text written by
anyone, so it reaches the model marked as untrusted data."""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio import api, draft_api
from video_studio.config import Settings
from video_studio.db import session_scope
from video_studio.draft_api import ScriptStyle
from video_studio.observability import audit

log = logging.getLogger(__name__)


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListJobs(_Params):
    limit: int = Field(default=10, ge=1, le=20)


class JobRef(_Params):
    job_id: uuid.UUID


class CreateJob(_Params):
    topic: str = Field(min_length=3, max_length=500, description="what the video is about; the title of a script")
    script: str | None = Field(default=None, max_length=5000, description="narrate this text instead of writing one")
    template: str = Field(default="bold", description="a name from list_templates")
    voice: str | None = Field(default=None, description="an id from list_voices")
    speed: float | None = Field(default=None, ge=0.7, le=1.3)
    visuals: Literal["ai", "stock"] | None = None
    transition: str = "auto"
    effects: bool = True
    caption_style: str | None = None


class Nothing(_Params):
    pass


class WriteScript(_Params):
    topic: str = Field(min_length=3, max_length=500)


class CreateDraft(_Params):
    topic: str = Field(min_length=3, max_length=500)
    script: str | None = Field(default=None, max_length=5000, description="store this text instead of writing one")
    style: ScriptStyle | None = None


class ListDrafts(_Params):
    limit: int = Field(default=10, ge=1, le=20)


class DraftRef(_Params):
    draft_id: uuid.UUID


class UpdateDraft(_Params):
    draft_id: uuid.UUID
    title: str | None = Field(default=None, min_length=3, max_length=500)
    script: str | None = Field(default=None, max_length=5000)


class RenderDraft(_Params):
    draft_id: uuid.UUID
    template: str = "bold"
    voice: str | None = None
    speed: float | None = Field(default=None, ge=0.7, le=1.3)
    visuals: Literal["ai", "stock"] | None = None
    transition: str = "auto"
    effects: bool = True
    caption_style: str | None = None


@dataclass(frozen=True)
class Context:
    tenant_id: uuid.UUID
    run_id: uuid.UUID
    tool_use_id: str
    db: Any

    @property
    def idempotency_key(self) -> str:
        """The same tool call retried is one job. A hash, because a provider's id length is not ours to assume."""
        digest = hashlib.sha256(f"{self.run_id}:{self.tool_use_id}".encode()).hexdigest()
        return f"agent:{digest[:48]}"


def _job_line(job: api.JobOut) -> dict:
    return {
        "id": str(job.id),
        "topic": job.topic,
        "status": job.status.value,
        "progress": job.progress,
        "error": job.error,
        "created_at": job.created_at.isoformat(),
    }


def _list_jobs(c: Context, p: ListJobs) -> list[dict]:
    return [_job_line(j) for j in api.list_jobs(c.tenant_id, c.db, limit=p.limit)]


def _get_job(c: Context, p: JobRef) -> api.JobOut:
    return api.get_job(p.job_id, c.tenant_id, c.db)


def _create_job(c: Context, p: CreateJob) -> api.JobOut:
    body = api.JobCreate(**p.model_dump(exclude_unset=True))
    return api.create_job(body, c.tenant_id, c.db, c.idempotency_key)


def _list_templates(c: Context, _p: Nothing) -> list[dict]:
    return api.templates(c.tenant_id)


def _list_voices(c: Context, _p: Nothing) -> list[dict]:
    return json.loads(api.list_voices(c.tenant_id, c.db).body)


def _write_script(c: Context, p: WriteScript) -> api.ScriptOut:
    return api.write_script(api.ScriptCreate(topic=p.topic), c.tenant_id)


def _create_draft(c: Context, p: CreateDraft) -> draft_api.DraftOut:
    return draft_api.create_draft(draft_api.DraftCreate(**p.model_dump(exclude_unset=True)), c.tenant_id, c.db)


def _list_drafts(c: Context, p: ListDrafts) -> list[dict]:
    return [
        {"id": str(d.id), "title": d.title, "job_id": str(d.job_id) if d.job_id else None}
        for d in draft_api.list_drafts(c.tenant_id, c.db, limit=p.limit)
    ]


def _get_draft(c: Context, p: DraftRef) -> draft_api.DraftOut:
    return draft_api.get_draft(p.draft_id, c.tenant_id, c.db)


def _update_draft(c: Context, p: UpdateDraft) -> draft_api.DraftOut:
    body = draft_api.DraftUpdate(**p.model_dump(exclude={"draft_id"}, exclude_none=True))
    return draft_api.update_draft(p.draft_id, body, c.tenant_id, c.db)


def _render_draft(c: Context, p: RenderDraft) -> api.JobOut:
    body = draft_api.DraftRender(**p.model_dump(exclude={"draft_id"}, exclude_unset=True))
    return draft_api.render_draft(p.draft_id, body, c.tenant_id, c.db)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: type[_Params]
    handler: Callable[[Context, Any], Any]
    paid: bool = False  # starts a video or a paid script call


# Sorted and fixed, so the prompt's prefix stays byte-identical between calls and can be cached.
TOOLS = (
    Tool(
        "create_draft",
        "Save a script for review, written for a topic or given as text.",
        CreateDraft,
        _create_draft,
        True,
    ),
    Tool(
        "create_job",
        "Start one 9:16 narrated video. Counts against the account's quota. Check with the user before starting one "
        "they did not clearly ask for.",
        CreateJob,
        _create_job,
        True,
    ),
    Tool("get_draft", "One draft with its full script.", DraftRef, _get_draft),
    Tool("get_job", "One job: status, progress, error and result.", JobRef, _get_job),
    Tool("list_drafts", "This account's drafts, newest first.", ListDrafts, _list_drafts),
    Tool("list_jobs", "This account's jobs, newest first.", ListJobs, _list_jobs),
    Tool("list_templates", "The video templates this server offers.", Nothing, _list_templates),
    Tool("list_voices", "The narrator voices this account can use.", Nothing, _list_voices),
    Tool(
        "render_draft",
        "Start the video of a draft. Counts against the account's quota.",
        RenderDraft,
        _render_draft,
        True,
    ),
    Tool("update_draft", "Change a draft's title or script.", UpdateDraft, _update_draft),
    Tool(
        "write_script",
        "Write narration for a topic without starting a video. Nothing is stored.",
        WriteScript,
        _write_script,
        True,
    ),
)
_BY_NAME = {t.name: t for t in TOOLS}


def definitions() -> list[dict]:
    """The tool list in the API's shape."""
    return [{"name": t.name, "description": t.description, "input_schema": t.params.model_json_schema()} for t in TOOLS]


def is_paid(name: str) -> bool:
    tool = _BY_NAME.get(name)
    return tool is not None and tool.paid


def _plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _problem(exc: ValidationError) -> str:
    # Never echo the input: the error goes back to the model and into stored history.
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())


def execute(
    settings: Settings, name: str, raw: Any, tenant_id: uuid.UUID, run_id: uuid.UUID, tool_use_id: str
) -> tuple[str, bool]:
    """Run one tool call. Returns (text for the model, is_error). A failed tool is the model's to explain, so nothing
    a tool does can raise past here."""
    tool = _BY_NAME.get(name)
    ok = False
    try:
        if tool is None:
            return "error: there is no such tool", True
        try:
            params = tool.params.model_validate(raw)
            with session_scope() as db:
                result = tool.handler(Context(tenant_id, run_id, tool_use_id, db), params)
                text = json.dumps({"untrusted_data": _plain(result)}, ensure_ascii=False, default=str)
        except ValidationError as exc:
            return f"error: invalid arguments: {_problem(exc)}", True
        except HTTPException as exc:
            return f"error: {exc.status_code}: {json.dumps(exc.detail, default=str)}", True
        except Exception:
            log.exception("agent tool %s failed", name)
            return "error: this action failed on the server", True
        ok = True
        limit = settings.agent_max_tool_result_chars
        return (text if len(text) <= limit else text[:limit] + "...[cut]"), False
    finally:
        audit("agent.tool", run_id=str(run_id), tool=name[:64] if tool else "unknown", ok=ok)
