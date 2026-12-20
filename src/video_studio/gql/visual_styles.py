"""Visual styles and fal.ai model quality tiers GraphQL slice (VS-08-012)."""

from __future__ import annotations

import uuid
from datetime import datetime

import strawberry

from video_studio import visual_styles_api
from video_studio.gql.context import Info, body, from_rest, rest


@strawberry.type
class VisualStylePreset:
    id: uuid.UUID | None
    slug: str
    name: str
    description: str
    prompt_suffix: str
    negative_prompt: str | None
    default_quality_tier: str | None
    origin: str
    created_at: datetime | None
    updated_at: datetime | None

    @classmethod
    def of(cls, out: visual_styles_api.VisualStyleOut | dict) -> VisualStylePreset:
        return from_rest(cls, out)


@strawberry.type
class QualityTier:
    id: str
    name: str
    description: str
    image_model: str
    video_model: str
    image_price_per_megapixel_usd: float | None
    video_price_usd: float | None
    max_usd_per_job: float
    allowed_on_plan: bool

    @classmethod
    def of(cls, out: visual_styles_api.QualityTierOut | dict) -> QualityTier:
        return from_rest(cls, out)


@strawberry.type
class VisualStylesCatalog:
    default_quality_tier: str
    fal_max_usd_per_job: float
    styles: list[VisualStylePreset]
    tiers: list[QualityTier]


@strawberry.type
class VisualStyleQuery:
    @strawberry.field
    def visual_styles(self, info: Info, origin: str | None = None) -> VisualStylesCatalog:
        raw = rest(visual_styles_api.list_visual_styles, info.context.tenant_id, info.context.db, origin=origin)
        return VisualStylesCatalog(
            default_quality_tier=raw["default_quality_tier"],
            fal_max_usd_per_job=raw["fal_max_usd_per_job"],
            styles=[VisualStylePreset.of(s) for s in raw["styles"]],
            tiers=[QualityTier.of(t) for t in raw["tiers"]],
        )

    @strawberry.field
    def visual_style(self, info: Info, id: str) -> VisualStylePreset:
        return VisualStylePreset.of(
            rest(visual_styles_api.get_visual_style, id, info.context.tenant_id, info.context.db)
        )


@strawberry.type
class VisualStyleMutation:
    @strawberry.mutation
    def create_visual_style(
        self,
        info: Info,
        slug: str,
        name: str,
        prompt_suffix: str,
        description: str = "",
        negative_prompt: str | None = None,
        default_quality_tier: str | None = None,
    ) -> VisualStylePreset:
        req = body(
            visual_styles_api.VisualStyleCreate,
            slug=slug,
            name=name,
            description=description,
            prompt_suffix=prompt_suffix,
            negative_prompt=negative_prompt,
            default_quality_tier=default_quality_tier,
        )
        return VisualStylePreset.of(
            rest(visual_styles_api.create_visual_style, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def update_visual_style(
        self,
        info: Info,
        id: str,
        name: str | None = strawberry.UNSET,
        description: str | None = strawberry.UNSET,
        prompt_suffix: str | None = strawberry.UNSET,
        negative_prompt: str | None = strawberry.UNSET,
        default_quality_tier: str | None = strawberry.UNSET,
    ) -> VisualStylePreset:
        req = body(
            visual_styles_api.VisualStylePatch,
            name=name,
            description=description,
            prompt_suffix=prompt_suffix,
            negative_prompt=negative_prompt,
            default_quality_tier=default_quality_tier,
        )
        return VisualStylePreset.of(
            rest(visual_styles_api.update_visual_style, id, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def delete_visual_style(self, info: Info, id: str) -> VisualStylePreset:
        return VisualStylePreset.of(
            rest(visual_styles_api.delete_visual_style, id, info.context.tenant_id, info.context.db)
        )


QUERY = VisualStyleQuery
MUTATION = VisualStyleMutation
