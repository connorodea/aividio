"""Jobs slice: read, cancel, inspect scenes/versions, and edit scenes through the REST handlers."""

import uuid
from datetime import datetime

import strawberry

from video_studio import api, scene_editor_api
from video_studio.gql.context import ArgumentError, Info, from_rest, rest


@strawberry.type
class Job:
    id: uuid.UUID
    topic: str
    template: str
    kind: str
    source_job_id: uuid.UUID | None
    source_upload_id: uuid.UUID | None
    status: str
    stage: str | None
    progress: float
    detail: str | None
    attempts: int
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    purged_at: datetime | None
    visual_style: str | None
    quality_tier: str | None

    @classmethod
    def of(cls, out: api.JobOut) -> "Job":
        opts = out.options or {}
        return from_rest(
            cls,
            out,
            status=out.status.value,
            visual_style=opts.get("visual_style"),
            quality_tier=opts.get("quality_tier"),
        )


@strawberry.type
class JobScene:
    index: int
    asset_id: str
    kind: str
    path: str
    sha256: str
    start_ms: int
    duration_ms: int
    motion: str
    captions: list[str]

    @classmethod
    def of(cls, out: scene_editor_api.SceneOut) -> "JobScene":
        return from_rest(cls, out)


@strawberry.type
class JobScenes:
    job_id: uuid.UUID
    duration_ms: int
    width: int
    height: int
    fps: int
    scenes: list[JobScene]

    @classmethod
    def of(cls, out: scene_editor_api.JobScenesOut) -> "JobScenes":
        return from_rest(cls, out, scenes=[JobScene.of(s) for s in out.scenes])


@strawberry.type
class JobVersion:
    version_number: int
    job_id: uuid.UUID
    parent_job_id: uuid.UUID | None
    root_job_id: uuid.UUID
    status: str
    edit_summary: list[str]
    reused_asset_ids: list[str]
    created_asset_ids: list[str]
    timeline_sha256: str | None
    entry_hash: str | None
    prev_entry_hash: str | None
    created_at: str

    @classmethod
    def of(cls, out: scene_editor_api.JobVersionOut) -> "JobVersion":
        return from_rest(cls, out)


@strawberry.type
class JobVersions:
    job_id: uuid.UUID
    root_job_id: uuid.UUID
    hash_chain_verified: bool
    versions: list[JobVersion]

    @classmethod
    def of(cls, out: scene_editor_api.JobVersionsOut) -> "JobVersions":
        return from_rest(cls, out, versions=[JobVersion.of(v) for v in out.versions])


@strawberry.input
class SceneEditOpInput:
    op: str
    order: list[int] | None = None
    scene_index: int | None = None
    upload_id: str | None = None
    prompt: str | None = None
    motion: str | None = None


@strawberry.type
class JobQuery:
    @strawberry.field
    def job(self, info: Info, id: uuid.UUID) -> Job:
        return Job.of(rest(api.get_job, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def jobs(
        self,
        info: Info,
        limit: int = 20,
        before: datetime | None = None,
        status: str | None = None,
    ) -> list[Job]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        parsed_status = None
        if status is not None:
            from video_studio.db import JobStatus

            try:
                parsed_status = JobStatus(status)
            except ValueError:
                allowed = ", ".join(s.value for s in JobStatus)
                raise ArgumentError(f"status must be one of {allowed}") from None
        outs = rest(
            api.list_jobs,
            info.context.tenant_id,
            info.context.db,
            limit=limit,
            before=before,
            status=parsed_status,
        )
        return [Job.of(o) for o in outs]

    @strawberry.field
    def job_scenes(self, info: Info, id: uuid.UUID) -> JobScenes:
        return JobScenes.of(rest(scene_editor_api.get_job_scenes, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def job_versions(self, info: Info, id: uuid.UUID) -> JobVersions:
        return JobVersions.of(rest(scene_editor_api.get_job_versions, id, info.context.tenant_id, info.context.db))


@strawberry.type
class JobMutation:
    @strawberry.mutation
    def cancel_job(self, info: Info, id: uuid.UUID) -> Job:
        return Job.of(rest(api.cancel_job, id, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def edit_job_scenes(self, info: Info, id: uuid.UUID, ops: list[SceneEditOpInput]) -> Job:
        raw_ops: list[dict] = []
        for item in ops:
            entry: dict = {"op": item.op}
            if item.order is not None:
                entry["order"] = item.order
            if item.scene_index is not None:
                entry["scene_index"] = item.scene_index
            if item.upload_id is not None:
                entry["upload_id"] = item.upload_id
            if item.prompt is not None:
                entry["prompt"] = item.prompt
            if item.motion is not None:
                entry["motion"] = item.motion
            raw_ops.append(entry)
        try:
            body = scene_editor_api.HttpSceneEditRequest.model_validate({"ops": raw_ops})
        except Exception as exc:
            raise ArgumentError(str(exc)) from exc
        return Job.of(rest(scene_editor_api.edit_job_scenes, id, body, info.context.tenant_id, info.context.db))


QUERY = JobQuery
MUTATION = JobMutation
