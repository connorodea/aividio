"""Voice Studio GraphQL slice (VS-10-006): tenant-private voice cloning, voice design, and voice changer."""

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import voice_cloning_api
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class VoiceModel:
    id: str
    name: str
    capabilities: list[str]
    license: str
    commercial_use: bool
    upstream: str
    provider: str
    notes: str

    @classmethod
    def of(cls, out: "voice_cloning_api.VoiceModelOut") -> "VoiceModel":
        return from_rest(cls, out)


@strawberry.type
class VoiceModelsCatalog:
    models: list[VoiceModel]
    blocked_non_commercial_models: JSON

    @classmethod
    def of(cls, out: "voice_cloning_api.VoiceModelsCatalogOut") -> "VoiceModelsCatalog":
        return from_rest(cls, out, models=[VoiceModel.of(m) for m in out.models])


@strawberry.type
class VoiceConsentPhrase:
    phrase_id: str
    phrase_text: str
    speaker_name: str | None
    policy: str
    min_recording_ms: int
    max_recording_ms: int

    @classmethod
    def of(cls, out: "voice_cloning_api.ConsentPhraseOut") -> "VoiceConsentPhrase":
        return from_rest(cls, out)


@strawberry.type
class CustomVoice:
    id: uuid.UUID
    voice_id: str
    kind: str
    name: str
    description: str
    language: str
    model_id: str
    model_license: str
    commercial_use_permitted: bool
    tenant_private: bool
    voicebox_profile_id: str | None
    sample_upload_id: uuid.UUID | None
    sample_sha256: str | None
    sample_duration_ms: int | None
    consent_recording_upload_id: uuid.UUID | None
    consent_phrase_id: str | None
    consent_attestation: JSON | None
    consent_attestation_sha256: str | None
    design_spec: JSON | None
    watermark_id: str
    preview_url: str
    provenance: JSON
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, out: "voice_cloning_api.CustomVoiceOut") -> "CustomVoice":
        return from_rest(cls, out)


@strawberry.type
class VoiceSynthesizeResult:
    voice_id: str
    duration_ms: int
    size_bytes: int
    sha256: str
    watermark_id: str
    model_id: str
    model_license: str
    ai_generated: bool
    provenance: JSON
    audio_base64: str

    @classmethod
    def of(cls, out: "voice_cloning_api.VoiceSynthesizeOut") -> "VoiceSynthesizeResult":
        return from_rest(cls, out)


@strawberry.type
class VoiceChangeRun:
    id: uuid.UUID
    source_upload_id: uuid.UUID
    target_voice_id: str
    model_id: str
    model_license: str
    source_kind: str
    output_format: str
    output_sha256: str
    duration_ms: int
    watermark_id: str
    output_url: str
    consent_attestation: JSON
    provenance: JSON
    created_at: datetime

    @classmethod
    def of(cls, out: "voice_cloning_api.VoiceChangeRunOut") -> "VoiceChangeRun":
        return from_rest(cls, out)


_CAPABILITIES = ("clone", "design", "change")
_VOICE_KINDS = ("cloned", "designed")


@strawberry.type
class VoiceStudioQuery:
    @strawberry.field
    def voice_studio_models(self, info: Info, capability: str | None = None) -> VoiceModelsCatalog:
        if capability is not None and capability not in _CAPABILITIES:
            raise ArgumentError(f"unknown capability; choose one of {', '.join(_CAPABILITIES)}")
        out = rest(
            voice_cloning_api.list_voice_studio_models,
            info.context.tenant_id,
            capability=capability,
        )
        return VoiceModelsCatalog.of(out)

    @strawberry.field
    def voice_consent_phrase(self, info: Info, speaker_name: str | None = None) -> VoiceConsentPhrase:
        out = rest(
            voice_cloning_api.get_voice_consent_phrase,
            info.context.tenant_id,
            speaker_name=speaker_name,
        )
        return VoiceConsentPhrase.of(out)

    @strawberry.field
    def custom_voices(self, info: Info, kind: str | None = None) -> list[CustomVoice]:
        if kind is not None and kind not in _VOICE_KINDS:
            raise ArgumentError(f"unknown kind; choose one of {', '.join(_VOICE_KINDS)}")
        outs = rest(
            voice_cloning_api.list_custom_voices,
            info.context.tenant_id,
            info.context.db,
            kind=kind,
        )
        return [CustomVoice.of(o) for o in outs]

    @strawberry.field
    def custom_voice(self, info: Info, voice_id: str) -> CustomVoice:
        out = rest(
            voice_cloning_api.get_custom_voice,
            voice_id,
            info.context.tenant_id,
            info.context.db,
        )
        return CustomVoice.of(out)

    @strawberry.field
    def voice_change_runs(self, info: Info, limit: int = 50) -> list[VoiceChangeRun]:
        if not 1 <= limit <= 200:
            raise ArgumentError("limit must be between 1 and 200")
        outs = rest(
            voice_cloning_api.list_voice_changes,
            info.context.tenant_id,
            info.context.db,
            limit=limit,
        )
        return [VoiceChangeRun.of(o) for o in outs]

    @strawberry.field
    def voice_change_run(self, info: Info, run_id: uuid.UUID) -> VoiceChangeRun:
        out = rest(
            voice_cloning_api.get_voice_change,
            run_id,
            info.context.tenant_id,
            info.context.db,
        )
        return VoiceChangeRun.of(out)


