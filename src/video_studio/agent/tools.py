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
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, WithJsonSchema
from sqlalchemy import func, select

from video_studio import (
    api,
    asset_api,
    caption_api,
    creative_batch_api,
    creative_element_api,
    creative_render_api,
    draft_api,
    format_service,
    intel_api,
    intel_service,
    reference_service,
    retention_timeline_api,
    storyboard_api,
    studio_api,
    upload_api,
    youtube_analytics_api,
)
from video_studio.agent import costs
from video_studio.agent.grader import Brief
from video_studio.caption_pipeline import CaptionOptions, ManualBroll
from video_studio.config import Settings, get_settings
from video_studio.creative_render_job import RenderRequest
from video_studio.db import AgentAction, AgentConversation, AgentOutcome, AgentRun, session_scope, utcnow
from video_studio.draft_api import ScriptStyle
from video_studio.edits import CaptionEdit, EditRequest
from video_studio.graphics.creative_spec import Identifier
from video_studio.observability import audit
from video_studio.studio import editing_workflow as editing
from video_studio.studio import textedit
from video_studio.studio import transcript as studio_transcript
from video_studio.studio import usage as studio_usage
from video_studio.studio.jobs import WHISPER_MODELS
from video_studio.studio.soundtrack import Soundtrack
from video_studio.studio.visuals import BrollPlacement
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
    visual_style: str | None = Field(
        default=None, min_length=2, max_length=64, description="built-in visual style slug or custom style id"
    )
    quality_tier: Literal["standard", "high", "ultra"] | None = Field(
        default=None, description="fal.ai model quality tier: standard, high, or ultra"
    )
    transition: str = Field(default="auto", description="a name from list_transitions")
    effects: bool = True
    music: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$",
        description="background music track id or 'none' to disable music",
    )
    caption_style: str | None = Field(default=None, description="an id from list_caption_styles")
    caption_font: uuid.UUID | None = Field(default=None, description="an id from list_caption_fonts")
    caption_emoji: bool | None = Field(default=None, description="icons on key words; left out, the style decides")
    channel_id: uuid.UUID | None = Field(default=None, description="a channel profile id; fills options left out")
    preset_id: uuid.UUID | None = Field(default=None, description="a preset id; fills options left out")
    brand_kit_id: uuid.UUID | None = Field(default=None, description="a brand kit id; fills options left out")
    brand_kit: uuid.UUID | Literal["default"] | None = Field(
        default=None, description="a brand kit id or 'default' for the tenant default kit"
    )
    character_id: uuid.UUID | None = Field(
        default=None, description="a trained consistent character id to reuse across scenes"
    )
    scene_media_ids: list[uuid.UUID] | None = Field(
        default=None, min_length=1, max_length=40, description="tenant media library IDs to use as scene visuals"
    )
    music_media_id: uuid.UUID | None = Field(default=None, description="tenant media library music track ID")
    logo_media_id: uuid.UUID | None = Field(default=None, description="tenant media library RGBA logo watermark ID")
    logo_corner: Literal["top-left", "top-right", "bottom-left", "bottom-right"] = "top-right"
    music_gain_db: float | None = Field(default=None, ge=-48.0, le=0.0, allow_inf_nan=False)
    music_duck: bool | None = None
    research_mode: Literal["auto", "researched"] | None = Field(
        default=None,
        description="'researched' runs fact-sheet citation and claim verification on any non-medical topic",
    )
    lower_thirds: list[api.LowerThirdSpec] = Field(
        default_factory=list,
        max_length=20,
        description="timed brand-kit lower-third nameplate overlays",
    )


class Nothing(_Params):
    pass


class ListCaptionStyles(_Params):
    limit: int | None = Field(default=None, ge=1, le=200, description="maximum number of styles to return")
    offset: int = Field(default=0, ge=0, description="number of styles to skip for pagination")


class DraftStoryboard(_Params):
    title: str = Field(min_length=1, max_length=200)
    brief: str | None = Field(default=None, min_length=3, max_length=5000)
    script: str | None = Field(default=None, min_length=20, max_length=5000)
    target_duration_ms: int | None = Field(default=None, ge=1000, le=1_800_000)
    speaker: str = Field(default="Narrator", min_length=1, max_length=120)
    caption_style: str = Field(default="bounce", min_length=1, max_length=64)
    music_bpm: float = Field(default=116.0, ge=40.0, le=240.0)
    duck_to_pct: float = Field(default=25.0, ge=0.0, le=100.0)


class StoryboardRef(_Params):
    storyboard_id: uuid.UUID


class ListStoryboards(_Params):
    limit: int = Field(default=10, ge=1, le=50)


class CompileStoryboard(_Params):
    storyboard_id: uuid.UUID
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    narration_mode: Literal["espeak", "tone", "silent"] = "espeak"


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
    visual_style: str | None = Field(
        default=None, min_length=2, max_length=64, description="built-in visual style slug or custom style id"
    )
    quality_tier: Literal["standard", "high", "ultra"] | None = Field(
        default=None, description="fal.ai model quality tier: standard, high, or ultra"
    )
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
    niche: str | None = Field(default=None, max_length=200, description="channel/topic niche used when style='auto'")
    remove_silences: bool = True
    silence_threshold_ms: int = Field(default=400, ge=200, le=3000, description="pauses at least this long are cut")
    silence_pace: Literal["natural", "fast", "extra_fast"] | None = Field(
        default=None, description="pause pace preset; overrides silence_threshold_ms"
    )
    remove_fillers: bool = True
    filler_words: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="extra single-word or multi-word filler phrases to remove for this video",
    )
    replace_default_fillers: bool = Field(
        default=False,
        description="when true, remove only filler_words instead of the language's built-in fillers",
    )
    filler_language: str | None = Field(
        default=None,
        pattern=r"^[a-zA-Z]{2,3}(?:[-_][a-zA-Z0-9]{2,8})?$",
        description="language tag for built-in filler list; defaults to detected or requested language",
    )
    max_phrase_gap_ms: int = Field(
        default=300,
        ge=0,
        le=2000,
        description="max inter-word gap in ms for multi-word filler phrases",
    )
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
    broll_layout_cycle: list[str] | None = Field(
        default=None,
        max_length=20,
        description="optional per-insert layout cycle for automatic B-roll (e.g. ['cover', 'split_50_50', 'pip'])",
    )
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
    preset: Literal["vertical", "portrait", "portrait45", "square", "landscape"] = "vertical"
    fps: Literal[30, 60] = 30
    resolution: Literal["1080p", "1440p", "2160p"] = "1080p"
    include_gif: bool = False
    include_greenscreen_captions: bool = False
    chroma_hex: str = Field(default="#00FF00", pattern=r"^#[0-9A-Fa-f]{6}$")
    gif_width: int = Field(default=540, ge=64, le=1920)
    gif_fps: int = Field(default=15, ge=1, le=30)
    gif_max_duration_ms: int = Field(default=15_000, gt=0, le=60_000)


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


