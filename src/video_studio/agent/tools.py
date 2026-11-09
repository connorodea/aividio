"""What the agent can do. Each tool calls the same route function the HTTP API runs, so tenant checks, quotas, research
guardrails and idempotency apply unchanged. The tenant comes from the run, never from the model: no tool has a
tenant, key, URL or shell parameter, and unknown arguments are refused. What a tool returns can quote text written by
anyone, so it reaches the model marked as untrusted data.

A tool that destroys or stops something, or publishes, needs a grant the user gave through the API. The model has no
tool that can give one, and the grant is read when the tool is called, so taking it back works at once. Download links
are never returned: they are bearer capabilities, and this text goes to the model provider and into stored history.

A tool's mode says when the run stops to ask the user first: auto never, ask every time, check_first once per
conversation. Only the API sets a mode, and the arguments the user approves are the ones that run.

A note outlives its conversation, so text that fools an unattended run must not get into later ones: tools that change
notes refuse to run when no user is there."""

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select

from video_studio import api, caption_api, draft_api, upload_api
from video_studio.agent import costs
from video_studio.agent.grader import Brief
from video_studio.caption_pipeline import CaptionOptions, ManualBroll
from video_studio.config import Settings, get_settings
from video_studio.db import AgentAction, AgentConversation, AgentOutcome, AgentRun, session_scope, utcnow
from video_studio.draft_api import ScriptStyle
from video_studio.edits import CaptionEdit, EditRequest
from video_studio.observability import audit
from video_studio.timeline import CaptionStyle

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
    voiceover_upload_id: uuid.UUID | None = Field(default=None, description="a ready audio upload to narrate with")
    speed: float | None = Field(default=None, ge=0.7, le=1.3)
    visuals: Literal["ai", "stock"] | None = None
    transition: str = Field(default="auto", description="a name from list_transitions")
    effects: bool = True
    caption_style: str | None = Field(default=None, description="an id from list_caption_styles")
    caption_font: uuid.UUID | None = Field(default=None, description="an id from list_caption_fonts")
    caption_emoji: bool | None = Field(default=None, description="icons on key words; left out, the style decides")
    channel_id: uuid.UUID | None = Field(default=None, description="a channel profile id; fills options left out")
    preset_id: uuid.UUID | None = Field(default=None, description="a preset id; fills options left out")
    brand_kit_id: uuid.UUID | None = Field(default=None, description="a brand kit id; fills options left out")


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
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None


class BatchRef(_Params):
    batch_id: uuid.UUID


class ExperimentRef(_Params):
    experiment_id: uuid.UUID


class ListUploads(_Params):
    limit: int = Field(default=10, ge=1, le=20)


class UploadRef(_Params):
    upload_id: uuid.UUID


class BrollCutaway(_Params, ManualBroll):
    pass


class CaptionUpload(_Params):
    upload_id: uuid.UUID
    style: str | None = Field(default=None, description="an id from list_caption_styles")
    remove_silences: bool = True
    silence_threshold_ms: int = Field(default=400, ge=200, le=3000, description="pauses at least this long are cut")
    silence_pace: Literal["natural", "fast", "extra_fast"] | None = Field(
        default=None, description="pause pace preset; overrides silence_threshold_ms"
    )
    remove_fillers: bool = True
    remove_bad_takes: bool | None = Field(
        default=None, description="cut abandoned takes and keep the last; left out, follows remove_fillers"
    )
    zoom: bool = True
    zoom_style: Literal["smooth", "linear", "expo", "crash", "pulse", "drift"] = "smooth"
    hook_title: bool = True
    hook_text: str | None = Field(default=None, max_length=80)
    hook_template: str = Field(default="card", description="card, banner, bold or slide")
    language: str | None = Field(default=None, description="ISO 639-1 code; left out, it is detected")
    aspect: Literal["9:16", "4:5", "1:1", "16:9", "original"] = "9:16"
    broll_frequency: int = Field(
        default=0, ge=0, le=100, description="percent of the video covered by stock B-roll; 0 is off"
    )
    broll_layout: Literal["full", "rounded", "split-50", "split-35", "pip-tr", "pip-br"] = "full"
    broll_manual: list[BrollCutaway] = Field(
        default_factory=list, max_length=50, description="cutaways placed by hand; they win over automatic ones"
    )


