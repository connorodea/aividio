"""Talking AI avatar presenters slice in GraphQL parity with REST `/v1/avatars/*` (VS-10-004)."""

from __future__ import annotations

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import avatars_api
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class StockAvatar:
    id: str
    kind: str
    name: str
    role: str
    description: str
    default_voice: str
    gender: str
    style_preset: str
    license: str
    commercial_output_allowed: bool
    is_real_person: bool
    requires_consent: bool
    palette: JSON

    @classmethod
    def of(cls, out: avatars_api.StockAvatarOut) -> StockAvatar:
        return from_rest(cls, out)


@strawberry.type
class AvatarProviderInfo:
    id: str
    name: str
    license: str
    commercial_output_allowed: bool
    requires_external_credentials: bool
    requires_explicit_approval: bool
    description: str
    default_base_url: str | None
    configured: bool
    approved_for_live_calls: bool
    cost_per_minute_usd: float | None

    @classmethod
    def of(cls, out: avatars_api.AvatarProviderOut) -> AvatarProviderInfo:
        return from_rest(cls, out)


@strawberry.type
class CustomAvatarItem:
    id: uuid.UUID
    kind: str
    name: str
    description: str
    image_sha256: str
    license_attestation: str
    consent_attestation: JSON
    voice_id: str | None
    voice_consent_recorded: bool
    style_preset: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: avatars_api.CustomAvatarOut) -> CustomAvatarItem:
        return from_rest(cls, out)


@strawberry.type
class AvatarSceneItem:
    id: uuid.UUID
    avatar_id: str
    avatar_kind: str
    scene_type: str
    title: str
    script: str
    voice: str
    voice_consent_recorded: bool
    speed: float
    lipsync_provider: str
    lipsync_license: str
    commercial_output_allowed: bool
    width: int
    height: int
    fps: int
    background_color: str
    caption_style: str
    watermark_text: str
    status: str
    job_id: uuid.UUID | None
    output_sha256: str | None
    duration_ms: int | None
    disclosure: JSON
    provenance: JSON
    estimate: JSON
    artifacts: list[str]
    error: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: avatars_api.AvatarSceneOut) -> AvatarSceneItem:
        return from_rest(cls, out, artifacts=list(out.artifacts))


@strawberry.type
class AvatarDisclosure:
    scene_id: uuid.UUID
    ai_generated: bool
    disclosure: JSON
    provenance: JSON

    @classmethod
    def of(cls, out: avatars_api.AvatarDisclosureOut) -> AvatarDisclosure:
        return from_rest(cls, out)


@strawberry.type
class AvatarRenderResult:
    scene: AvatarSceneItem
    job_id: uuid.UUID | None
    probe: JSON | None
    artifacts: list[str]

    @classmethod
    def of(cls, out: avatars_api.AvatarRenderOut) -> AvatarRenderResult:
        return from_rest(cls, out, scene=AvatarSceneItem.of(out.scene), artifacts=list(out.artifacts))