class ListYouTubeAnalytics(_Params):
    video_format: Literal["short", "long_form"] | None = None
    job_id: uuid.UUID | None = None
    publication_id: uuid.UUID | None = None
    channel_profile_id: uuid.UUID | None = None
    period_start: date | None = None
    period_end: date | None = None
    limit: int = Field(default=50, ge=1, le=500)


class YouTubeAnalyticsSummaryQuery(_Params):
    channel_profile_id: uuid.UUID | None = None
    period_start: date | None = None
    period_end: date | None = None


class YouTubeAnalyticsRecordRef(_Params):
    record_id: uuid.UUID


class RetentionFormatSpecRef(_Params):
    format_key: str = Field(min_length=1, max_length=64)


class ListRetentionTimelineSnapshots(_Params):
    job_id: uuid.UUID | None = None
    publication_id: uuid.UUID | None = None
    format_key: str | None = Field(default=None, min_length=1, max_length=64)
    retention_status: Literal["available", "unavailable"] | None = None
    external_video_id: str | None = Field(default=None, min_length=1, max_length=128)
    limit: int = Field(default=50, ge=1, le=500)


class RetentionTimelineSnapshotRef(_Params):
    snapshot_id: uuid.UUID


class Remember(_Params):
    text: str = Field(min_length=1, max_length=300, description="one short preference the user asked you to keep")


class NoteRef(_Params):
    note_id: uuid.UUID


class SetOutcome(Brief):
    job_id: uuid.UUID = Field(description="the job to check when it finishes; it can still be running")


class ProjectRef(_Params):
    project_id: uuid.UUID


class StartEditingWorkflow(_Params):
    project_id: uuid.UUID
    brief: str = Field(min_length=3, max_length=4000)
    expected_revision: int = Field(default=0, ge=0)


class GetEditingWorkflow(_Params):
    project_id: uuid.UUID
    stage: Literal["cut", "beat_plan", "look", "motion", "media_sound", "qa"] | None = None


class RecordEditingStage(_Params):
    project_id: uuid.UUID
    stage: editing.StageInput


class ApproveEditingStage(_Params):
    project_id: uuid.UUID
    stage: Literal["look", "motion", "qa"]
    expected_revision: int = Field(ge=1)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    visual_reviewed: bool = False
    audio_listened: bool = False
    lip_sync_reviewed: bool = False


class ListProjects(_Params):
    folder: str | None = Field(default=None, max_length=200, description="only this folder, like /interviews")
    query: str | None = Field(default=None, max_length=200, description="words in a project's name or transcript")
    limit: int = Field(default=10, ge=1, le=20)


class GetTranscript(_Params):
    project_id: uuid.UUID
    edited: bool = Field(default=False, description="the words of the current cut, in the order they play")
    from_word: int = Field(default=0, ge=0, description="where to start: a word number, or with edited a position")
    max_words: int = Field(default=300, ge=1, le=1000)


class EditTranscript(_Params):
    project_id: uuid.UUID
    ops: list[textedit.EditOp] = Field(
        min_length=1, max_length=50, description="word numbers are those of get_transcript"
    )
    label: str | None = Field(default=None, max_length=200, description="a few words saying what this edit is for")


class TranscribeProject(_Params):
    project_id: uuid.UUID
    model: Literal[*WHISPER_MODELS] | None = None
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")


class RenderProject(_Params):
    project_id: uuid.UUID
    aspect: Literal["source", "9:16"] = "source"
    caption_style: str | None = Field(
        default=None, description="an id from list_caption_styles; none draws no captions"
    )
    normalize: bool = True
    soundtrack: Soundtrack | None = None
    broll: list[BrollPlacement] = Field(default_factory=list, max_length=8)
    editing_look_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    editing_workflow_project_id: uuid.UUID | None = None


class AudioEffectsQuery(_Params):
    kind: Literal["music", "sfx"] | None = None
    limit: int = Field(default=50, ge=1, le=100)


class MakeClips(_Params):
    project_id: uuid.UUID
    count: int = Field(default=3, ge=1, le=10)
    caption_style: str | None = "pop"


class CleanAudio(_Params):
    project_id: uuid.UUID
    denoise: bool = True
    eq: bool = True


class Revoice(_Params):
    project_id: uuid.UUID
    from_word: int = Field(ge=0)
    to_word: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=500, description="what to say instead")
    voice: str | None = Field(default=None, description="an id from list_voices; the project's own voice if left out")


class MakeAnimatedVideo(_Params):
    topic: str = Field(min_length=3, max_length=500)
    format: Literal["short_reflection", "short_reflection_vertical", "long_listicle"] = "short_reflection"
    aspect: Literal["16:9", "9:16"] = "16:9"
    name: str | None = Field(default=None, max_length=200)


class UsageDays(_Params):
    days: int = Field(default=30, ge=1, le=366)


# Deep render models duplicate many definitions in the model prompt. Keep the advertised shape small and
# validate against the full REST models before calling a handler.
_RENDER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["library_id", "reference", "format"],
    "properties": {
        "library_id": {"type": "string"},
        "reference": {
            "type": "object",
            "description": "Use the saved design's design_id, revision and SHA-256.",
            "required": ["design_id", "revision", "sha256"],
            "properties": {
                "design_id": {"type": "string"},
                "revision": {"type": "integer"},
                "sha256": {"type": "string"},
            },
        },
        "format": {"enum": ["png", "jpeg", "mp4"]},
        "frame": {"type": "integer", "minimum": 0},
        "transparent": {"type": "boolean"},
        "values": {"type": "object", "description": "Optional canvas and typed design overrides."},
        "audio": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Optional MP4 cues with asset_id, asset_sha256, start_frame, end_frame and gain_db.",
        },
    },
}
_BATCH_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "render", "data_format", "data"],
    "properties": {
        "name": {"type": "string"},
        "render": _RENDER_SCHEMA,
        "data_format": {"enum": ["csv", "json"]},
        "data": {"type": "string"},
        "bindings": {"type": "array", "items": {"type": "string"}, "description": "Entries in SLOT=COLUMN form."},
    },
}


class EstimateCreativeRender(_Params):
    request: Annotated[RenderRequest, WithJsonSchema(_RENDER_SCHEMA)]


class CreativeRender(EstimateCreativeRender):
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[!-~]+$")


class CreativeBatch(_Params):
    request: Annotated[creative_batch_api.BatchInput, WithJsonSchema(_BATCH_SCHEMA)]
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[!-~]+$")


class CreativeBatchPage(_Params):
    limit: int = Field(default=20, ge=1, le=100)
    before: datetime | None = None


class CreativeElementPage(_Params):
    library_id: Identifier | None = None
    offset: int = Field(default=0, ge=0, le=creative_element_api.MAX_REVISIONS_PER_TENANT)
    limit: int = Field(default=25, ge=1, le=50)


