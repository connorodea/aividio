"""Characters & photo-effects GraphQL slice: mirrors REST CharacterOut and PhotoEffectClipOut."""

from __future__ import annotations

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import characters_api
from video_studio.gql.context import Info, from_rest, rest


@strawberry.type
class ConsentAttestation:
    who: str
    when: str
    scope: str
    confirmed: bool
    attested_by: str | None

    @classmethod
    def of(cls, out: characters_api.ConsentAttestationOut) -> ConsentAttestation:
        return from_rest(cls, out)


@strawberry.type
class CharacterReference:
    reference_id: str
    filename: str
    canonical_ext: str
    sha256: str
    size_bytes: int
    width: int
    height: int
    label: str | None
    created_at: str

    @classmethod
    def of(cls, out: characters_api.CharacterReferenceOut) -> CharacterReference:
        return from_rest(cls, out)


@strawberry.type
class Character:
    id: uuid.UUID
    name: str
    slug: str
    kind: str
    description: str | None
    appearance_notes: str | None
    rig_id: str | None
    doodle_sheet: JSON | None
    default_voice: str | None
    depicts_real_person: bool
    consent_attestation: ConsentAttestation | None
    rights_basis: str
    training_status: str
    training_version: int
    identity_hash: str | None
    pose_sheet_sha256: str | None
    pose_sheet_size_bytes: int | None
    references: list[CharacterReference]
    reference_count: int
    jobs_used_count: int
    recent_job_ids: list[str]
    storage_bytes: int
    trained_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: characters_api.CharacterOut) -> Character:
        return from_rest(
            cls,
            out,
            consent_attestation=ConsentAttestation.of(out.consent_attestation) if out.consent_attestation else None,
            references=[CharacterReference.of(r) for r in out.references],
        )


@strawberry.type
class PhotoEffectClip:
    id: uuid.UUID
    effect: str
    motion: str
    aspect: str
    width: int
    height: int
    fps: int
    duration_ms: int
    caption_text: str | None
    character_id: uuid.UUID | None
    source_media_id: str | None
    source_sha256: str
    output_sha256: str
    output_size_bytes: int
    depicts_real_person: bool
    consent_attestation: ConsentAttestation | None
    rights_basis: str
    verify: JSON
    provenance: JSON
    created_at: datetime

    @classmethod
    def of(cls, out: characters_api.PhotoEffectClipOut) -> PhotoEffectClip:
        return from_rest(
            cls,
            out,
            consent_attestation=ConsentAttestation.of(out.consent_attestation) if out.consent_attestation else None,
        )


@strawberry.type
class CharacterQuery:
    @strawberry.field
    def characters(self, info: Info) -> list[Character]:
        outs = rest(characters_api.list_characters_route, info.context.tenant_id)
        return [Character.of(o) for o in outs]

    @strawberry.field
    def character(self, info: Info, id: uuid.UUID) -> Character:
        return Character.of(rest(characters_api.get_character_route, str(id), info.context.tenant_id))

    @strawberry.field
    def photo_effects(self, info: Info) -> list[PhotoEffectClip]:
        outs = rest(characters_api.list_photo_effects_route, info.context.tenant_id)
        return [PhotoEffectClip.of(o) for o in outs]

    @strawberry.field
    def photo_effect(self, info: Info, id: uuid.UUID) -> PhotoEffectClip:
        return PhotoEffectClip.of(rest(characters_api.get_photo_effect_route, str(id), info.context.tenant_id))


@strawberry.type
class CharacterMutation:
    @strawberry.mutation(description="Delete a tenant-owned character; returns the deleted UUID.")
    def delete_character(self, info: Info, id: uuid.UUID) -> uuid.UUID:
        return rest(characters_api.delete_character_route, str(id), info.context.tenant_id).id

    @strawberry.mutation(description="Delete a tenant-owned photo-to-effect clip; returns the deleted UUID.")
    def delete_photo_effect(self, info: Info, id: uuid.UUID) -> uuid.UUID:
        return rest(characters_api.delete_photo_effect_route, str(id), info.context.tenant_id).id


QUERY = CharacterQuery
MUTATION = CharacterMutation