class CaptionChange(_Params):
    index: int = Field(ge=0, description="a caption's index from get_captions")
    text: str | None = None
    start_ms: int | None = None
    duration_ms: int | None = Field(default=None, ge=1)


class CaptionLook(_Params, CaptionStyle):
    pass


class EditJob(_Params):
    job_id: uuid.UUID
    captions: list[CaptionChange] = Field(min_length=1, max_length=100)
    caption_style: CaptionLook | None = Field(
        default=None, description="a new look for every caption: colours as #RRGGBB or #RRGGBBAA, size, position"
    )


class ExportJob(_Params):
    job_id: uuid.UUID
    preset: Literal["vertical", "square", "landscape"]


class PurgeJob(_Params):
    job_id: uuid.UUID
    confirm_downloaded: Literal[True] = Field(description="only true when the user said they saved the video")


class ScheduleRef(_Params):
    schedule_id: uuid.UUID


class CreateSchedule(_Params):
    name: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=8000, description="what to do each time; this is all the run is told")
    mode: Literal["cron", "continuous"] = "cron"
    cron: str | None = Field(
        default=None, max_length=100, description="mode cron: minute hour day-of-month month day-of-week; 0 is Sunday"
    )
    time_zone: str | None = Field(
        default=None, max_length=64, description="mode cron: IANA name, such as America/Denver; ask the user if unsure"
    )
    missed_policy: Literal["skip", "run_once"] = "skip"
    delay_seconds: int | None = Field(default=None, gt=0, description="mode continuous: seconds to wait after each run")
    max_runs: int | None = Field(default=None, gt=0, description="mode continuous: stop after this many runs")


class FontRef(_Params):
    font_id: uuid.UUID


class Analytics(_Params):
    days: int = Field(default=30, ge=1, le=365)


class Remember(_Params):
    text: str = Field(min_length=1, max_length=300, description="one short preference the user asked you to keep")


class NoteRef(_Params):
    note_id: uuid.UUID


class SetOutcome(Brief):
    job_id: uuid.UUID = Field(description="the job to check when it finishes; it can still be running")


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


def _delete_draft(c: Context, p: DraftRef) -> dict:
    draft_api.delete_draft(p.draft_id, c.tenant_id, c.db)
    return {"deleted": str(p.draft_id)}


def _render_draft(c: Context, p: RenderDraft) -> api.JobOut:
    body = draft_api.DraftRender(**p.model_dump(exclude={"draft_id"}, exclude_unset=True))
    return draft_api.render_draft(p.draft_id, body, c.tenant_id, c.db)


def _list_uploads(c: Context, p: ListUploads) -> list[upload_api.UploadOut]:
    return upload_api.list_uploads(c.tenant_id, c.db, limit=p.limit)


def _get_upload(c: Context, p: UploadRef) -> upload_api.UploadOut:
    return upload_api.get_upload(p.upload_id, c.tenant_id, c.db)


def _delete_upload(c: Context, p: UploadRef) -> upload_api.UploadOut:
    return upload_api.delete_upload(p.upload_id, c.tenant_id, c.db)


def _caption_upload(c: Context, p: CaptionUpload) -> api.JobOut:
    raw = p.model_dump(mode="json", exclude={"upload_id"}, exclude_unset=True)
    if raw.get("style") is None:
        raw.pop("style", None)
    options = CaptionOptions(**raw)
    body = api.JobCreate(source_upload_id=p.upload_id, captions=options)
    return api.create_job(body, c.tenant_id, c.db, c.idempotency_key)


def _get_captions(c: Context, p: JobRef) -> list[dict]:
    _, timeline = api._finished_timeline(c.db, c.tenant_id, p.job_id)
    return [
        {"index": i, "text": cue.text, "start_ms": cue.start_ms, "duration_ms": cue.duration_ms}
        for i, cue in enumerate(timeline.captions())
    ]


def _edit_job(c: Context, p: EditJob) -> api.JobOut:
    edits = [CaptionEdit(**e.model_dump(exclude_unset=True)) for e in p.captions]
    look = CaptionStyle(**p.caption_style.model_dump()) if p.caption_style else None
    return api.edit_job(p.job_id, EditRequest(captions=edits, caption_style=look), c.tenant_id, c.db)


def _export_job(c: Context, p: ExportJob) -> api.JobOut:
    return api.export_job(p.job_id, api.ExportRequest(preset=p.preset), c.tenant_id, c.db)


def _cancel_job(c: Context, p: JobRef) -> api.JobOut:
    return api.cancel_job(p.job_id, c.tenant_id, c.db)