class CreativeElementRef(_Params):
    library_id: Identifier
    design_id: Identifier
    revision: creative_element_api.Revision


class ProfileRef(_Params):
    profile_id: uuid.UUID


class ListProfiles(_Params):
    limit: int = Field(default=5, ge=1, le=10)


@dataclass(frozen=True)
class Context:
    tenant_id: uuid.UUID
    run_id: uuid.UUID
    tool_use_id: str
    db: Any
    action_id: uuid.UUID | None = None
    deadline: float | None = None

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
    from video_studio.custom_templates_api import list_templates

    return list_templates(c.tenant_id)


def _list_voices(c: Context, _p: Nothing) -> list[dict]:
    return json.loads(api.list_voices(c.tenant_id, c.db).body)


def _write_script(c: Context, p: WriteScript) -> api.ScriptOut:
    return api.write_script(api.ScriptCreate(topic=p.topic), c.tenant_id, c.db)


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
    return api.export_job(
        p.job_id,
        api.ExportRequest(
            preset=p.preset,
            fps=p.fps,
            resolution=p.resolution,
            include_gif=p.include_gif,
            include_greenscreen_captions=p.include_greenscreen_captions,
            chroma_hex=p.chroma_hex,
            gif_width=p.gif_width,
            gif_fps=p.gif_fps,
            gif_max_duration_ms=p.gif_max_duration_ms,
        ),
        c.tenant_id,
        c.db,
    )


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


def _list_caption_styles(c: Context, p: ListCaptionStyles) -> list[dict]:
    # Compact rows (dropping descriptions) keep the full catalog under agent_max_tool_result_chars,
    # and we additionally cap complete items to the configured budget so JSON is never cut mid-string.
    keep = ("id", "name", "animation")
    all_rows = [{k: s[k] for k in keep if k in s} for s in caption_api.caption_styles(c.tenant_id)]
    end = p.offset + p.limit if p.limit is not None else None
    sliced = all_rows[p.offset : end]
    budget = get_settings().agent_max_tool_result_chars
    fitted: list[dict] = []
    # Account for {"untrusted_data": [...]} wrapper overhead (~24 chars)
    used = 24
    for row in sliced:
        encoded = json.dumps(row, ensure_ascii=False, default=str)
        needed = len(encoded) + (2 if fitted else 0)
        if fitted and used + needed > budget:
            break
        fitted.append(row)
        used += needed
    return fitted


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


def _list_youtube_analytics(c: Context, p: ListYouTubeAnalytics) -> dict:
    return youtube_analytics_api.list_youtube_analytics(
        c.tenant_id,
        c.db,
        video_format=p.video_format,
        job_id=p.job_id,
        publication_id=p.publication_id,
        channel_profile_id=p.channel_profile_id,
        period_start=p.period_start,
        period_end=p.period_end,
        limit=p.limit,
    )


def _get_youtube_analytics_summary(c: Context, p: YouTubeAnalyticsSummaryQuery) -> dict:
    return youtube_analytics_api.get_youtube_analytics_summary(
        c.tenant_id,
        c.db,
        channel_profile_id=p.channel_profile_id,
        period_start=p.period_start,
        period_end=p.period_end,
    )


def _get_youtube_job_analytics(c: Context, p: JobRef) -> dict:
    return youtube_analytics_api.get_youtube_job_analytics(p.job_id, c.tenant_id, c.db)


def _get_youtube_analytics_record(c: Context, p: YouTubeAnalyticsRecordRef) -> dict:
    return youtube_analytics_api.get_youtube_analytics_record(p.record_id, c.tenant_id, c.db)


def _get_youtube_analytics_definitions(c: Context, _p: Nothing) -> dict:
    return youtube_analytics_api.get_youtube_analytics_definitions(c.tenant_id)


def _list_retention_format_specs(c: Context, _p: Nothing) -> dict:
    return retention_timeline_api.list_retention_format_specs(c.tenant_id, c.db)


def _get_retention_format_spec(c: Context, p: RetentionFormatSpecRef) -> dict:
    return retention_timeline_api.get_retention_format_spec(p.format_key, c.tenant_id, c.db)


def _list_retention_timeline_snapshots(c: Context, p: ListRetentionTimelineSnapshots) -> dict:
    return retention_timeline_api.list_retention_timeline_snapshots(
        c.tenant_id,
        c.db,
        job_id=p.job_id,
        publication_id=p.publication_id,
        format_key=p.format_key,
        retention_status=p.retention_status,
        external_video_id=p.external_video_id,
        limit=p.limit,
    )


def _get_retention_timeline_snapshot(c: Context, p: RetentionTimelineSnapshotRef) -> dict:
    return retention_timeline_api.get_retention_timeline_snapshot(p.snapshot_id, c.tenant_id, c.db)


def _get_job_retention_timeline(c: Context, p: JobRef) -> dict:
    return retention_timeline_api.get_job_retention_timeline(p.job_id, c.tenant_id, c.db)


def _get_retention_timeline_definitions(c: Context, _p: Nothing) -> dict:
    return retention_timeline_api.get_retention_timeline_definitions(c.tenant_id)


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


def _list_projects(c: Context, p: ListProjects) -> list[dict]:
    rows = studio_api.list_projects(c.tenant_id, c.db, p.folder, False, p.query, p.limit, None)
    return [
        r.model_dump(
            mode="json",
            include={"id", "name", "folder", "kind", "status", "duration_ms", "edited_duration_ms", "words"},
        )
        for r in rows
    ]


def _get_project(c: Context, p: ProjectRef) -> Any:
    return studio_api.get_project(p.project_id, c.tenant_id, c.db)


def _start_editing_workflow(c: Context, p: StartEditingWorkflow) -> Any:
    from video_studio import studio_workflow_api

    body = editing.StartWorkflow(brief=p.brief, expected_revision=p.expected_revision)
    return _editing_summary(studio_workflow_api.start_workflow(p.project_id, body, c.tenant_id, c.db))


def _editing_summary(out, selected: str | None = None) -> dict:
    stages = []
    for item in out.stages:
        record = item.record
        artifact = record["artifact"] if record else {}
        summary = {
            "stage": item.stage,
            "state": item.state,
            "sha256": record["sha256"] if record else None,
            "checks": artifact.get("checks", []),
            "unverified": artifact.get("unverified", []),
            "previews": item.previews,
        }
        if selected == item.stage and record:
            summary["artifact"] = artifact
        stages.append(summary)
    return {
        "id": str(out.id),
        "project_id": str(out.project_id),
        "brief": out.brief,
        "revision": out.revision,
        "stages": stages,
        "next_action": out.next_action,
        "publication_authorized": False,
    }


def _get_editing_workflow(c: Context, p: GetEditingWorkflow) -> Any:
    from video_studio import studio_workflow_api

    return _editing_summary(studio_workflow_api.get_workflow(p.project_id, c.tenant_id, c.db), p.stage)


