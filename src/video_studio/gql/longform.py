"""GraphQL slice for long-form 16:9 orientation, duration policy, templates, and jobs (VS-15-003)."""

from __future__ import annotations

import uuid

import strawberry
from strawberry.scalars import JSON

from video_studio import longform_api
from video_studio.db import JobStatus
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class LongformPolicy:
    plan: str
    longform_allowed: bool
    max_video_seconds: int
    shorts_max_seconds: int
    monthly_render_seconds: int
    render_seconds_used: int
    render_seconds_remaining: int
    max_concurrent_jobs: int
    jobs_running: int
    supported_orientations: list[str]
    decision_ref: str

    @classmethod
    def of(cls, out: dict) -> LongformPolicy:
        return from_rest(cls, out)


@strawberry.type
class LongformTemplate:
    id: str
    name: str
    description: str
    origin: str
    canvas: list[int]
    orientation: str
    aspect_ratio: str
    allows_longform: bool
    template_max_duration_s: int | None
    effective_max_duration_s: int
    plan_max_video_seconds: int
    allowed_on_plan: bool
    voice: str | None
    transition: str
    words_per_caption: int
    tts_words_per_minute: int
    tail_ms: int
    decision_ref: str

    @classmethod
    def of(cls, out: dict) -> LongformTemplate:
        return from_rest(cls, out)


@strawberry.type
class LongformValidation:
    valid: bool
    allowed: bool
    template: str
    orientation: str | None
    aspect_ratio: str | None
    canvas: list[int] | None
    effective_max_duration_s: int | None
    estimated_duration_s: int | None
    quota: JSON
    decision_ref: str
    errors: list[str]

    @classmethod
    def of(cls, out: dict) -> LongformValidation:
        return from_rest(cls, out)


@strawberry.type
class LongformJob:
    id: uuid.UUID
    topic: str
    template: str
    kind: str
    status: str
    stage: str | None
    progress: float
    detail: str | None
    attempts: int
    error: str | None
    orientation: str
    aspect_ratio: str
    canvas: list[int]
    mode: str
    effective_max_duration_s: int | None
    target_duration_s: int | None
    decision_ref: str
    result: JSON | None

    @classmethod
    def of(cls, out: dict) -> LongformJob:
        return from_rest(cls, out, id=uuid.UUID(str(out["id"])))


@strawberry.type
class LongformQuery:
    @strawberry.field
    def longform_policy(self, info: Info) -> LongformPolicy:
        out = rest(longform_api.get_longform_policy, info.context.tenant_id, info.context.db)
        return LongformPolicy.of(out)

    @strawberry.field
    def longform_templates(self, info: Info) -> list[LongformTemplate]:
        outs = rest(longform_api.get_longform_templates, info.context.tenant_id, info.context.db)
        return [LongformTemplate.of(item) for item in outs]

    @strawberry.field
    def longform_jobs(
        self,
        info: Info,
        limit: int = 20,
        status: str | None = None,
    ) -> list[LongformJob]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        parsed_status = None
        if status is not None:
            try:
                parsed_status = JobStatus(status)
            except ValueError:
                allowed = ", ".join(s.value for s in JobStatus)
                raise ArgumentError(f"status must be one of {allowed}") from None
        outs = rest(
            longform_api.list_longform_jobs,
            info.context.tenant_id,
            info.context.db,
            limit=limit,
            job_status=parsed_status,
        )
        return [LongformJob.of(item) for item in outs]

    @strawberry.field
    def longform_job(self, info: Info, id: uuid.UUID) -> LongformJob:
        out = rest(longform_api.get_longform_job, id, info.context.tenant_id, info.context.db)
        return LongformJob.of(out)

    @strawberry.field
    def longform_job_verify(self, info: Info, id: uuid.UUID) -> JSON:
        return rest(longform_api.get_longform_verify, id, info.context.tenant_id, info.context.db)


@strawberry.type
class LongformMutation:
    @strawberry.mutation
    def validate_longform(
        self,
        info: Info,
        template: str = "landscape-explainer",
        orientation: str | None = "16:9",
        target_duration_s: int | None = None,
        script: str | None = None,
    ) -> LongformValidation:
        req = body(
            longform_api.LongformValidateIn,
            template=template,
            orientation=orientation,
            target_duration_s=target_duration_s,
            script=script,
        )
        out = rest(longform_api.validate_longform, req, info.context.tenant_id, info.context.db)
        return LongformValidation.of(out)

    @strawberry.mutation
    def create_longform_job(
        self,
        info: Info,
        topic: str,
        template: str = "landscape-explainer",
        orientation: str | None = "16:9",
        target_duration_s: int | None = None,
        script: str | None = None,
        idempotency_key: str | None = None,
    ) -> LongformJob:
        req = body(
            longform_api.LongformJobCreateIn,
            topic=topic,
            template=template,
            orientation=orientation,
            target_duration_s=target_duration_s,
            script=script,
        )
        out = rest(
            longform_api.create_longform_job,
            req,
            info.context.tenant_id,
            info.context.db,
            idempotency_key=idempotency_key,
        )
        return LongformJob.of(out)

    @strawberry.mutation
    def cancel_longform_job(self, info: Info, id: uuid.UUID) -> LongformJob:
        out = rest(longform_api.cancel_longform_job, id, info.context.tenant_id, info.context.db)
        return LongformJob.of(out)


QUERY = LongformQuery
MUTATION = LongformMutation