def _purge_job(c: Context, p: PurgeJob) -> api.JobOut:
    return api.purge_job(p.job_id, api.PurgeRequest(confirm_downloaded=p.confirm_downloaded), c.tenant_id, c.db)


def _list_job_files(c: Context, p: JobRef) -> list[str]:
    return sorted(api.job_files(p.job_id, c.tenant_id, c.db).files)


def _list_schedules(c: Context, _p: Nothing) -> Any:
    from video_studio import agent_schedule_api as schedule_api

    return schedule_api.list_schedules(c.tenant_id, c.db, limit=50)


def _create_schedule(c: Context, p: CreateSchedule) -> Any:
    from video_studio import agent_schedule_api as schedule_api

    # Grants and spending limits are not parameters: only the user can give a schedule those, through the API.
    return schedule_api.create_schedule(schedule_api.ScheduleCreate(**p.model_dump()), c.tenant_id, c.db)


def _pause_schedule(c: Context, p: ScheduleRef) -> Any:
    from video_studio import agent_schedule_api as schedule_api

    return schedule_api.pause_schedule(p.schedule_id, c.tenant_id, c.db)


def _resume_schedule(c: Context, p: ScheduleRef) -> Any:
    from video_studio import agent_schedule_api as schedule_api

    return schedule_api.resume_schedule(p.schedule_id, c.tenant_id, c.db)


def _cancel_schedule(c: Context, p: ScheduleRef) -> Any:
    from video_studio import agent_schedule_api as schedule_api

    return schedule_api.cancel_schedule(p.schedule_id, c.tenant_id, c.db)


def _list_caption_styles(c: Context, _p: Nothing) -> list[dict]:
    # The full catalog (style blobs, preview urls) outgrows agent_max_tool_result_chars; the model only picks an id.
    keep = ("id", "name", "description", "animation")
    return [{k: s[k] for k in keep if k in s} for s in caption_api.caption_styles(c.tenant_id)]


def _list_caption_fonts(c: Context, _p: Nothing) -> list[caption_api.CaptionFontOut]:
    return caption_api.list_caption_fonts(c.tenant_id, c.db)


def _delete_caption_font(c: Context, p: FontRef) -> caption_api.CaptionFontOut:
    return caption_api.delete_caption_font(p.font_id, c.tenant_id, c.db)


def _list_transitions(c: Context, _p: Nothing) -> list[dict]:
    return api.transitions(c.tenant_id)


def _list_visuals(c: Context, _p: Nothing) -> dict:
    return api.visuals(c.tenant_id)


def _get_batch(c: Context, p: BatchRef) -> api.BatchOut:
    return api.get_batch(p.batch_id, c.tenant_id, c.db)


def _get_experiment(c: Context, p: ExperimentRef) -> dict:
    return api.get_experiment(p.experiment_id, c.tenant_id, c.db)


def _get_costs(c: Context, _p: Nothing) -> dict:
    return costs.tenant_month(c.db, c.tenant_id, None, utcnow())


def _get_analytics(c: Context, p: Analytics) -> dict:
    return api.analytics(c.tenant_id, c.db, days=p.days)


def _get_account(c: Context, _p: Nothing) -> dict:
    return api.account(c.tenant_id, c.db)


def _get_recommendation(c: Context, _p: Nothing) -> dict:
    return api.get_recommendation(c.tenant_id, c.db)


def _remember(c: Context, p: Remember) -> Any:
    from video_studio import agent_memory_api as memory_api

    return memory_api.add_note(c.db, c.tenant_id, p.text, "agent", c.run_id)


def _set_outcome(c: Context, p: SetOutcome) -> dict:
    settings = get_settings()
    job = api.get_job(p.job_id, c.tenant_id, c.db)
    run = c.db.get(AgentRun, c.run_id)
    # A revision's video is followed by the server. A new outcome here would start the revision count again.
    if c.db.scalar(select(AgentOutcome.id).where(AgentOutcome.revision_run_id == c.run_id).limit(1)):
        raise HTTPException(409, "this run is a revision: the server already checks the video it makes")
    row = c.db.scalar(
        select(AgentOutcome).where(AgentOutcome.conversation_id == run.conversation_id, AgentOutcome.job_id == job.id)
    )
    if row is None:
        waiting = c.db.scalar(
            select(func.count())
            .select_from(AgentOutcome)
            .where(AgentOutcome.tenant_id == c.tenant_id, AgentOutcome.finished_at.is_(None))
        )
        if waiting >= settings.agent_outcome_max_open_per_tenant:
            raise HTTPException(429, "this account has too many videos waiting for a check")
        row = AgentOutcome(
            tenant_id=c.tenant_id,
            conversation_id=run.conversation_id,
            run_id=c.run_id,
            job_id=job.id,
            brief=p.model_dump(mode="json", exclude={"job_id"}),
            max_revisions=settings.agent_outcome_max_revisions,
        )
        c.db.add(row)
        c.db.flush()
    return {"outcome_id": str(row.id), "status": row.status, "max_revisions": row.max_revisions}