def _record_editing_stage(c: Context, p: RecordEditingStage) -> Any:
    from video_studio import studio_workflow_api

    return studio_workflow_api.queue_stage(p.project_id, p.stage, c.tenant_id, c.db, c.idempotency_key)


def _approve_editing_stage(c: Context, p: ApproveEditingStage) -> Any:
    from video_studio import studio_workflow_api

    body = editing.Approval(
        expected_revision=p.expected_revision,
        artifact_sha256=p.artifact_sha256,
        visual_reviewed=p.visual_reviewed,
        audio_listened=p.audio_listened,
        lip_sync_reviewed=p.lip_sync_reviewed,
    )
    return _editing_summary(studio_workflow_api.approve_stage(p.project_id, p.stage, body, c.tenant_id, c.db))


def _get_transcript(c: Context, p: GetTranscript) -> dict:
    project = studio_api.owned_project(c.db, c.tenant_id, p.project_id)
    if not project.transcript:
        raise HTTPException(409, "the project has no transcript yet; use transcribe_project")
    from video_studio import edit_ops as eo

    transcript = studio_transcript.Transcript.from_json(project.transcript)
    if p.edited and project.edl:
        numbered = studio_transcript.edited_words(eo.Edl.from_json(project.edl), transcript.words)
    else:
        numbered = list(enumerate(transcript.words))
    page = numbered[p.from_word : p.from_word + p.max_words]
    end = p.from_word + len(page)
    return {
        "project_id": str(project.id),
        "words_total": len(numbered),
        "from": p.from_word,
        "next_from": end if end < len(numbered) else None,
        "text": " ".join(f"[{i}]{w.text}" for i, w in page),
        "start_ms": page[0][1].start_ms if page else None,
        "end_ms": page[-1][1].end_ms if page else None,
    }


def _edit_transcript(c: Context, p: EditTranscript) -> Any:
    return studio_api.apply_edit(
        c.db,
        c.tenant_id,
        p.project_id,
        textedit.TextEditRequest(ops=p.ops, label=p.label),
        "agent",
        agent_run_id=c.run_id,
    )


def _undo_edit(c: Context, p: ProjectRef) -> Any:
    return studio_api.undo_project_edit(c.db, c.tenant_id, p.project_id, agent_run_id=c.run_id)


def _list_edits(c: Context, p: ProjectRef) -> Any:
    return studio_api.list_edits(p.project_id, c.tenant_id, c.db)


def _transcribe_project(c: Context, p: TranscribeProject) -> api.JobOut:
    body = studio_api.TranscribeBody(model=p.model, language=p.language)
    return studio_api.transcribe(p.project_id, body, c.tenant_id, c.db, c.idempotency_key)


def _render_project(c: Context, p: RenderProject) -> api.JobOut:
    body = studio_api.RenderBody(
        aspect=p.aspect,
        caption_style=p.caption_style,
        normalize=p.normalize,
        soundtrack=p.soundtrack,
        broll=p.broll,
        editing_look_sha256=p.editing_look_sha256,
        editing_workflow_project_id=p.editing_workflow_project_id,
    )
    return studio_api.render(p.project_id, body, c.tenant_id, c.db, c.idempotency_key)


def _list_audio_effects(c: Context, p: AudioEffectsQuery) -> list[dict]:
    return studio_api.audio_effects(c.tenant_id, p.kind, p.limit)


def _list_broll_assets(c: Context, _p: Nothing) -> list:
    return asset_api.list_assets(c.tenant_id)


def _make_clips(c: Context, p: MakeClips) -> api.JobOut:
    return studio_api.make_clips(
        p.project_id,
        studio_api.ClipsBody(count=p.count, caption_style=p.caption_style),
        c.tenant_id,
        c.db,
        c.idempotency_key,
    )


def _clean_audio(c: Context, p: CleanAudio) -> api.JobOut:
    return studio_api.cleanup(
        p.project_id, studio_api.CleanupBody(denoise=p.denoise, eq=p.eq), c.tenant_id, c.db, c.idempotency_key
    )


def _revoice(c: Context, p: Revoice) -> api.JobOut:
    body = studio_api.RevoiceBody(from_word=p.from_word, to_word=p.to_word, text=p.text, voice=p.voice)
    return studio_api.revoice(p.project_id, body, c.tenant_id, c.db, c.idempotency_key)


def _make_animated_video(c: Context, p: MakeAnimatedVideo) -> api.JobOut:
    body = studio_api.AnimateBody(topic=p.topic, format=p.format, aspect=p.aspect, name=p.name)
    return studio_api.animate(body, c.tenant_id, c.db, c.idempotency_key)


def _delete_project(c: Context, p: ProjectRef) -> Any:
    return studio_api.delete_project(p.project_id, c.tenant_id, c.db)


def _get_studio_usage(c: Context, p: UsageDays) -> dict:
    return studio_usage.summary(c.db, c.tenant_id, p.days)


def _creative_action(c: Context) -> AgentAction:
    action = c.db.get(AgentAction, c.action_id) if c.action_id is not None else None
    if action is None or action.tenant_id != c.tenant_id or action.run_id != c.run_id:
        raise RuntimeError("missing authorized agent action")
    return action


def _submit_creative_render(c: Context, p: CreativeRender) -> dict:
    action = _creative_action(c)

    def record(job_id: uuid.UUID) -> None:
        action.job_id = job_id

    job = creative_render_api.queue_render(
        c.tenant_id, c.db, p.idempotency_key or c.idempotency_key, p.request, on_admitted=record
    )
    return job.model_dump(mode="json")


def _estimate_creative_render(c: Context, p: EstimateCreativeRender) -> creative_render_api.RenderEstimate:
    return creative_render_api.estimate_render(c.tenant_id, c.db, p.request)


def _list_creative_elements(c: Context, p: CreativeElementPage) -> list[creative_element_api.ElementCatalogEntry]:
    rows = creative_element_api.list_elements(c.tenant_id, c.db, p.library_id, p.offset, p.limit)
    return [creative_element_api.ElementCatalogEntry.model_validate(row.model_dump()) for row in rows]


def _get_creative_element(c: Context, p: CreativeElementRef) -> creative_element_api.ElementCatalogEntry:
    manifest = creative_element_api.export_element(p.library_id, p.design_id, p.revision, c.tenant_id, c.db)
    return creative_element_api.ElementCatalogEntry.model_validate(
        creative_element_api.summarize_element(manifest).model_dump()
    )


def _creative_receipt(batch: creative_batch_api.BatchOut) -> dict:
    return batch.model_dump(mode="json", exclude={"rows"}) | {
        "rows": [
            {"row": row.row, "status": row.status, "job_id": str(row.job.id) if row.job else None, "error": row.error}
            for row in batch.rows
        ]
    }