@strawberry.type
class VoiceStudioMutation:
    @strawberry.mutation
    def clone_voice(
        self,
        info: Info,
        name: str,
        sample_upload_id: uuid.UUID,
        consent_attestation: JSON,
        description: str = "",
        language: str = "en-us",
        model_id: str | None = strawberry.UNSET,
        voicebox_profile_id: str | None = strawberry.UNSET,
    ) -> CustomVoice:
        req = body(
            voice_cloning_api.VoiceCloneIn,
            name=name,
            sample_upload_id=sample_upload_id,
            consent_attestation=consent_attestation,
            description=description,
            language=language,
            model_id=model_id,
            voicebox_profile_id=voicebox_profile_id,
        )
        out = rest(voice_cloning_api.clone_voice, req, info.context.tenant_id, info.context.db)
        return CustomVoice.of(out)

    @strawberry.mutation
    def design_voice(
        self,
        info: Info,
        name: str,
        description: str,
        language: str | None = strawberry.UNSET,
        model_id: str | None = strawberry.UNSET,
        gender: str | None = strawberry.UNSET,
        age_group: str | None = strawberry.UNSET,
        accent: str | None = strawberry.UNSET,
        tone: str | None = strawberry.UNSET,
        pitch_semitones: float | None = strawberry.UNSET,
        pace: float | None = strawberry.UNSET,
        warmth: float | None = strawberry.UNSET,
    ) -> CustomVoice:
        req = body(
            voice_cloning_api.VoiceDesignIn,
            name=name,
            description=description,
            language=language,
            model_id=model_id,
            gender=gender,
            age_group=age_group,
            accent=accent,
            tone=tone,
            pitch_semitones=pitch_semitones,
            pace=pace,
            warmth=warmth,
        )
        out = rest(voice_cloning_api.design_voice, req, info.context.tenant_id, info.context.db)
        return CustomVoice.of(out)

    @strawberry.mutation
    def update_custom_voice(
        self,
        info: Info,
        voice_id: str,
        name: str | None = strawberry.UNSET,
        description: str | None = strawberry.UNSET,
        pitch_semitones: float | None = strawberry.UNSET,
        pace: float | None = strawberry.UNSET,
        warmth: float | None = strawberry.UNSET,
    ) -> CustomVoice:
        req = body(
            voice_cloning_api.CustomVoicePatchIn,
            name=name,
            description=description,
            pitch_semitones=pitch_semitones,
            pace=pace,
            warmth=warmth,
        )
        out = rest(voice_cloning_api.update_custom_voice, voice_id, req, info.context.tenant_id, info.context.db)
        return CustomVoice.of(out)

    @strawberry.mutation
    def delete_custom_voice(self, info: Info, voice_id: str) -> bool:
        rest(voice_cloning_api.delete_custom_voice, voice_id, info.context.tenant_id, info.context.db)
        return True

    @strawberry.mutation
    def synthesize_custom_voice(
        self,
        info: Info,
        voice_id: str,
        text: str,
        speed: float | None = strawberry.UNSET,
    ) -> VoiceSynthesizeResult:
        req = body(voice_cloning_api.VoiceSynthesizeIn, text=text, speed=speed)
        out = rest(voice_cloning_api.synthesize_custom_voice, voice_id, req, info.context.tenant_id, info.context.db)
        return VoiceSynthesizeResult.of(out)

    @strawberry.mutation
    def change_voice(
        self,
        info: Info,
        source_upload_id: uuid.UUID,
        target_voice_id: str,
        consent_attestation: JSON,
        model_id: str | None = strawberry.UNSET,
        pitch_shift_semitones: float | None = strawberry.UNSET,
    ) -> VoiceChangeRun:
        req = body(
            voice_cloning_api.VoiceChangeIn,
            source_upload_id=source_upload_id,
            target_voice_id=target_voice_id,
            consent_attestation=consent_attestation,
            model_id=model_id,
            pitch_shift_semitones=pitch_shift_semitones,
        )
        out = rest(voice_cloning_api.change_voice, req, info.context.tenant_id, info.context.db)
        return VoiceChangeRun.of(out)

    @strawberry.mutation
    def delete_voice_change_run(self, info: Info, run_id: uuid.UUID) -> bool:
        rest(voice_cloning_api.delete_voice_change, run_id, info.context.tenant_id, info.context.db)
        return True


QUERY = VoiceStudioQuery
MUTATION = VoiceStudioMutation