def _forget_note(c: Context, p: NoteRef) -> Any:
    from video_studio import agent_memory_api as memory_api

    return memory_api.delete_note(p.note_id, c.tenant_id, c.db)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: type[_Params]
    handler: Callable[[Context, Any], Any]
    paid: bool = False  # starts a video or a paid script call
    needs_grant: bool = False  # destroys, stops or publishes something
    needs_user: bool = False  # refused on a run nobody is watching, such as a schedule's


# Sorted and fixed, so the prompt's prefix stays byte-identical between calls and can be cached.
_TOOLS = (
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
    Tool(
        "list_uploads",
        "This account's uploaded files, newest first. Only the user can upload a file, from the dashboard or the API.",
        ListUploads,
        _list_uploads,
    ),
    Tool("get_upload", "One upload: status, size, length and any error.", UploadRef, _get_upload),
    Tool(
        "caption_upload",
        "Start a captioned, cut version of a ready video upload. Counts against the account's quota.",
        CaptionUpload,
        _caption_upload,
        True,
    ),
    Tool("get_captions", "A finished video's captions, with the index edit_job needs.", JobRef, _get_captions),
    Tool(
        "edit_job",
        "Change a finished video's captions: words, timing, or with caption_style the look of all of them. Name at "
        "least one caption, with its present words if only the look changes. Makes a new video and keeps the old one. "
        "Counts against the quota.",
        EditJob,
        _edit_job,
        True,
    ),
    Tool(
        "export_job",
        "Make a finished video in another shape as a new video. Counts against the quota.",
        ExportJob,
        _export_job,
        True,
    ),
    Tool(
        "list_job_files",
        "The names of a finished job's files. You get no links: the user downloads files from the dashboard.",
        JobRef,
        _list_job_files,
    ),
    Tool("list_caption_styles", "The caption styles this server offers.", Nothing, _list_caption_styles),
    Tool("list_caption_fonts", "The caption fonts this account uploaded.", Nothing, _list_caption_fonts),
    Tool("list_transitions", "The scene transitions this server offers.", Nothing, _list_transitions),
    Tool("list_visuals", "The visuals choices for a video, the default, and what each costs.", Nothing, _list_visuals),
    Tool("get_batch", "One batch of videos the user started: each job and the totals.", BatchRef, _get_batch),
    Tool(
        "get_experiment",
        "One template experiment the user started: its videos and the numbers recorded for them.",
        ExperimentRef,
        _get_experiment,
    ),
    Tool("get_analytics", "Job counts, render times and failures over a number of days.", Analytics, _get_analytics),
    Tool("get_costs", "This month's Claude and video provider spending on this account.", Nothing, _get_costs),
    Tool("get_account", "This account's plan, limits and usage this period.", Nothing, _get_account),
    Tool("get_recommendation", "The template this account's experiments favour.", Nothing, _get_recommendation),
    Tool(
        "list_schedules",
        "This account's schedules: when each runs next and any reason it paused.",
        Nothing,
        _list_schedules,
    ),
    Tool(
        "pause_schedule", "Stop a schedule from starting more runs until it is resumed.", ScheduleRef, _pause_schedule
    ),
    Tool(
        "create_schedule",
        "Run a prompt at set times, or again and again up to max_runs with mode continuous. "
        "Each run spends from the budget and can start videos, so say what it will do.",
        CreateSchedule,
        _create_schedule,
        needs_grant=True,
    ),
    Tool("resume_schedule", "Start a paused schedule again.", ScheduleRef, _resume_schedule, needs_grant=True),
    Tool("cancel_schedule", "Stop a schedule for good.", ScheduleRef, _cancel_schedule, needs_grant=True),
    Tool("cancel_job", "Stop a queued or running job. It cannot be resumed.", JobRef, _cancel_job, needs_grant=True),
    Tool(
        "purge_job",
        "Delete a finished job's video and files for good, after the user said they saved it.",
        PurgeJob,
        _purge_job,
        needs_grant=True,
    ),
    Tool("delete_upload", "Delete an uploaded file for good.", UploadRef, _delete_upload, needs_grant=True),
    Tool(
        "delete_draft", "Delete a draft for good. Its video, if any, stays.", DraftRef, _delete_draft, needs_grant=True
    ),
    Tool("delete_caption_font", "Delete an uploaded caption font.", FontRef, _delete_caption_font, needs_grant=True),
    Tool(
        "set_outcome",
        "Have the server check a video when it finishes, against what the user asked for: length, shape, audio, "
        "captions and words they must hear. If it fails, the server asks you for a new video, a set number of times.",
        SetOutcome,
        _set_outcome,
    ),
    Tool(
        "remember",
        "Keep a short preference for this account's later conversations, when the user asks you to.",
        Remember,
        _remember,
        needs_user=True,
    ),
    Tool(
        "forget_note",
        "Delete a kept note by its id, when the user asks you to.",
        NoteRef,
        _forget_note,
        needs_grant=True,
        needs_user=True,
    ),
)
TOOLS = tuple(sorted(_TOOLS, key=lambda t: t.name))
_BY_NAME = {t.name: t for t in TOOLS}