def _submit_creative_batch(c: Context, p: CreativeBatch) -> dict:
    action = _creative_action(c)

    def record(batch_id: uuid.UUID) -> None:
        action.batch_id = batch_id

    batch = creative_batch_api.queue_batch(
        c.tenant_id,
        c.db,
        p.idempotency_key or c.idempotency_key,
        creative_batch_api.BatchRequest(**p.request.model_dump()),
        on_admitted=record,
    )
    return _creative_receipt(batch)


def _list_creative_batches(c: Context, p: CreativeBatchPage) -> list:
    return creative_batch_api.list_batches(c.tenant_id, c.db, p.limit, p.before)


def _get_creative_batch(c: Context, p: BatchRef) -> dict:
    return _creative_receipt(creative_batch_api.get_batch(p.batch_id, c.tenant_id, c.db))


def _profile_reference(c: Context, p: reference_service.ProfileRequest) -> api.JobOut:
    return intel_api.profile_reference(p, c.tenant_id, c.db, c.idempotency_key)


def _get_reference_profile(c: Context, p: ProfileRef) -> dict:
    result = intel_api.get_reference_profile(p.profile_id, c.tenant_id, c.db)
    data = result.profile.to_dict()
    data["cut_count"] = len(data["cut_times_s"])
    data["cut_times_s"] = data["cut_times_s"][:16]
    if data["chapter_lengths_s"] is not None:
        data["chapter_lengths_s"] = data["chapter_lengths_s"][:12]
    return {"id": str(result.id), "provenance": result.provenance, "profile": data}


def _list_reference_profiles(c: Context, p: ListProfiles) -> list[reference_service.ProfileSummary]:
    return intel_api.list_reference_profiles(c.tenant_id, c.db, p.limit)


def _delete_reference_profile(c: Context, p: ProfileRef) -> dict:
    intel_api.delete_reference_profile(p.profile_id, c.tenant_id, c.db)
    return {"deleted": True, "profile_id": str(p.profile_id)}


def _analyze_reference_format(c: Context, p: format_service.FormatRequest) -> format_service.FormatOut:
    with intel_api._research_errors():
        return format_service.analyze(c.db, get_settings(), c.tenant_id, p, run_id=c.run_id, deadline=c.deadline)


def _get_format_profile(c: Context, p: ProfileRef) -> format_service.FormatOut:
    return intel_api.get_format_profile(p.profile_id, c.tenant_id)


def _list_format_profiles(c: Context, p: ListProfiles) -> list[format_service.FormatSummary]:
    return intel_api.list_format_profiles(c.tenant_id, p.limit)


def _topic_demand(c: Context, p: intel_service.TopicDemandRequest) -> list[intel_service.TopicMeasurement]:
    return intel_api.topic_demand(p, c.tenant_id, c.db)


def _research_niche(c: Context, p: intel_service.NicheRequest) -> list[intel_service.NicheCandidate]:
    return intel_api.research_niche(p, c.tenant_id, c.db)


def _cancel_creative_batch(c: Context, p: BatchRef) -> dict:
    return _creative_receipt(creative_batch_api.cancel_batch(p.batch_id, c.tenant_id, c.db))


def _get_studio_capabilities(c: Context, _p: Nothing) -> dict:
    return studio_api.capabilities(c.tenant_id, c.db)


def _draft_storyboard(c: Context, p: DraftStoryboard) -> dict:
    req = storyboard_api.StoryboardDraftRequest(**p.model_dump())
    return storyboard_api.draft_storyboard(req, c.tenant_id, c.db).model_dump(mode="json")


def _list_storyboards(c: Context, p: ListStoryboards) -> list[dict]:
    return [item.model_dump(mode="json") for item in storyboard_api.list_storyboards(c.tenant_id, c.db, limit=p.limit)]


def _get_storyboard(c: Context, p: StoryboardRef) -> dict:
    return storyboard_api.get_storyboard(p.storyboard_id, c.tenant_id, c.db).model_dump(mode="json")


def _validate_storyboard(c: Context, p: StoryboardRef) -> dict:
    return storyboard_api.validate_stored_storyboard(p.storyboard_id, c.tenant_id, c.db).model_dump(mode="json")


def _compile_storyboard(c: Context, p: CompileStoryboard) -> dict:
    req = storyboard_api.StoryboardCompileRequest(seed=p.seed, narration_mode=p.narration_mode)
    return storyboard_api.compile_storyboard_route(p.storyboard_id, c.tenant_id, c.db, body=req).model_dump(mode="json")


def _render_storyboard(c: Context, p: CompileStoryboard) -> dict:
    req = storyboard_api.StoryboardCompileRequest(seed=p.seed, narration_mode=p.narration_mode)
    return storyboard_api.render_storyboard_route(
        p.storyboard_id,
        c.tenant_id,
        c.db,
        body=req,
        idempotency_key=c.idempotency_key,
    ).model_dump(mode="json")


class ClipSourceSearch(_Params):
    query: str = Field(min_length=2, max_length=500, description="Topic, event, or keyword query to search for clips")
    sources: list[str] | None = Field(default=None, max_length=16, description="Optional source adapters list")
    cc_only: bool = Field(default=False, description="Only return Creative Commons / public-domain / licensed clips")
    limit: int = Field(default=10, ge=1, le=30)


class ClipSourceFetch(_Params):
    source_url: str = Field(min_length=8, max_length=2048, description="Public HTTPS clip source link")
    segment_in_ms: int = Field(default=0, ge=0, description="Segment start offset in ms")
    segment_out_ms: int = Field(default=8000, gt=0, description="Segment end offset in ms")
    platform: str | None = Field(default=None, max_length=64)
    channel_owner: str | None = Field(default=None, max_length=255)
    title: str | None = Field(default=None, max_length=500)
    license_detected: str | None = Field(default=None, max_length=64)


class ClipSourceList(_Params):
    use_mode: Literal["licensed", "fair_use_excerpt"] | None = None
    platform: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=20, ge=1, le=50)


class ClipSourcePlan(_Params):
    topic: str = Field(min_length=3, max_length=500)
    brief: str = Field(min_length=3, max_length=4000)
    clip_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    target_duration_ms: int = Field(default=30_000, ge=5000, le=600_000)


class ClipSourceRealtime(_Params):
    trend_report_id: uuid.UUID | None = None
    breaking_topic: str | None = Field(default=None, max_length=500)
    suggestion_index: int = Field(default=0, ge=0, le=50)


class ClipSourceTakedown(_Params):
    clip_id: uuid.UUID | None = None
    source_url: str | None = Field(default=None, max_length=2048)
    domain: str | None = Field(default=None, max_length=255)
    channel_owner: str | None = Field(default=None, max_length=255)
    reason: str = Field(min_length=3, max_length=2000)
    claimant: str | None = Field(default=None, max_length=255)
    block_future: bool = True


