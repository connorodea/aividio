"""Motion-graphics scenes slice in GraphQL parity with REST `/v1/motion-graphics` (VS-10-009)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import strawberry
from strawberry.scalars import JSON

from video_studio import motion_graphics_api
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class MotionGraphicsTemplate:
    id: str
    category: str
    summary: str
    variants: JSON
    renderers: list[str]
    chromium_available: bool
    license: str
    example: JSON

    @classmethod
    def of(cls, data: dict[str, Any]) -> MotionGraphicsTemplate:
        return from_rest(cls, data, renderers=list(data.get("renderers", [])))


@strawberry.type
class MotionGraphicsScene:
    id: uuid.UUID
    name: str
    description: str | None
    template: str
    spec: JSON
    version: int
    last_render_meta: JSON | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: motion_graphics_api.MotionSceneOut) -> MotionGraphicsScene:
        return from_rest(cls, out)


@strawberry.type
class MotionGraphicsQuery:
    @strawberry.field
    def motion_graphics_templates(self, info: Info) -> list[MotionGraphicsTemplate]:
        payload = rest(motion_graphics_api.get_templates, info.context.tenant_id)
        return [MotionGraphicsTemplate.of(item) for item in payload["templates"]]

    @strawberry.field
    def motion_graphics_scenes(
        self,
        info: Info,
        template: str | None = None,
        limit: int = 50,
    ) -> list[MotionGraphicsScene]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        rows = rest(
            motion_graphics_api.list_scenes, info.context.tenant_id, info.context.db, template=template, limit=limit
        )
        return [MotionGraphicsScene.of(row) for row in rows]

    @strawberry.field
    def motion_graphics_scene(self, info: Info, id: uuid.UUID) -> MotionGraphicsScene:
        return MotionGraphicsScene.of(rest(motion_graphics_api.get_scene, id, info.context.tenant_id, info.context.db))


@strawberry.type
class MotionGraphicsMutation:
    @strawberry.mutation
    def create_motion_graphics_scene(
        self,
        info: Info,
        name: str,
        spec: JSON,
        description: str | None = None,
    ) -> MotionGraphicsScene:
        req = body(motion_graphics_api.MotionSceneCreateIn, name=name, spec=spec, description=description)
        return MotionGraphicsScene.of(
            rest(motion_graphics_api.create_scene, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def update_motion_graphics_scene(
        self,
        info: Info,
        id: uuid.UUID,
        name: str | None = strawberry.UNSET,
        description: str | None = strawberry.UNSET,
        spec: JSON | None = strawberry.UNSET,
    ) -> MotionGraphicsScene:
        req = body(motion_graphics_api.MotionSceneUpdateIn, name=name, description=description, spec=spec)
        return MotionGraphicsScene.of(
            rest(motion_graphics_api.update_scene, id, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def delete_motion_graphics_scene(self, info: Info, id: uuid.UUID) -> bool:
        rest(motion_graphics_api.delete_scene, id, info.context.tenant_id, info.context.db)
        return True


QUERY = MotionGraphicsQuery
MUTATION = MotionGraphicsMutation