def definitions() -> list[dict]:
    """The tool list in the API's shape."""
    return [{"name": t.name, "description": t.description, "input_schema": t.params.model_json_schema()} for t in TOOLS]


def is_paid(name: str) -> bool:
    tool = _BY_NAME.get(name)
    return tool is not None and tool.paid


def grantable() -> list[str]:
    return [t.name for t in TOOLS if t.needs_grant]


def needs_user_present(name: str) -> bool:
    tool = _BY_NAME.get(name)
    return tool is not None and tool.needs_user


def needs_answer(name: str, modes: dict, approved: list) -> bool:
    mode = modes.get(name, "auto")
    return mode == "ask" or (mode == "check_first" and name not in approved)


def _plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _problem(exc: ValidationError) -> str:
    # Never echo the input: the error goes back to the model and into stored history.
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())


# Option values safe to keep in the audit log. Anything else that is text is reduced to its length, because the model
# chooses these strings and a user can paste anything into a chat. Everything else is denied by default.
_AUDIT_WORDS = {
    "template",
    "visuals",
    "transition",
    "caption_style",
    "preset",
    "style",
    "language",
    "silence_pace",
    "zoom_style",
    "hook_template",
    "broll_layout",
    "layout",
}
_AUDIT_WORD = re.compile(r"[a-z0-9_-]{1,40}")