def _clip_source_search(c: Context, p: ClipSourceSearch) -> dict:
    from video_studio import clip_sourcing_api

    body = clip_sourcing_api.ClipSearchRequest(
        query=p.query,
        sources=p.sources,
        cc_only=p.cc_only,
        limit=p.limit,
    )
    return clip_sourcing_api.search_sources_route(body, c.tenant_id, c.db)


def _clip_source_fetch(c: Context, p: ClipSourceFetch) -> dict:
    from video_studio import clip_sourcing_api

    body = clip_sourcing_api.ClipFetchRequest(
        source_url=p.source_url,
        segment_in_ms=p.segment_in_ms,
        segment_out_ms=p.segment_out_ms,
        platform=p.platform,
        channel_owner=p.channel_owner,
        title=p.title,
        license_detected=p.license_detected,
    )
    return clip_sourcing_api.fetch_source_route(body, c.tenant_id, c.db, None)  # type: ignore[arg-type]


def _clip_source_list(c: Context, p: ClipSourceList) -> dict:
    from video_studio import clip_sourcing_api

    return clip_sourcing_api.list_sources_route(
        c.tenant_id,
        c.db,
        use_mode=p.use_mode,
        platform=p.platform,
        include_taken_down=False,
        limit=p.limit,
    )


def _clip_source_plan(c: Context, p: ClipSourcePlan) -> dict:
    from video_studio import clip_sourcing_api

    body = clip_sourcing_api.ClipPlanCreateRequest(
        topic=p.topic,
        brief=p.brief,
        clip_ids=p.clip_ids,
        target_duration_ms=p.target_duration_ms,
    )
    return clip_sourcing_api.create_plan_route(body, c.tenant_id, c.db)


def _clip_source_realtime(c: Context, p: ClipSourceRealtime) -> dict:
    from video_studio import clip_sourcing_api

    body = clip_sourcing_api.ClipRealtimePlanRequest(
        trend_report_id=p.trend_report_id,
        breaking_topic=p.breaking_topic,
        suggestion_index=p.suggestion_index,
    )
    return clip_sourcing_api.create_realtime_plan_route(body, c.tenant_id, c.db)


