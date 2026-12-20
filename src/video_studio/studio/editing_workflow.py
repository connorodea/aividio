"""Typed, version-bound artifacts for a recorded-video editing workflow.

The existing Studio agent performs edits and starts jobs. This module keeps the six
stage results and refuses to reuse an artifact after its inputs or an earlier stage
change. It never grants a review or starts a paid operation.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio import caption_styles
from video_studio.director.models import StyleBible

STAGES = ("cut", "beat_plan", "look", "motion", "media_sound", "qa")
REVIEW_STAGES = frozenset({"look", "motion", "qa"})
MAX_REVISIONS_PER_STAGE = 100


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartWorkflow(_Strict):
    brief: str = Field(min_length=3, max_length=4000)
    expected_revision: int = Field(default=0, ge=0)


class _Stage(_Strict):
    expected_revision: int = Field(ge=1)


class CutStage(_Stage):
    stage: Literal["cut"]
    render_job_id: uuid.UUID
    notes: str = Field(default="", max_length=1000)


class EditingBeat(_Strict):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    word_ids: list[int] = Field(min_length=1, max_length=100)
    intent: str = Field(min_length=3, max_length=400)
    on_screen: str = Field(default="", max_length=120)
    graphic_reason: str = Field(default="", max_length=400)

    @model_validator(mode="after")
    def _interval(self):
        if self.end_ms <= self.start_ms or any(i < 0 for i in self.word_ids):
            raise ValueError("each beat needs a positive interval and nonnegative word ids")
        if self.on_screen and not self.graphic_reason.strip():
            raise ValueError("on-screen text needs a reason")
        return self


class BeatPlanStage(_Stage):
    stage: Literal["beat_plan"]
    beats: list[EditingBeat] = Field(min_length=1, max_length=60)


class CaptionProfile(_Strict):
    """Overrides for the actual bundled caption renderer and its platform-safe band."""

    text_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    accent_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    stroke_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    font_size: int | None = Field(default=None, ge=32, le=140)
    stroke_width: int | None = Field(default=None, ge=0, le=20)
    y_ratio: float | None = Field(default=None, ge=caption_styles.SAFE_TOP, le=caption_styles.SAFE_BOTTOM)
    words_per_page: int | None = Field(default=None, ge=1, le=6)
    uppercase: bool | None = None


class LookStage(_Stage):
    stage: Literal["look"]
    style: StyleBible
    caption_style: str = Field(min_length=1, max_length=40)
    caption_profile: CaptionProfile = Field(default_factory=CaptionProfile)
    title_sample: str = Field(min_length=1, max_length=80)
    number_sample: str = Field(min_length=1, max_length=80)
    list_sample: str = Field(min_length=1, max_length=80)
    reference_upload_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)

    @field_validator("title_sample", "number_sample", "list_sample")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("preview text must not be blank")
        return value

    @field_validator("style")
    @classmethod
    def _bounded_style(cls, value: StyleBible) -> StyleBible:
        if any(len(item) > 200 for item in value.avoid):
            raise ValueError("each style exclusion must be at most 200 characters")
        return value


class MotionStage(_Stage):
    stage: Literal["motion"]
    sample_job_id: uuid.UUID
    notes: str = Field(default="", max_length=1000)


class MediaSoundStage(_Stage):
    stage: Literal["media_sound"]
    render_job_id: uuid.UUID
    cleanup_job_id: uuid.UUID | None = None
    notes: str = Field(default="", max_length=1000)


class QAStage(_Stage):
    stage: Literal["qa"]
    render_job_id: uuid.UUID


StageInput = Annotated[
    CutStage | BeatPlanStage | LookStage | MotionStage | MediaSoundStage | QAStage,
    Field(discriminator="stage"),
]


class Approval(_Strict):
    expected_revision: int = Field(ge=1)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    visual_reviewed: bool = False
    audio_listened: bool = False
    lip_sync_reviewed: bool = False


def digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def caption_spec(style_id: str, profile: CaptionProfile) -> caption_styles.CaptionStyleSpec:
    """Resolve a reusable profile to the exact immutable renderer settings used for previews."""
    spec = caption_styles.get_style(style_id).model_dump()
    overrides = profile.model_dump(exclude_none=True)
    for field in ("text_color", "stroke_color", "font_size", "stroke_width", "y_ratio"):
        if field in overrides:
            spec["caption_style"][field] = overrides.pop(field)
    spec.update(overrides)
    return caption_styles.CaptionStyleSpec.model_validate(spec)


def project_fingerprint(project) -> str:
    """Bind stages to the source, transcript and actual cut, not mutable display names."""
    return digest(
        {
            "project_id": str(project.id),
            "upload_id": str(project.upload_id) if project.upload_id else None,
            "source_job_id": str(project.source_job_id) if project.source_job_id else None,
            "duration_ms": project.duration_ms,
            "transcript": project.transcript,
            "edl": project.edl,
        }
    )


def artifact_digest(record: dict) -> str:
    return digest({key: record[key] for key in ("stage", "project_hash", "brief_hash", "previous_hash", "artifact")})


def latest(stages: dict, stage: str) -> dict | None:
    records = stages.get(stage, [])
    if not isinstance(records, list):
        raise ValueError("saved workflow stage history is invalid")
    if not records:
        return None
    record = records[-1]
    if not isinstance(record, dict) or record.get("stage") != stage:
        raise ValueError("saved workflow stage is invalid")
    try:
        if artifact_digest(record) != record["sha256"]:
            raise ValueError("saved workflow stage has changed")
    except (KeyError, TypeError) as exc:
        raise ValueError("saved workflow stage is invalid") from exc
    return record


def stage_states(stages: dict, project_hash: str, brief: str) -> list[dict]:
    """Return current states without trusting a stale approval or a missing upstream artifact."""
    output, previous, ready = [], None, True
    brief_hash = digest(brief)
    for stage in STAGES:
        record = latest(stages, stage)
        if record is None:
            state = "pending" if ready else "blocked"
            ready = False
        elif not ready or any(
            (
                record["project_hash"] != project_hash,
                record["brief_hash"] != brief_hash,
                record["previous_hash"] != previous,
            )
        ):
            state, ready = "stale", False
        elif stage in REVIEW_STAGES and record.get("approved_sha256") != record["sha256"]:
            state, ready = "needs_review", False
        else:
            state = "approved" if stage in REVIEW_STAGES else "complete"
        output.append({"stage": stage, "state": state, "record": record})
        previous = record["sha256"] if record else None
    return output


_NUMBER = re.compile(r"(?<!\w)\d+(?:[.,]\d+)*(?:%|\b)")


def validate_beats(beats: list[EditingBeat], numbered_words: list[tuple[int, object]], duration_ms: int) -> None:
    """Validate beat timing and bind displayed numbers to the selected spoken words."""
    by_id = {i: (pos, word) for pos, (i, word) in enumerate(numbered_words)}
    previous_end = 0
    for beat in beats:
        if beat.start_ms < previous_end or beat.end_ms > duration_ms:
            raise ValueError("beats must be ordered, non-overlapping and inside the edited video")
        previous_end = beat.end_ms
        if len(set(beat.word_ids)) != len(beat.word_ids) or any(i not in by_id for i in beat.word_ids):
            raise ValueError("beat word ids must identify distinct words in the current cut")
        selected = [by_id[i] for i in beat.word_ids]
        if [p for p, _ in selected] != sorted(p for p, _ in selected):
            raise ValueError("beat words must be in playback order")
        if any(word.end_ms <= beat.start_ms or word.start_ms >= beat.end_ms for _, word in selected):
            raise ValueError("each beat word must overlap its time range")
        spoken = " ".join(word.text for _, word in selected)
        if not set(_NUMBER.findall(beat.on_screen)) <= set(_NUMBER.findall(spoken)):
            raise ValueError("numbers on screen must appear in the beat's selected source words")