def _audit_value(field: str, value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {k: _audit_value(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_audit_value(field, v) for v in value]
    if isinstance(value, str) and field in _AUDIT_WORDS and _AUDIT_WORD.fullmatch(value):
        return value
    return f"<text, {len(value)} characters>" if isinstance(value, str) else "<other>"


def _granted(tenant_id: uuid.UUID, run_id: uuid.UUID) -> list[str]:
    with session_scope() as db:
        return (
            db.scalar(
                select(AgentConversation.granted_tools)
                .join(AgentRun, AgentRun.conversation_id == AgentConversation.id)
                .where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id)
            )
            or []
        )


def _begin_action(
    tenant_id: uuid.UUID, run_id: uuid.UUID, tool: str, outcome: str, arguments: dict | None, tool_use_id: str
) -> uuid.UUID:
    with session_scope() as db:
        conversation_id = db.scalar(select(AgentRun.conversation_id).where(AgentRun.id == run_id))
        action = AgentAction(
            conversation_id=conversation_id,
            run_id=run_id,
            tenant_id=tenant_id,
            tool=tool,
            outcome=outcome,
            arguments=arguments,
            tool_use_id=tool_use_id[:200],
        )
        db.add(action)
        db.flush()
        return action.id


def _end_action(action_id: uuid.UUID, outcome: str, status_code: int | None, job_id: uuid.UUID | None) -> None:
    with session_scope() as db:
        action = db.get(AgentAction, action_id)
        action.outcome, action.status_code, action.finished_at = outcome, status_code, utcnow()
        action.job_id = job_id


def _run_tool(
    settings: Settings, tool: Tool, params: _Params, tenant_id: uuid.UUID, run_id: uuid.UUID, tool_use_id: str
) -> tuple[str, str, int | None, uuid.UUID | None]:
    """Returns (text for the model, outcome, status code, the job a paid tool started)."""
    try:
        with session_scope() as db:
            result = tool.handler(Context(tenant_id, run_id, tool_use_id, db), params)
            text = json.dumps({"untrusted_data": _plain(result)}, ensure_ascii=False, default=str)
            job_id = result.id if tool.paid and isinstance(result, api.JobOut) else None
    except ValidationError as exc:
        return f"error: invalid arguments: {_problem(exc)}", "invalid", None, None
    except HTTPException as exc:
        return f"error: {exc.status_code}: {json.dumps(exc.detail, default=str)}", "refused", exc.status_code, None
    except Exception:
        log.exception("agent tool %s failed", tool.name)
        return "error: this action failed on the server", "failed", None, None
    limit = settings.agent_max_tool_result_chars
    return (text if len(text) <= limit else text[:limit] + "...[cut]"), "ok", None, job_id


def refuse(name: str, raw: Any, tenant_id: uuid.UUID, run_id: uuid.UUID, tool_use_id: str, answered: bool) -> str:
    """Record a call the user said no to, or could not be asked about because nobody is there. Nothing runs."""
    tool = _BY_NAME.get(name)
    if tool is None:  # the model made up a name, so nothing could have run
        return f"error: there is no tool named {name[:64]}."
    outcome = "declined" if answered else "denied"
    try:
        arguments = _audit_value("", tool.params.model_validate(raw).model_dump(exclude_unset=True))
    except ValidationError:
        arguments = None
    _begin_action(tenant_id, run_id, tool.name, outcome, arguments, tool_use_id)
    audit("agent.tool", run_id=str(run_id), tool=tool.name, ok=False, outcome=outcome)
    if answered:
        return f"error: the user said no to this {tool.name} call. Do not try it again unless they ask."
    if tool.needs_user:
        return f"error: {tool.name} works only when the user is in the conversation, so it did not run."
    return f"error: {tool.name} must ask the user first and nobody is here to answer, so it did not run."


def execute(
    settings: Settings,
    name: str,
    raw: Any,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    tool_use_id: str,
    approved: bool = False,
) -> tuple[str, bool]:
    """Run one tool call. Returns (text for the model, is_error). A failed tool is the model's to explain, so nothing
    a tool does can raise past here. The audit row is committed before the action, so a destructive action is never
    unrecorded and a worker that dies mid-action leaves `started`. `approved` means the user said yes to this tool
    through the API, which counts as a grant for this call."""
    tool = _BY_NAME.get(name)
    label = tool.name if tool else "unknown"  # the model chose `name`, so an unknown one is not kept
    outcome = "failed"
    try:
        if tool is None:
            outcome = "unknown_tool"
            _begin_action(tenant_id, run_id, label, outcome, None, tool_use_id)
            return "error: there is no such tool", True
        try:
            params = tool.params.model_validate(raw)
        except ValidationError as exc:
            outcome = "invalid"
            _begin_action(tenant_id, run_id, label, outcome, None, tool_use_id)
            return f"error: invalid arguments: {_problem(exc)}", True
        arguments = _audit_value("", params.model_dump(exclude_unset=True))
        if tool.needs_grant and not approved and tool.name not in _granted(tenant_id, run_id):
            outcome = "denied"
            _begin_action(tenant_id, run_id, label, outcome, arguments, tool_use_id)
            return (
                f"error: {tool.name} needs the user's permission and does not have it. You cannot give it. Tell the "
                "user what you wanted to do, and that they can allow this action for this conversation.",
                True,
            )
        action_id = _begin_action(tenant_id, run_id, label, "started", arguments, tool_use_id)
        text, outcome, status_code, job_id = _run_tool(settings, tool, params, tenant_id, run_id, tool_use_id)
        try:
            _end_action(action_id, outcome, status_code, job_id)
        except Exception:
            log.exception("agent action %s could not be closed", action_id)  # it stays `started`: the truth is unknown
        return text, outcome != "ok"
    except Exception:
        log.exception("agent tool %s failed", label)
        return "error: this action failed on the server", True
    finally:
        audit("agent.tool", run_id=str(run_id), tool=label, ok=outcome == "ok", outcome=outcome)