def _clip_source_takedown(c: Context, p: ClipSourceTakedown) -> dict:
    from video_studio import clip_sourcing_api

    body = clip_sourcing_api.ClipTakedownRequest(
        clip_id=p.clip_id,
        source_url=p.source_url,
        domain=p.domain,
        channel_owner=p.channel_owner,
        reason=p.reason,
        claimant=p.claimant,
        block_future=p.block_future,
    )
    return clip_sourcing_api.takedown_source_route(body, c.tenant_id, c.db, None)  # type: ignore[arg-type]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: type[BaseModel]
    handler: Callable[[Context, Any], Any]
    paid: bool = False  # starts a video or a paid script call
    needs_grant: bool = False  # destroys, stops or publishes something
    needs_user: bool = False  # refused on a run nobody is watching, such as a schedule's
    always_ask: bool = False  # artifact-specific decisions cannot be covered by a blanket grant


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
    Tool(
        "list_caption_styles",
        "The caption styles this server offers (supports optional offset and limit pagination).",
        ListCaptionStyles,
        _list_caption_styles,
    ),
    Tool(
        "list_audio_effects",
        "Music and sound effects in the configured local effects pack.",
        AudioEffectsQuery,
        _list_audio_effects,
    ),
    Tool("list_broll_assets", "Video clips uploaded to this account's B-roll library.", Nothing, _list_broll_assets),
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
    Tool(
        "list_youtube_analytics",
        "Stored YouTube Analytics v2 records tied to production jobs, with separated Shorts and long-form summaries.",
        ListYouTubeAnalytics,
        _list_youtube_analytics,
    ),
    Tool(
        "get_youtube_analytics_summary",
        "Strictly separated Shorts vs long-form YouTube Analytics rollups without fabricated CTR.",
        YouTubeAnalyticsSummaryQuery,
        _get_youtube_analytics_summary,
    ),
    Tool(
        "get_youtube_job_analytics",
        "YouTube Analytics metrics and retention curves tied to one production job.",
        JobRef,
        _get_youtube_job_analytics,
    ),
    Tool(
        "get_youtube_analytics_record",
        "One stored YouTube Analytics record with period, retrieval time, retention curve, and definitions.",
        YouTubeAnalyticsRecordRef,
        _get_youtube_analytics_record,
    ),
    Tool(
        "get_youtube_analytics_definitions",
        "Canonical metric definitions and schema version for stored YouTube Analytics records.",
        Nothing,
        _get_youtube_analytics_definitions,
    ),
    Tool(
        "list_retention_format_specs",
        "Per-format hook and opening-segment retention window specs configured for this account.",
        Nothing,
        _list_retention_format_specs,
    ),
    Tool(
        "get_retention_format_spec",
        "One configured per-format retention window spec by format key.",
        RetentionFormatSpecRef,
        _get_retention_format_spec,
    ),
    Tool(
        "list_retention_timeline_snapshots",
        "Stored retention-at-timeline-events snapshots with hook, opening-segment, and per-event summaries.",
        ListRetentionTimelineSnapshots,
        _list_retention_timeline_snapshots,
    ),
    Tool(
        "get_retention_timeline_snapshot",
        "One stored retention-at-timeline-events snapshot including mapped points, retrieval time, and definitions.",
        RetentionTimelineSnapshotRef,
        _get_retention_timeline_snapshot,
    ),
    Tool(
        "get_job_retention_timeline",
        "Retention-at-timeline-events snapshots linked to one production job.",
        JobRef,
        _get_job_retention_timeline,
    ),
    Tool(
        "get_retention_timeline_definitions",
        "Canonical metric definitions and schema version for retention-at-timeline-events snapshots.",
        Nothing,
        _get_retention_timeline_definitions,
    ),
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
    Tool(
        "list_projects",
        "This account's studio projects (media with a transcript and a cut), newest first.",
        ListProjects,
        _list_projects,
    ),
    Tool(
        "get_project", "One studio project: length, edited length, words and edits in force.", ProjectRef, _get_project
    ),
    Tool(
        "start_editing_workflow",
        "Start the six-stage recorded-video workflow for a project, or update its brief with the current revision.",
        StartEditingWorkflow,
        _start_editing_workflow,
    ),
    Tool(
        "get_editing_workflow",
        "Get stage status and the next action; optionally read one stage artifact.",
        GetEditingWorkflow,
        _get_editing_workflow,
    ),
    Tool(
        "record_editing_stage",
        "Queue the next typed cut, beat_plan, look, motion, media_sound or qa stage. Wait for its job, then read the "
        "workflow. The worker checks inputs and makes fresh previews. This does not approve a stage.",
        RecordEditingStage,
        _record_editing_stage,
        True,
    ),
    Tool(
        "request_editing_review",
        "Ask the user to approve the exact look, motion or QA artifact they reviewed. This always requires a fresh "
        "user answer and cannot be granted by a model. For QA, mark only checks the user actually performed.",
        ApproveEditingStage,
        _approve_editing_stage,
        needs_user=True,
        always_ask=True,
    ),
    Tool(
        "get_transcript",
        "A project's words, each with its number like [12]word. Edits name words by these numbers. Long media comes in "
        "pages: use next_from.",
        GetTranscript,
        _get_transcript,
    ),
    Tool(
        "edit_transcript",
        "Edit a project's media by editing its words: delete_words, keep_words, move_words, delete_range, keep_range, "
        "remove_fillers, remove_silences, reset. Word numbers are those of get_transcript and never shift between "
        "operations. Returns what was cut or moved. Renders nothing; the user can undo it.",
        EditTranscript,
        _edit_transcript,
    ),
    Tool("undo_edit", "Take back the latest edit still in force.", ProjectRef, _undo_edit),
    Tool("list_edits", "A project's edits, with what each changed and whether it was undone.", ProjectRef, _list_edits),
    Tool(
        "transcribe_project",
        "Transcribe a project with word timings so it can be edited. Counts against the quota.",
        TranscribeProject,
        _transcribe_project,
        True,
    ),
    Tool(
        "render_project",
        "Render a project's cut with optional captions, music or sound cues. Counts against the quota.",
        RenderProject,
        _render_project,
        True,
    ),
    Tool(
        "submit_creative_render",
        "Queue a saved design as PNG, JPEG or MP4. Uses quota.",
        CreativeRender,
        _submit_creative_render,
        paid=True,
    ),
    Tool(
        "submit_creative_batch",
        "Queue CSV or JSON variants from one saved design. Each row uses an action slot.",
        CreativeBatch,
        _submit_creative_batch,
        paid=True,
    ),
    Tool(
        "list_creative_batches",
        "List the workspace's saved creative batches.",
        CreativeBatchPage,
        _list_creative_batches,
    ),
    Tool(
        "list_creative_elements",
        "Find saved design revisions in the creative library.",
        CreativeElementPage,
        _list_creative_elements,
    ),
    Tool(
        "get_creative_element",
        "Read one pinned design revision and its variable types.",
        CreativeElementRef,
        _get_creative_element,
    ),
    Tool(
        "estimate_creative_render",
        "Validate saved render inputs and report duration and quota time before queuing.",
        EstimateCreativeRender,
        _estimate_creative_render,
    ),
    Tool("get_creative_batch", "Read a batch's row status and render job IDs.", BatchRef, _get_creative_batch),
    Tool(
        "cancel_creative_batch",
        "Cancel unfinished jobs in a batch. Requires permission.",
        BatchRef,
        _cancel_creative_batch,
        needs_grant=True,
    ),
    Tool(
        "make_clips",
        "Pick the best short vertical clips of a video's current cut and render them. Counts against the quota.",
        MakeClips,
        _make_clips,
        True,
    ),
    Tool(
        "clean_audio",
        "Denoise, equalise and level a project's sound as a new project. Counts against the quota.",
        CleanAudio,
        _clean_audio,
        True,
    ),
    Tool(
        "revoice_phrase",
        "Replace words from_word to to_word with new text spoken in a text-to-speech voice, as a new project. Counts "
        "against the quota.",
        Revoice,
        _revoice,
        True,
    ),
    Tool(
        "make_animated_video",
        "Make a whole animated video from a topic, as a new project. Slow and costly: check with the user first.",
        MakeAnimatedVideo,
        _make_animated_video,
        True,
    ),
    Tool(
        "get_studio_usage",
        "Studio minutes processed, files rendered, images and spoken characters.",
        UsageDays,
        _get_studio_usage,
    ),
    Tool(
        "get_studio_capabilities",
        "What the studio can do on this server: models, caption styles, animation.",
        Nothing,
        _get_studio_capabilities,
    ),
    Tool(
        "delete_project",
        "Delete a studio project, its transcript and its edit history. The media stays.",
        ProjectRef,
        _delete_project,
        needs_grant=True,
    ),
    Tool(
        "profile_reference",
        (
            "Queue analysis of a reference video from a ready upload or a direct media URL supplied by the user. "
            "Poll get_job until succeeded, then read get_reference_profile. Analysis only; never rendered."
        ),
        reference_service.ProfileRequest,
        _profile_reference,
    ),
    Tool(
        "get_reference_profile",
        "Read one completed measured reference profile (duration, WPM, cuts/min, shot lengths, chapters, resolution).",
        ProfileRef,
        _get_reference_profile,
    ),
    Tool(
        "list_reference_profiles",
        "List recent completed measured reference profiles for this account.",
        ListProfiles,
        _list_reference_profiles,
    ),
    Tool(
        "delete_reference_profile",
        "Delete one saved measured reference profile and its analysis evidence.",
        ProfileRef,
        _delete_reference_profile,
        needs_grant=True,
    ),
    Tool(
        "analyze_reference_format",
        "Extract a reusable FormatProfile (hook, section beats, retention devices, tone, visual recipe) from a "
        "completed reference profile or pasted transcript.",
        format_service.FormatRequest,
        _analyze_reference_format,
        paid=True,
    ),
    Tool(
        "get_format_profile",
        "Read one saved reusable FormatProfile by id.",
        ProfileRef,
        _get_format_profile,
    ),
    Tool(
        "list_format_profiles",
        "List recent saved FormatProfiles for this account.",
        ListProfiles,
        _list_format_profiles,
    ),
    Tool(
        "topic_demand",
        "Measure search demand and trend slope for 1-5 candidate topics when the paid intel provider is enabled.",
        intel_service.TopicDemandRequest,
        _topic_demand,
        paid=True,
    ),
    Tool(
        "research_niche",
        "Expand and rank long-tail topic candidates for a niche when the paid intel provider is enabled.",
        intel_service.NicheRequest,
        _research_niche,
        paid=True,
    ),
    Tool(
        "draft_storyboard",
        "Draft a scene-by-scene Storyboard / Production Timeline from a brief or script (draft tier, zero paid "
        "model calls). Starts in awaiting_approval status so a human reviews and approves before compile/render.",
        DraftStoryboard,
        _draft_storyboard,
    ),
    Tool(
        "list_storyboards",
        "List this workspace's saved storyboards and their approval status.",
        ListStoryboards,
        _list_storyboards,
    ),
    Tool(
        "get_storyboard",
        "Inspect one saved storyboard, its scenes, approval status, and compiled RenderSpec if present.",
        StoryboardRef,
        _get_storyboard,
    ),
    Tool(
        "validate_storyboard",
        "Validate a saved storyboard against schema, safe zones, speaker consistency, consent, and tenant assets.",
        StoryboardRef,
        _validate_storyboard,
    ),
    Tool(
        "compile_storyboard",
        "Compile an approved storyboard into a deterministic RenderSpec v1. Requires explicit human approval.",
        CompileStoryboard,
        _compile_storyboard,
        always_ask=True,
    ),
    Tool(
        "render_storyboard",
        "Compile an approved storyboard and enqueue a RenderSpec v1 render job. Requires explicit human approval.",
        CompileStoryboard,
        _render_storyboard,
        paid=True,
        always_ask=True,
    ),
    Tool(
        "clip_source_search",
        "Search official APIs (YouTube CC/standard, Wikimedia, NASA/gov public domain, Internet Archive, stock) "
        "and rank candidate internet video clips with license detection.",
        ClipSourceSearch,
        _clip_source_search,
    ),
    Tool(
        "clip_source_fetch",
        "Fetch a bounded segment of a public HTTPS video clip under SSRF, DRM, and fair-use guardrails, "
        "registering it in the tenant media library with full provenance.",
        ClipSourceFetch,
        _clip_source_fetch,
    ),
    Tool(
        "clip_source_list",
        "List this workspace's sourced internet clips, license modes, and provenance.",
        ClipSourceList,
        _clip_source_list,
    ),
    Tool(
        "clip_source_plan",
        "Build a fair-use commentary storyboard draft from a brief, research sources, and sourced clips; "
        "parks at the human approval gate before rendering.",
        ClipSourcePlan,
        _clip_source_plan,
    ),
    Tool(
        "clip_source_realtime",
        "Trigger a real-time breaking-news commentary storyboard draft from a saved trend report or topic.",
        ClipSourceRealtime,
        _clip_source_realtime,
    ),
    Tool(
        "clip_source_takedown",
        "Record a takedown for a sourced clip or source, block future sourcing, and flag affected videos.",
        ClipSourceTakedown,
        _clip_source_takedown,
        needs_grant=True,
    ),
)
TOOLS = tuple(sorted(_TOOLS, key=lambda t: t.name))
_BY_NAME = {t.name: t for t in TOOLS}


