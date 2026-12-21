"""Self-avatars slice: custom avatar of yourself in GraphQL parity with REST (VS-10-005)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime

import strawberry

from video_studio import self_avatars_api
from video_studio.gql.context import ArgumentError, Info, from_rest, rest


@strawberry.type
class SelfAvatarConsentTemplate:
    template_statement: str
    self_only: bool
    requires_recorded_video: bool
    requires_recorded_consent_statement: bool
    deletion_on_request: bool
    source_video_requirements_json: str
    consent_recording_requirements_json: str
    commercial_lipsync_providers_json: str
    prohibited_non_commercial_providers: list[str]
    voice_consent_reuse_json: str

    @classmethod
    def of(cls, out: self_avatars_api.SelfAvatarConsentTemplateOut) -> SelfAvatarConsentTemplate:
        return cls(
            template_statement=out.template_statement,
            self_only=out.self_only,
            requires_recorded_video=out.requires_recorded_video,
            requires_recorded_consent_statement=out.requires_recorded_consent_statement,
            deletion_on_request=out.deletion_on_request,
            source_video_requirements_json=json.dumps(out.source_video_requirements, sort_keys=True),
            consent_recording_requirements_json=json.dumps(out.consent_recording_requirements, sort_keys=True),
            commercial_lipsync_providers_json=json.dumps(out.commercial_lipsync_providers, sort_keys=True),
            prohibited_non_commercial_providers=list(out.prohibited_non_commercial_providers),
            voice_consent_reuse_json=json.dumps(out.voice_consent_reuse, sort_keys=True),
        )


@strawberry.type
class SelfAvatarItem:
    id: uuid.UUID
    name: str
    description: str
    account_holder_name: str
    source_video_sha256: str
    source_video_duration_ms: int
    source_video_width: int
    source_video_height: int
    portrait_sha256: str
    consent_recording_sha256: str
    consent_recording_duration_ms: int
    consent_method: str
    consent_recorded: bool
    default_voice: str
    voice_consent_recorded: bool
    style_preset: str
    watermark_text: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: self_avatars_api.SelfAvatarOut) -> SelfAvatarItem:
        return from_rest(cls, out)


@strawberry.type
class SelfAvatarConsent:
    avatar_id: uuid.UUID
    account_holder_name: str
    consent_method: str
    consent_recording_sha256: str
    consent_recording_duration_ms: int
    consent_attestation_json: str
    source_video_sha256: str
    voice_consent_recorded: bool
    created_at: datetime

    @classmethod
    def of(cls, out: self_avatars_api.SelfAvatarConsentOut) -> SelfAvatarConsent:
        return from_rest(
            cls,
            out,
            consent_attestation_json=json.dumps(out.consent_attestation, sort_keys=True, default=str),
        )


@strawberry.type
class SelfAvatarRenderItem:
    id: uuid.UUID
    avatar_id: uuid.UUID
    title: str
    script: str
    voice: str
    voice_consent_recorded: bool
    speed: float
    lipsync_provider: str
    lipsync_license: str
    width: int
    height: int
    fps: int
    background_color: str
    caption_style: str
    watermark_text: str
    status: str
    output_sha256: str | None
    duration_ms: int | None
    disclosure_json: str
    provenance_json: str
    artifacts_json: str
    error: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: self_avatars_api.SelfAvatarRenderOut) -> SelfAvatarRenderItem:
        return from_rest(
            cls,
            out,
            disclosure_json=json.dumps(out.disclosure, sort_keys=True, default=str),
            provenance_json=json.dumps(out.provenance, sort_keys=True, default=str),
            artifacts_json=json.dumps(out.artifacts, sort_keys=True),
        )


@strawberry.type
class SelfAvatarDeletionReceipt:
    deleted: bool
    avatar_id: uuid.UUID
    deleted_at: datetime
    renders_removed: int
    files_removed: int
    source_video_purged: bool
    consent_recording_purged: bool

    @classmethod
    def of(cls, out: self_avatars_api.SelfAvatarDeletionReceiptOut) -> SelfAvatarDeletionReceipt:
        return from_rest(cls, out)


@strawberry.type
class SelfAvatarRenderDeletionReceipt:
    deleted: bool
    avatar_id: uuid.UUID
    render_id: uuid.UUID
    deleted_at: datetime
    files_removed: int

    @classmethod
    def of(cls, out: self_avatars_api.SelfAvatarRenderDeletionReceiptOut) -> SelfAvatarRenderDeletionReceipt:
        return from_rest(cls, out)


@strawberry.type
class SelfAvatarQuery:
    @strawberry.field
    def self_avatar_consent_template(self, info: Info) -> SelfAvatarConsentTemplate:
        out = rest(self_avatars_api.get_consent_template, info.context.tenant_id)
        return SelfAvatarConsentTemplate.of(out)

    @strawberry.field
    def self_avatars(self, info: Info, limit: int = 50) -> list[SelfAvatarItem]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        outs = rest(self_avatars_api.list_self_avatars, info.context.tenant_id, info.context.db, limit=limit)
        return [SelfAvatarItem.of(o) for o in outs]

    @strawberry.field
    def self_avatar(self, info: Info, id: uuid.UUID) -> SelfAvatarItem:
        out = rest(self_avatars_api.get_self_avatar, id, info.context.tenant_id, info.context.db)
        return SelfAvatarItem.of(out)

    @strawberry.field
    def self_avatar_consent(self, info: Info, avatar_id: uuid.UUID) -> SelfAvatarConsent:
        out = rest(self_avatars_api.get_self_avatar_consent, avatar_id, info.context.tenant_id, info.context.db)
        return SelfAvatarConsent.of(out)

    @strawberry.field
    def self_avatar_renders(self, info: Info, avatar_id: uuid.UUID, limit: int = 50) -> list[SelfAvatarRenderItem]:
        if not 1 <= limit <= 100:
            raise ArgumentError("limit must be between 1 and 100")
        outs = rest(
            self_avatars_api.list_self_avatar_renders,
            avatar_id,
            info.context.tenant_id,
            info.context.db,
            limit=limit,
        )
        return [SelfAvatarRenderItem.of(o) for o in outs]

    @strawberry.field
    def self_avatar_render(self, info: Info, avatar_id: uuid.UUID, render_id: uuid.UUID) -> SelfAvatarRenderItem:
        out = rest(
            self_avatars_api.get_self_avatar_render,
            avatar_id,
            render_id,
            info.context.tenant_id,
            info.context.db,
        )
        return SelfAvatarRenderItem.of(out)


@strawberry.type
class SelfAvatarMutation:
    @strawberry.mutation
    def delete_self_avatar(self, info: Info, id: uuid.UUID) -> SelfAvatarDeletionReceipt:
        out = rest(self_avatars_api.delete_self_avatar, id, info.context.tenant_id, info.context.db)
        return SelfAvatarDeletionReceipt.of(out)

    @strawberry.mutation
    def delete_self_avatar_render(
        self, info: Info, avatar_id: uuid.UUID, render_id: uuid.UUID
    ) -> SelfAvatarRenderDeletionReceipt:
        out = rest(
            self_avatars_api.delete_self_avatar_render,
            avatar_id,
            render_id,
            info.context.tenant_id,
            info.context.db,
        )
        return SelfAvatarRenderDeletionReceipt.of(out)


QUERY = SelfAvatarQuery
MUTATION = SelfAvatarMutation