@strawberry.type
class AvatarsQuery:
    @strawberry.field
    def stock_avatars(self, info: Info) -> list[StockAvatar]:
        return [StockAvatar.of(r) for r in rest(avatars_api.list_stock_avatars_endpoint, info.context.tenant_id)]

    @strawberry.field
    def stock_avatar(self, info: Info, avatar_id: str) -> StockAvatar:
        return StockAvatar.of(rest(avatars_api.get_stock_avatar_endpoint, avatar_id, info.context.tenant_id))

    @strawberry.field
    def avatar_providers(self, info: Info) -> list[AvatarProviderInfo]:
        return [
            AvatarProviderInfo.of(r)
            for r in rest(avatars_api.list_avatar_providers_endpoint, info.context.tenant_id, info.context.db)
        ]

    @strawberry.field
    def custom_avatars(self, info: Info, limit: int = 50) -> list[CustomAvatarItem]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        rows = rest(avatars_api.list_custom_avatars_endpoint, info.context.tenant_id, info.context.db, limit=limit)
        return [CustomAvatarItem.of(r) for r in rows]

    @strawberry.field
    def custom_avatar(self, info: Info, id: uuid.UUID) -> CustomAvatarItem:
        return CustomAvatarItem.of(
            rest(avatars_api.get_custom_avatar_endpoint, id, info.context.tenant_id, info.context.db)
        )

    @strawberry.field
    def avatar_scenes(
        self,
        info: Info,
        avatar_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[AvatarSceneItem]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        rows = rest(
            avatars_api.list_avatar_scenes_endpoint,
            info.context.tenant_id,
            info.context.db,
            avatar_id=avatar_id,
            status_filter=status,
            limit=limit,
        )
        return [AvatarSceneItem.of(r) for r in rows]

    @strawberry.field
    def avatar_scene(self, info: Info, id: uuid.UUID) -> AvatarSceneItem:
        return AvatarSceneItem.of(
            rest(avatars_api.get_avatar_scene_endpoint, id, info.context.tenant_id, info.context.db)
        )

    @strawberry.field
    def avatar_scene_disclosure(self, info: Info, id: uuid.UUID) -> AvatarDisclosure:
        return AvatarDisclosure.of(
            rest(avatars_api.get_avatar_scene_disclosure_endpoint, id, info.context.tenant_id, info.context.db)
        )


@strawberry.type
class AvatarsMutation:
    @strawberry.mutation
    def create_custom_avatar(
        self,
        info: Info,
        name: str,
        image_base64: str,
        license_attestation: str,
        consent_attestation: JSON,
        description: str = "",
        voice_id: str | None = None,
        voice_consent_attestation: str | None = None,
        style_preset: str = "studio_neutral",
    ) -> CustomAvatarItem:
        req = body(
            avatars_api.CustomAvatarCreateIn,
            name=name,
            description=description,
            image_base64=image_base64,
            license_attestation=license_attestation,
            consent_attestation=consent_attestation,
            voice_id=voice_id,
            voice_consent_attestation=voice_consent_attestation,
            style_preset=style_preset,
        )
        return CustomAvatarItem.of(
            rest(avatars_api.create_custom_avatar_endpoint, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def delete_custom_avatar(self, info: Info, id: uuid.UUID) -> bool:
        rest(avatars_api.delete_custom_avatar_endpoint, id, info.context.tenant_id, info.context.db)
        return True

    @strawberry.mutation
    def create_avatar_scene(
        self,
        info: Info,
        avatar_id: str,
        title: str,
        script: str,
        voice: str | None = None,
        voice_consent_attestation: str | None = None,
        speed: float = 1.0,
        lipsync_provider: str = "native_lipsync",
        width: int = 1080,
        height: int = 1920,
        fps: int = 30,
        background_color: str = "#111827",
        caption_style: str = "clean",
        watermark_text: str = "AI-GENERATED PRESENTER",
    ) -> AvatarSceneItem:
        req = body(
            avatars_api.AvatarSceneCreateIn,
            avatar_id=avatar_id,
            title=title,
            script=script,
            voice=voice,
            voice_consent_attestation=voice_consent_attestation,
            speed=speed,
            lipsync_provider=lipsync_provider,
            width=width,
            height=height,
            fps=fps,
            background_color=background_color,
            caption_style=caption_style,
            watermark_text=watermark_text,
        )
        return AvatarSceneItem.of(
            rest(avatars_api.create_avatar_scene_endpoint, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def update_avatar_scene(
        self,
        info: Info,
        id: uuid.UUID,
        avatar_id: str | None = strawberry.UNSET,
        title: str | None = strawberry.UNSET,
        script: str | None = strawberry.UNSET,
        voice: str | None = strawberry.UNSET,
        voice_consent_attestation: str | None = strawberry.UNSET,
        speed: float | None = strawberry.UNSET,
        lipsync_provider: str | None = strawberry.UNSET,
        width: int | None = strawberry.UNSET,
        height: int | None = strawberry.UNSET,
        fps: int | None = strawberry.UNSET,
        background_color: str | None = strawberry.UNSET,
        caption_style: str | None = strawberry.UNSET,
        watermark_text: str | None = strawberry.UNSET,
    ) -> AvatarSceneItem:
        req = body(
            avatars_api.AvatarSceneUpdateIn,
            avatar_id=avatar_id,
            title=title,
            script=script,
            voice=voice,
            voice_consent_attestation=voice_consent_attestation,
            speed=speed,
            lipsync_provider=lipsync_provider,
            width=width,
            height=height,
            fps=fps,
            background_color=background_color,
            caption_style=caption_style,
            watermark_text=watermark_text,
        )
        return AvatarSceneItem.of(
            rest(avatars_api.update_avatar_scene_endpoint, id, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def delete_avatar_scene(self, info: Info, id: uuid.UUID) -> bool:
        rest(avatars_api.delete_avatar_scene_endpoint, id, info.context.tenant_id, info.context.db)
        return True

    @strawberry.mutation
    def render_avatar_scene(
        self,
        info: Info,
        id: uuid.UUID,
        approve_external_provider: bool = False,
        async_job: bool = False,
    ) -> AvatarRenderResult:
        req = body(
            avatars_api.AvatarSceneRenderIn,
            approve_external_provider=approve_external_provider,
            async_job=async_job,
        )
        return AvatarRenderResult.of(
            rest(avatars_api.render_avatar_scene_endpoint, id, info.context.tenant_id, info.context.db, body=req)
        )


QUERY = AvatarsQuery
MUTATION = AvatarsMutation