PROJECT_EDIT_TOOLS = frozenset({"get_transcript", "edit_transcript", "list_edits", "undo_edit"})


def for_project(project_id: uuid.UUID | None) -> tuple[Tool, ...]:
    return tuple(tool for tool in TOOLS if tool.name in PROJECT_EDIT_TOOLS) if project_id is not None else TOOLS


def definitions(project_id: uuid.UUID | None = None) -> list[dict]:
    """The tools and accepted target actually available in this conversation."""
    result = []
    for tool in for_project(project_id):
        schema = tool.params.model_json_schema()
        if project_id is not None:
            schema["properties"]["project_id"]["enum"] = [str(project_id)]
        result.append({"name": tool.name, "description": tool.description, "input_schema": schema})
    return result


def within_project(project_id: uuid.UUID | None, name: str, raw: Any) -> bool:
    if project_id is None:
        return True
    if name not in PROJECT_EDIT_TOOLS or not isinstance(raw, dict):
        return False
    try:
        return uuid.UUID(str(raw.get("project_id"))) == project_id
    except ValueError:
        return False


class UnknownRunScope(Exception):
    """The native run, conversation and tenant do not refer to the same scope."""


def run_project_id(
    db, tenant_id: uuid.UUID, run_id: uuid.UUID, conversation_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """Read the immutable scope through the authenticated run; a missing/mismatched run must fail closed."""
    stmt = (
        select(AgentConversation.project_id)
        .join(AgentRun, AgentRun.conversation_id == AgentConversation.id)
        .where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id, AgentConversation.tenant_id == tenant_id)
    )
    if conversation_id is not None:
        stmt = stmt.where(AgentConversation.id == conversation_id)
    row = db.execute(stmt).one_or_none()
    if row is None:
        raise UnknownRunScope
    return row.project_id


def is_paid(name: str) -> bool:
    tool = _BY_NAME.get(name)
    return tool is not None and tool.paid


def paid_units(name: str, raw: Any) -> int:
    """Count each submitted batch row against the run's action limit, including rejected rows."""
    if name != "submit_creative_batch":
        return int(is_paid(name))
    try:
        return len(creative_batch_api.batch_rows(CreativeBatch.model_validate(raw).request))
    except (ValidationError, HTTPException, UnicodeError):
        return 1  # Let the tool report the input error through its usual path.


def grantable() -> list[str]:
    return [t.name for t in TOOLS if t.needs_grant]


def needs_user_present(name: str) -> bool:
    tool = _BY_NAME.get(name)
    return tool is not None and tool.needs_user


def needs_answer(name: str, modes: dict, approved: list) -> bool:
    tool = _BY_NAME.get(name)
    if tool is not None and tool.always_ask:
        return True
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
        if job_id is not None:
            action.job_id = job_id


def _run_tool(
    settings: Settings,
    tool: Tool,
    params: BaseModel,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    tool_use_id: str,
    project_id: uuid.UUID | None,
    action_id: uuid.UUID,
    deadline: float | None = None,
) -> tuple[str, str, int | None, uuid.UUID | None]:
    """Returns (text for the model, outcome, status code, the job a paid tool started)."""
    try:
        with session_scope() as db:
            if project_id is not None:
                studio_api.owned_project(db, tenant_id, project_id, lock=True)
            result = tool.handler(Context(tenant_id, run_id, tool_use_id, db, action_id, deadline), params)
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
    deadline: float | None = None,
) -> tuple[str, bool]:
    """Run one tool call. Returns (text for the model, is_error). A failed tool is the model's to explain, so nothing
    a tool does can raise past here. The audit row is committed before the action, so a destructive action is never
    unrecorded and a worker that dies mid-action leaves `started`. `approved` means the user said yes to this tool
    through the API, which counts as a grant for this call."""
    tool = _BY_NAME.get(name)
    label = tool.name if tool else "unknown"  # the model chose `name`, so an unknown one is not kept
    outcome = "failed"
    try:
        with session_scope() as db:
            project_id = run_project_id(db, tenant_id, run_id)
        if not within_project(project_id, name, raw):
            outcome = "denied"
            _begin_action(tenant_id, run_id, label, outcome, None, tool_use_id)
            return "error: this tool call is outside the conversation's project scope.", True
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
        if (
            tool.always_ask
            and not approved
            or (tool.needs_grant and not approved and tool.name not in _granted(tenant_id, run_id))
        ):
            outcome = "denied"
            _begin_action(tenant_id, run_id, label, outcome, arguments, tool_use_id)
            return (
                f"error: {tool.name} needs the user's permission and does not have it. You cannot give it. Tell the "
                "user what you wanted to do, and that they can allow this action for this conversation.",
                True,
            )
        action_id = _begin_action(tenant_id, run_id, label, "started", arguments, tool_use_id)
        text, outcome, status_code, job_id = _run_tool(
            settings, tool, params, tenant_id, run_id, tool_use_id, project_id, action_id, deadline
        )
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
