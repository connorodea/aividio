"""Storyboards slice: Storyboard / Production Timeline queries and mutations in GraphQL parity with REST."""

from __future__ import annotations

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import storyboard_api
from video_studio.gql.context import ArgumentError, Info, from_rest, rest


@strawberry.type
class StoryboardGql:
    id: uuid.UUID
    title: str
    schema_version: str
    status: str
    revision: int
    content_hash: str
    approved: bool
    approved_content_hash: str | None
    approved_at: datetime | None
    approved_by: str | None
    approval_notes: str | None
    latest_render_job_id: uuid.UUID | None
    storyboard: JSON
    compiled_render_spec: JSON | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: storyboard_api.StoryboardOut) -> StoryboardGql:
        return from_rest(cls, out)


@strawberry.type
class StoryboardCompileGql:
    storyboard_id: uuid.UUID
    revision: int
    content_hash: str
    render_spec: JSON
    render_spec_valid: bool
    warnings: list[str]

    @classmethod
    def of(cls, out: storyboard_api.StoryboardCompileOut) -> StoryboardCompileGql:
        return from_rest(cls, out, warnings=list(out.warnings))


@strawberry.type
class StoryboardQuery:
    @strawberry.field
    def storyboard(self, info: Info, id: uuid.UUID) -> StoryboardGql:
        return StoryboardGql.of(rest(storyboard_api.get_storyboard, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def storyboards(self, info: Info, limit: int = 50) -> list[StoryboardGql]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        outs = rest(storyboard_api.list_storyboards, info.context.tenant_id, info.context.db, limit=limit)
        return [StoryboardGql.of(o) for o in outs]


@strawberry.type
class StoryboardMutation:
    @strawberry.mutation
    def draft_storyboard(
        self,
        info: Info,
        title: str,
        brief: str | None = None,
        script: str | None = None,
        caption_style: str = "bounce",
    ) -> StoryboardGql:
        req = storyboard_api.StoryboardDraftRequest(
            title=title,
            brief=brief,
            script=script,
            caption_style=caption_style,
        )
        out = rest(storyboard_api.draft_storyboard, req, info.context.tenant_id, info.context.db)
        return StoryboardGql.of(out)

    @strawberry.mutation
    def approve_storyboard(
        self,
        info: Info,
        id: uuid.UUID,
        notes: str = "",
        content_hash: str | None = None,
    ) -> StoryboardGql:
        req = storyboard_api.StoryboardApproveRequest(notes=notes, content_hash=content_hash)
        out = rest(storyboard_api.approve_storyboard, id, info.context.tenant_id, info.context.db, body=req)
        return StoryboardGql.of(out)

    @strawberry.mutation
    def compile_storyboard(
        self,
        info: Info,
        id: uuid.UUID,
        seed: int = 0,
    ) -> StoryboardCompileGql:
        req = storyboard_api.StoryboardCompileRequest(seed=seed)
        out = rest(storyboard_api.compile_storyboard_route, id, info.context.tenant_id, info.context.db, body=req)
        return StoryboardCompileGql.of(out)

    @strawberry.mutation
    def delete_storyboard(self, info: Info, id: uuid.UUID) -> bool:
        rest(storyboard_api.delete_storyboard, id, info.context.tenant_id, info.context.db)
        return True


QUERY = StoryboardQuery
MUTATION = StoryboardMutation
