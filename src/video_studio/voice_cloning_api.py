"""Tenant-private voice cloning, voice design, and voice changer REST API (VS-10-006 / F-45, F-46, F-47).

GET    /v1/voice-studio/models                  list commercial-licensed models and blocked non-commercial policy
GET    /v1/voice-studio/consent-phrase          fetch a deterministic account-holder consent phrase challenge
GET    /v1/voice-studio/voices                  list this tenant's private cloned and designed voices
POST   /v1/voice-studio/voices/clone            clone the account holder's voice (requires recorded consent phrase)
POST   /v1/voice-studio/voices/design           design a reusable synthetic voice from a text description
GET    /v1/voice-studio/voices/{voice_id}       inspect one tenant custom voice (404 for another tenant's)
PATCH  /v1/voice-studio/voices/{voice_id}       update name/description/design_spec of a tenant custom voice
DELETE /v1/voice-studio/voices/{voice_id}       permanently delete a tenant custom voice and scrub stored files
GET    /v1/voice-studio/voices/{voice_id}/preview     download watermarked WAV preview (404 for another tenant's)
POST   /v1/voice-studio/voices/{voice_id}/synthesize  synthesize speech WAV with provenance & watermark
POST   /v1/voice-studio/change                  convert voice on an uploaded audio or video (requires consent)
GET    /v1/voice-studio/changes                 list this tenant's voice-changer runs
GET    /v1/voice-studio/changes/{run_id}        inspect one voice-changer run (404 for another tenant's)
GET    /v1/voice-studio/changes/{run_id}/output download the converted audio/video output (404 for another tenant's)
DELETE /v1/voice-studio/changes/{run_id}        delete a voice-changer run and scrub its output file
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from video_studio import ingest, voice_cloning, voicebox
from video_studio.api import DbSession, TenantId, _unprocessable
from video_studio.audio import wav_duration_ms
from video_studio.config import get_settings
from video_studio.db import CustomVoice, Upload, UploadStatus, VoiceChangeRun, utcnow
from video_studio.dubbing import ConsentAttestation
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.voice_cloning import (
    BLOCKED_NON_COMMERCIAL_MODELS,
    CUSTOM_PREFIX,
    MAX_CONSENT_DURATION_MS,
    MAX_SAMPLE_DURATION_MS,
    MIN_CONSENT_DURATION_MS,
    MIN_SAMPLE_DURATION_MS,
    VALID_AGE_GROUPS,
    VALID_GENDERS,
    VALID_TONES,
    VoiceCapability,
    VoiceCloneConsentAttestation,
    VoiceKind,
    VoicePolicyError,
)

router = APIRouter()

MAX_CUSTOM_VOICES_PER_TENANT = 50


# ---------------------------------------------------------------------------
# Request & response schemas
# ---------------------------------------------------------------------------


class VoiceModelOut(BaseModel):
    id: str
    name: str
    capabilities: list[str]
    license: str
    commercial_use: bool
    upstream: str
    provider: str
    notes: str


class VoiceModelsCatalogOut(BaseModel):
    models: list[VoiceModelOut]
    blocked_non_commercial_models: dict[str, str]


class ConsentPhraseOut(BaseModel):
    phrase_id: str
    phrase_text: str
    speaker_name: str | None = None
    external_provider: str | None = None
    policy: str
    min_recording_ms: int
    max_recording_ms: int


class VoiceCloneIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    language: str = Field(default="en-us", min_length=2, max_length=16)
    model_id: str | None = Field(default=None, min_length=2, max_length=64)
    sample_upload_id: uuid.UUID
    voicebox_profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    external_provider: Literal["elevenlabs", "replicate"] | None = None
    consent_attestation: VoiceCloneConsentAttestation

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("language")
    @classmethod
    def _clean_lang(cls, v: str) -> str:
        return v.strip().lower()

    @model_validator(mode="after")
    def _single_clone_destination(self) -> VoiceCloneIn:
        if self.external_provider is not None and self.voicebox_profile_id is not None:
            raise ValueError(
                "external_provider and voicebox_profile_id cannot both be set; choose a single clone destination"
            )
        return self


class VoiceDesignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=10, max_length=1000)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    model_id: str | None = Field(default=None, min_length=2, max_length=64)
    gender: Literal["female", "male", "neutral"] | None = None
    age_group: Literal["young_adult", "adult", "middle_aged", "mature"] | None = None
    accent: str | None = Field(default=None, min_length=2, max_length=40)
    tone: Literal["warm", "bright", "calm", "energetic", "authoritative", "conversational", "dramatic"] | None = None
    pitch_semitones: float | None = Field(default=None, ge=-6.0, le=6.0, allow_inf_nan=False)
    pace: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    warmth: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)

    @field_validator("name", "description")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned


class CustomVoicePatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    pitch_semitones: float | None = Field(default=None, ge=-6.0, le=6.0, allow_inf_nan=False)
    pace: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    warmth: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str | None) -> str | None:
        return None if v is None else " ".join(v.split())


class CustomVoiceOut(BaseModel):
    id: uuid.UUID
    voice_id: str
    kind: VoiceKind
    name: str
    description: str
    language: str
    model_id: str
    model_license: str
    commercial_use_permitted: bool
    tenant_private: bool = True
    voicebox_profile_id: str | None = None
    sample_upload_id: uuid.UUID | None = None
    sample_sha256: str | None = None
    sample_duration_ms: int | None = None
    consent_recording_upload_id: uuid.UUID | None = None
    consent_phrase_id: str | None = None
    consent_attestation: dict[str, Any] | None = None
    consent_attestation_sha256: str | None = None
    design_spec: dict[str, Any] | None = None
    watermark_id: str
    preview_url: str
    provenance: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class VoiceSynthesizeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2000)
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)

    @field_validator("text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("text must not be blank")
        return cleaned


class VoiceSynthesizeOut(BaseModel):
    voice_id: str
    duration_ms: int
    size_bytes: int
    sha256: str
    watermark_id: str
    model_id: str
    model_license: str
    ai_generated: bool = True
    provenance: dict[str, Any]
    audio_base64: str


class VoiceChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_upload_id: uuid.UUID
    target_voice_id: str = Field(min_length=4, max_length=80)
    model_id: str | None = Field(default=None, min_length=2, max_length=64)
    pitch_shift_semitones: float | None = Field(default=None, ge=-6.0, le=6.0, allow_inf_nan=False)
    consent_attestation: ConsentAttestation


class VoiceChangeRunOut(BaseModel):
    id: uuid.UUID
    source_upload_id: uuid.UUID
    target_voice_id: str
    model_id: str
    model_license: str
    source_kind: Literal["audio", "video"]
    output_format: Literal["wav", "mp4"]
    output_sha256: str
    duration_ms: int
    watermark_id: str
    output_url: str
    consent_attestation: dict[str, Any]
    provenance: dict[str, Any]
    created_at: datetime


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _voice_out(row: CustomVoice) -> CustomVoiceOut:
    vid = f"{CUSTOM_PREFIX}{row.id}"
    return CustomVoiceOut(
        id=row.id,
        voice_id=vid,
        kind=row.kind,  # type: ignore[arg-type]
        name=row.name,
        description=row.description,
        language=row.language,
        model_id=row.model_id,
        model_license=row.model_license,
        commercial_use_permitted=row.commercial_use_permitted,
        tenant_private=True,
        voicebox_profile_id=row.voicebox_profile_id,
        sample_upload_id=row.sample_upload_id,
        sample_sha256=row.sample_sha256,
        sample_duration_ms=row.sample_duration_ms,
        consent_recording_upload_id=row.consent_recording_upload_id,
        consent_phrase_id=row.consent_phrase_id,
        consent_attestation=row.consent_attestation,
        consent_attestation_sha256=row.consent_attestation_sha256,
        design_spec=row.design_spec,
        watermark_id=row.watermark_id,
        preview_url=f"/v1/voice-studio/voices/{row.id}/preview",
        provenance=row.provenance,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _change_out(row: VoiceChangeRun) -> VoiceChangeRunOut:
    return VoiceChangeRunOut(
        id=row.id,
        source_upload_id=row.source_upload_id,
        target_voice_id=row.target_voice_id,
        model_id=row.model_id,
        model_license=row.model_license,
        source_kind=row.source_kind,  # type: ignore[arg-type]
        output_format=row.output_format,  # type: ignore[arg-type]
        output_sha256=row.output_sha256,
        duration_ms=row.duration_ms,
        watermark_id=row.watermark_id,
        output_url=f"/v1/voice-studio/changes/{row.id}/output",
        consent_attestation=row.consent_attestation,
        provenance=row.provenance,
        created_at=row.created_at,
    )


def _owned_voice_or_404(db: Session, tenant_id: uuid.UUID, voice_id: str) -> CustomVoice:
    raw = voice_id[len(CUSTOM_PREFIX) :] if voice_id.startswith(CUSTOM_PREFIX) else voice_id
    try:
        uid = uuid.UUID(raw)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "custom voice not found") from exc
    row = voice_cloning.get_owned_voice(db, tenant_id, uid)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "custom voice not found")
    return row


def _owned_change_or_404(db: Session, tenant_id: uuid.UUID, run_id: uuid.UUID) -> VoiceChangeRun:
    row = db.get(VoiceChangeRun, run_id)
    if row is None or row.tenant_id != tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "voice change run not found")
    return row


def _owned_upload_or_404(
    db: Session, tenant_id: uuid.UUID, upload_id: uuid.UUID, *, allowed_kinds: tuple[str, ...], field_name: str
) -> tuple[Upload, str]:
    up = db.get(Upload, upload_id)
    if up is None or up.tenant_id != tenant_id or up.status == UploadStatus.DELETED:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    if up.status != UploadStatus.READY:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{field_name} upload is {up.status.value}, not ready")
    kind = ingest.upload_kind(up.filename)
    if kind not in allowed_kinds:
        raise _unprocessable(
            field_name,
            f"expected {' or '.join(allowed_kinds)} upload, got {kind}",
        )
    return up, kind


def _enforce_voice_limit(db: Session, tenant_id: uuid.UUID) -> None:
    count = len(voice_cloning.list_tenant_voices(db, tenant_id))
    if count >= MAX_CUSTOM_VOICES_PER_TENANT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"custom voice limit reached ({MAX_CUSTOM_VOICES_PER_TENANT}); delete unused voices first",
        )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/v1/voice-studio/models", response_model=VoiceModelsCatalogOut)
def list_voice_studio_models(
    tenant_id: TenantId,
    capability: Annotated[VoiceCapability | None, Query()] = None,
) -> VoiceModelsCatalogOut:
    """List commercial-licensed voice cloning, voice design, and voice changer models."""
    _ = tenant_id
    return VoiceModelsCatalogOut(
        models=[VoiceModelOut(**m) for m in voice_cloning.list_commercial_models(capability)],
        blocked_non_commercial_models=dict(BLOCKED_NON_COMMERCIAL_MODELS),
    )


@router.get("/v1/voice-studio/consent-phrase", response_model=ConsentPhraseOut)
def get_voice_consent_phrase(
    tenant_id: TenantId,
    speaker_name: Annotated[str | None, Query(max_length=120)] = None,
    external_provider: Annotated[Literal["elevenlabs", "replicate"] | None, Query()] = None,
) -> ConsentPhraseOut:
    """Generate the required account-holder consent phrase to record before cloning a voice."""
    settings = get_settings()
    try:
        data = voice_cloning.build_consent_phrase(
            settings.signing_secret,
            tenant_id,
            speaker_name,
            external_provider=external_provider,
        )
    except VoicePolicyError as exc:
        raise _unprocessable("speaker_name", str(exc)) from exc
    return ConsentPhraseOut(**data)


@router.get("/v1/voice-studio/voices", response_model=list[CustomVoiceOut])
def list_custom_voices(
    tenant_id: TenantId,
    db: DbSession,
    kind: Annotated[VoiceKind | None, Query()] = None,
    provider: Annotated[str | None, Query(max_length=64)] = None,
    language: Annotated[str | None, Query(max_length=16)] = None,
    search: Annotated[str | None, Query(max_length=120)] = None,
) -> list[CustomVoiceOut]:
    """List this tenant's private cloned and designed voices with optional filtering."""
    rows = voice_cloning.list_tenant_voices(
        db,
        tenant_id,
        kind=kind,
        provider=provider,
        language=language,
        search=search,
    )
    return [_voice_out(r) for r in rows]


@router.post("/v1/voice-studio/voices/clone", response_model=CustomVoiceOut, status_code=status.HTTP_201_CREATED)
def clone_voice(body: VoiceCloneIn, tenant_id: TenantId, db: DbSession) -> CustomVoiceOut:
    """Clone the account holder's own voice using a commercial-licensed model and recorded consent phrase."""
    settings = get_settings()
    _enforce_voice_limit(db, tenant_id)

    ext_req = body.external_provider
    if ext_req is not None and body.voicebox_profile_id is not None:
        raise _unprocessable(
            "voicebox_profile_id",
            "external_provider and voicebox_profile_id cannot both be set; choose a single clone destination",
        )
    try:
        if ext_req is not None:
            ext_model = voice_cloning.EXTERNAL_CLONE_MODELS[ext_req]
            if body.model_id is not None:
                cleaned_mid = body.model_id.strip().lower()
                allowed_mids = {ext_model.id} | ({"chatterbox-tts"} if ext_req == "replicate" else set())
                if cleaned_mid not in allowed_mids:
                    raise VoicePolicyError(
                        f"external_provider={ext_req!r} cannot be combined with model_id={body.model_id!r}; "
                        f"omit model_id or use {ext_model.id!r}"
                    )
            model = ext_model
        else:
            model = voice_cloning.resolve_model(body.model_id, "clone")
        voice_cloning.check_no_impersonation(body.name, field="name")
        voice_cloning.check_no_impersonation(body.description, field="description")
        voice_cloning.check_no_impersonation(body.consent_attestation.speaker_name, field="speaker_name")
        voice_cloning.check_no_impersonation(body.consent_attestation.rights_holder, field="rights_holder")
        phrase_check = voice_cloning.verify_consent_phrase_match(
            signing_secret=settings.signing_secret,
            tenant_id=tenant_id,
            speaker_name=body.consent_attestation.speaker_name,
            phrase_id=body.consent_attestation.consent_phrase_id,
            recorded_transcript=body.consent_attestation.recorded_transcript,
            external_provider=ext_req,
        )
    except VoicePolicyError as exc:
        raise _unprocessable("voice_clone", str(exc)) from exc

    if body.sample_upload_id == body.consent_attestation.consent_recording_upload_id:
        raise _unprocessable(
            "consent_recording_upload_id",
            "consent recording must be a separate audio upload from the voice sample",
        )

    # Verify tenant ownership & readiness of both uploads (another tenant's upload -> 404).
    _owned_upload_or_404(db, tenant_id, body.sample_upload_id, allowed_kinds=("audio",), field_name="sample_upload_id")
    _owned_upload_or_404(
        db,
        tenant_id,
        body.consent_attestation.consent_recording_upload_id,
        allowed_kinds=("audio",),
        field_name="consent_recording_upload_id",
    )

    if body.voicebox_profile_id is not None:
        problem = voicebox.check_choice(settings, db, tenant_id, f"{voicebox.PREFIX}{body.voicebox_profile_id}")
        if problem:
            raise _unprocessable("voicebox_profile_id", problem)

    sample_path = ingest.source_path(settings.data_dir, tenant_id, body.sample_upload_id)
    consent_path = ingest.source_path(
        settings.data_dir, tenant_id, body.consent_attestation.consent_recording_upload_id
    )
    try:
        sample_info = voice_cloning.inspect_audio_upload(
            sample_path,
            label="voice sample",
            min_ms=MIN_SAMPLE_DURATION_MS,
            max_ms=MAX_SAMPLE_DURATION_MS,
            require_audible=True,
        )
        consent_info = voice_cloning.inspect_audio_upload(
            consent_path,
            label="consent recording",
            min_ms=MIN_CONSENT_DURATION_MS,
            max_ms=MAX_CONSENT_DURATION_MS,
            require_audible=True,
        )
    except VoicePolicyError as exc:
        raise _unprocessable("audio", str(exc)) from exc

    voice_uuid = uuid.uuid4()
    wm_id = voice_cloning.watermark_id_for(tenant_id, voice_uuid, "cloned")
    consent_record = {
        **body.consent_attestation.model_dump(mode="json"),
        "phrase_verification": phrase_check,
        "consent_recording_duration_ms": consent_info["duration_ms"],
        "consent_recording_rms_dbfs": consent_info["rms_dbfs"],
        "consent_recording_sha256": consent_info["sha256"],
    }
    consent_sha = hashlib.sha256(json.dumps(consent_record, sort_keys=True).encode("utf-8")).hexdigest()
    design_spec = {
        **sample_info["derived_profile"],
        "language": body.language,
    }
    provenance = voice_cloning.build_voice_provenance(
        voice_id=f"{CUSTOM_PREFIX}{voice_uuid}",
        kind="cloned",
        model=model,
        watermark_id=wm_id,
        consent_attestation_sha256=consent_sha,
        sample_sha256=sample_info["sha256"],
        consent_recording_sha256=consent_info["sha256"],
        design_spec=design_spec,
    )

    now = utcnow()
    ext_clone: dict[str, Any] | None = None
    if ext_req is not None:
        vdir_custody = voice_cloning.voice_dir(settings.data_dir, tenant_id, voice_uuid) / "custody"
        provider_consent = {
            "who": body.consent_attestation.speaker_name,
            "when": now.isoformat(),
            "scope": f"voice_studio:{tenant_id}:{ext_req}",
            "confirmed": True,
        }
        try:
            ext_clone = voice_cloning.clone_voice_on_provider(
                ext_req,
                name=body.name,
                audio_samples=[sample_path],
                consent_attestation=provider_consent,
                description=body.description,
                api_key=settings.elevenlabs_api_key if ext_req == "elevenlabs" else settings.replicate_api_token,
                custody_dir=vdir_custody if ext_req == "replicate" else None,
                allowed_sample_root=settings.data_dir,
            )
        except VoicePolicyError as exc:
            voice_cloning.delete_voice_files(settings.data_dir, tenant_id, voice_uuid)
            raise _unprocessable("external_provider", str(exc)) from exc
        except ProviderError as exc:
            voice_cloning.delete_voice_files(settings.data_dir, tenant_id, voice_uuid)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    try:
        if ext_clone is not None:
            provenance = {
                **provenance,
                "external_provider": ext_clone["provider"],
                "external_voice_id": ext_clone["voice_id"],
                "external_remote_managed": bool(ext_clone.get("remote_managed", False)),
                "external_sample_sha256s": list(ext_clone.get("sample_sha256s") or []),
                **(
                    {"external_reference_audio": ext_clone["reference_audio"]}
                    if ext_clone.get("reference_audio")
                    else {}
                ),
            }

        row = CustomVoice(
            id=voice_uuid,
            tenant_id=tenant_id,
            kind="cloned",
            name=body.name,
            description=body.description,
            language=body.language,
            model_id=model.id,
            model_license=model.license,
            commercial_use_permitted=model.commercial_use,
            voicebox_profile_id=body.voicebox_profile_id,
            sample_upload_id=body.sample_upload_id,
            sample_sha256=sample_info["sha256"],
            sample_duration_ms=sample_info["duration_ms"],
            consent_recording_upload_id=body.consent_attestation.consent_recording_upload_id,
            consent_recording_sha256=consent_info["sha256"],
            consent_phrase_id=body.consent_attestation.consent_phrase_id,
            consent_attestation=consent_record,
            consent_attestation_sha256=consent_sha,
            design_spec=design_spec,
            watermark_id=wm_id,
            provenance=provenance,
            created_at=now,
            updated_at=now,
        )
        preview_path = voice_cloning.ensure_voice_preview(settings, row, db=db)
        row.preview_object_key = str(preview_path.relative_to(settings.data_dir))
        vdir = voice_cloning.voice_dir(settings.data_dir, tenant_id, voice_uuid)
        (vdir / "provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (vdir / "consent_attestation.json").write_text(
            json.dumps(consent_record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception as exc:
        with contextlib.suppress(Exception):
            db.rollback()
        if ext_clone is not None and ext_clone.get("remote_managed"):
            try:
                cleanup_res = voice_cloning.delete_voice_on_provider(
                    ext_clone["provider"],
                    ext_clone["voice_id"],
                    api_key=settings.elevenlabs_api_key if ext_clone["provider"] == "elevenlabs" else "",
                )
                if not cleanup_res.get("deleted"):
                    voice_cloning.record_pending_external_cleanup(
                        settings.data_dir,
                        tenant_id,
                        voice_id=voice_uuid,
                        provider=ext_clone["provider"],
                        external_voice_id=ext_clone["voice_id"],
                        reason=f"rollback delete returned status {cleanup_res.get('status_code')}",
                    )
            except Exception as cleanup_exc:
                voice_cloning.record_pending_external_cleanup(
                    settings.data_dir,
                    tenant_id,
                    voice_id=voice_uuid,
                    provider=ext_clone["provider"],
                    external_voice_id=ext_clone["voice_id"],
                    reason=str(cleanup_exc),
                )
        voice_cloning.delete_voice_files(settings.data_dir, tenant_id, voice_uuid)
        if isinstance(exc, ProviderError):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        raise
    audit("voice_studio.cloned", voice_id=str(row.id), model_id=model.id, license=model.license)
    return _voice_out(row)


@router.post("/v1/voice-studio/voices/design", response_model=CustomVoiceOut, status_code=status.HTTP_201_CREATED)
def design_voice(body: VoiceDesignIn, tenant_id: TenantId, db: DbSession) -> CustomVoiceOut:
    """Design a tenant-private synthetic voice from a text description using a commercial-licensed model."""
    settings = get_settings()
    _enforce_voice_limit(db, tenant_id)

    try:
        model = voice_cloning.resolve_model(body.model_id, "design")
        voice_cloning.check_no_impersonation(body.name, field="name")
        voice_cloning.check_no_impersonation(body.description, field="description")
    except VoicePolicyError as exc:
        raise _unprocessable("voice_design", str(exc)) from exc

    spec = voice_cloning.derive_design_spec(
        body.description,
        language=body.language,
        gender=body.gender,
        age_group=body.age_group,
        accent=body.accent,
        tone=body.tone,
        pitch_semitones=body.pitch_semitones,
        pace=body.pace,
        warmth=body.warmth,
    )
    voice_uuid = uuid.uuid4()
    wm_id = voice_cloning.watermark_id_for(tenant_id, voice_uuid, "designed")
    provenance = voice_cloning.build_voice_provenance(
        voice_id=f"{CUSTOM_PREFIX}{voice_uuid}",
        kind="designed",
        model=model,
        watermark_id=wm_id,
        design_spec=spec,
    )

    now = utcnow()
    row = CustomVoice(
        id=voice_uuid,
        tenant_id=tenant_id,
        kind="designed",
        name=body.name,
        description=body.description,
        language=spec["language"],
        model_id=model.id,
        model_license=model.license,
        commercial_use_permitted=model.commercial_use,
        design_spec=spec,
        watermark_id=wm_id,
        provenance=provenance,
        created_at=now,
        updated_at=now,
    )
    try:
        preview_path = voice_cloning.ensure_voice_preview(settings, row, db=db)
        row.preview_object_key = str(preview_path.relative_to(settings.data_dir))
        vdir = voice_cloning.voice_dir(settings.data_dir, tenant_id, voice_uuid)
        (vdir / "provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except ProviderError as exc:
        voice_cloning.delete_voice_files(settings.data_dir, tenant_id, voice_uuid)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    db.add(row)
    db.commit()
    db.refresh(row)
    audit("voice_studio.designed", voice_id=str(row.id), model_id=model.id, license=model.license)
    return _voice_out(row)


@router.get("/v1/voice-studio/voices/{voice_id}", response_model=CustomVoiceOut)
def get_custom_voice(voice_id: str, tenant_id: TenantId, db: DbSession) -> CustomVoiceOut:
    """Inspect one tenant-private cloned or designed voice (404 for another tenant's)."""
    return _voice_out(_owned_voice_or_404(db, tenant_id, voice_id))


@router.patch("/v1/voice-studio/voices/{voice_id}", response_model=CustomVoiceOut)
def update_custom_voice(voice_id: str, body: CustomVoicePatchIn, tenant_id: TenantId, db: DbSession) -> CustomVoiceOut:
    """Update metadata or acoustic parameters of a tenant-private custom voice."""
    row = _owned_voice_or_404(db, tenant_id, voice_id)
    try:
        if body.name is not None:
            voice_cloning.check_no_impersonation(body.name, field="name")
        if body.description is not None:
            voice_cloning.check_no_impersonation(body.description, field="description")
    except VoicePolicyError as exc:
        raise _unprocessable("voice_update", str(exc)) from exc

    regenerate_preview = False
    if body.name is not None:
        row.name = body.name
        regenerate_preview = True
    if body.description is not None:
        row.description = body.description
    spec = dict(row.design_spec or {})
    for attr in ("pitch_semitones", "pace", "warmth"):
        val = getattr(body, attr)
        if val is not None:
            spec[attr] = val
            regenerate_preview = True
    row.design_spec = spec
    row.updated_at = utcnow()
    if regenerate_preview:
        settings = get_settings()
        preview = voice_cloning.voice_dir(settings.data_dir, tenant_id, row.id) / "preview.wav"
        preview.unlink(missing_ok=True)
        try:
            new_preview = voice_cloning.ensure_voice_preview(settings, row, db=db)
            row.preview_object_key = str(new_preview.relative_to(settings.data_dir))
        except ProviderError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    db.commit()
    db.refresh(row)
    audit("voice_studio.updated", voice_id=str(row.id))
    return _voice_out(row)


@router.delete("/v1/voice-studio/voices/{voice_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_custom_voice(voice_id: str, tenant_id: TenantId, db: DbSession) -> None:
    """Permanently delete a tenant-private custom voice, clean up any remote provider voice, and scrub files."""
    row = _owned_voice_or_404(db, tenant_id, voice_id)
    vid = row.id
    settings = get_settings()
    prov = row.provenance if isinstance(row.provenance, dict) else {}
    ext_provider = prov.get("external_provider")
    ext_voice_id = prov.get("external_voice_id")
    if isinstance(ext_provider, str) and isinstance(ext_voice_id, str) and ext_provider and ext_voice_id:
        vdir = voice_cloning.voice_dir(settings.data_dir, tenant_id, vid)
        custody_root = vdir / "custody"
        local_dir = custody_root / ext_voice_id if ext_provider in ("replicate", "local") else None
        try:
            del_res = voice_cloning.delete_voice_on_provider(
                ext_provider,
                ext_voice_id,
                api_key=settings.elevenlabs_api_key if ext_provider == "elevenlabs" else "",
                local_dir=local_dir,
                custody_root=custody_root if local_dir is not None else None,
            )
            if not del_res.get("deleted"):
                voice_cloning.record_pending_external_cleanup(
                    settings.data_dir,
                    tenant_id,
                    voice_id=vid,
                    provider=ext_provider,
                    external_voice_id=ext_voice_id,
                    reason=f"provider delete returned status {del_res.get('status_code')}",
                )
                audit(
                    "voice_studio.external_cleanup_queued",
                    voice_id=str(vid),
                    provider=ext_provider,
                    external_voice_id=ext_voice_id,
                )
        except (ProviderError, VoicePolicyError) as exc:
            voice_cloning.record_pending_external_cleanup(
                settings.data_dir,
                tenant_id,
                voice_id=vid,
                provider=ext_provider,
                external_voice_id=ext_voice_id,
                reason=str(exc),
            )
            audit(
                "voice_studio.external_cleanup_queued",
                voice_id=str(vid),
                provider=ext_provider,
                external_voice_id=ext_voice_id,
            )
    db.delete(row)
    db.commit()
    voice_cloning.delete_voice_files(settings.data_dir, tenant_id, vid)
    audit("voice_studio.deleted", voice_id=str(vid))


class VoicePreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, min_length=1, max_length=500)


@router.post("/v1/voice-studio/voices/{voice_id}/preview", response_class=FileResponse)
def generate_custom_voice_preview(
    voice_id: str,
    tenant_id: TenantId,
    db: DbSession,
    body: VoicePreviewIn | None = None,
) -> FileResponse:
    """Generate a watermarked WAV preview for one tenant-private custom voice without mutating the default preview."""
    row = _owned_voice_or_404(db, tenant_id, voice_id)
    settings = get_settings()
    custom_text = body.text.strip() if body and body.text else None
    if custom_text:
        vdir = voice_cloning.voice_dir(settings.data_dir, tenant_id, row.id)
        fd, tmp_name = tempfile.mkstemp(prefix=f".preview-{row.id}-", suffix=".wav", dir=vdir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            voice_cloning.synthesize_custom_voice_to_path(settings, row, custom_text, tmp_path, db=db)
        except ProviderError as exc:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return FileResponse(
            tmp_path,
            media_type="audio/wav",
            filename=f"{row.id}.wav",
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(tmp_path.unlink, missing_ok=True),
        )
    try:
        path = voice_cloning.ensure_voice_preview(settings, row, db=db)
    except ProviderError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=f"{row.id}.wav",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/v1/voice-studio/voices/{voice_id}/preview", response_class=FileResponse)
def custom_voice_preview(voice_id: str, tenant_id: TenantId, db: DbSession) -> FileResponse:
    """Download the watermarked WAV preview for one tenant-private custom voice."""
    row = _owned_voice_or_404(db, tenant_id, voice_id)
    settings = get_settings()
    try:
        path = voice_cloning.ensure_voice_preview(settings, row, db=db)
    except ProviderError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=f"{row.id}.wav",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/v1/voice-studio/voices/{voice_id}/synthesize", response_model=VoiceSynthesizeOut)
def synthesize_custom_voice(
    voice_id: str, body: VoiceSynthesizeIn, tenant_id: TenantId, db: DbSession
) -> VoiceSynthesizeOut:
    """Synthesize speech with a tenant-private cloned or designed voice, returning watermarked WAV + provenance."""
    import base64
    import tempfile

    row = _owned_voice_or_404(db, tenant_id, voice_id)
    settings = get_settings()
    with tempfile.TemporaryDirectory(prefix="vs-synth-api-") as tmp:
        out = Path(tmp) / "speech.wav"
        try:
            voice_cloning.synthesize_custom_voice_to_path(settings, row, body.text, out, speed=body.speed, db=db)
        except ProviderError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        raw = out.read_bytes()
        dur_ms = wav_duration_ms(out)
        digest = hashlib.sha256(raw).hexdigest()
    audit("voice_studio.synthesized", voice_id=str(row.id), chars=len(body.text), duration_ms=dur_ms)
    return VoiceSynthesizeOut(
        voice_id=f"{CUSTOM_PREFIX}{row.id}",
        duration_ms=dur_ms,
        size_bytes=len(raw),
        sha256=digest,
        watermark_id=row.watermark_id,
        model_id=row.model_id,
        model_license=row.model_license,
        ai_generated=True,
        provenance=row.provenance,
        audio_base64=base64.b64encode(raw).decode("ascii"),
    )


@router.post("/v1/voice-studio/change", response_model=VoiceChangeRunOut, status_code=status.HTTP_201_CREATED)
def change_voice(body: VoiceChangeIn, tenant_id: TenantId, db: DbSession) -> VoiceChangeRunOut:
    """Convert the voice track of an uploaded audio or video file (requires consent attestation)."""
    settings = get_settings()
    try:
        model = voice_cloning.resolve_model(body.model_id, "change")
        voice_cloning.check_no_impersonation(body.consent_attestation.speaker_name, field="speaker_name")
        voice_cloning.check_no_impersonation(body.consent_attestation.rights_holder, field="rights_holder")
    except VoicePolicyError as exc:
        raise _unprocessable("voice_change", str(exc)) from exc

    upload, upload_kind = _owned_upload_or_404(
        db, tenant_id, body.source_upload_id, allowed_kinds=("audio", "video"), field_name="source_upload_id"
    )

    # Resolve target voice: tenant custom voice (404 if another tenant's), tenant Voicebox, or built-in Kokoro voice.
    target_design_spec: dict[str, Any] | None = None
    if body.target_voice_id.startswith(CUSTOM_PREFIX):
        target_row = _owned_voice_or_404(db, tenant_id, body.target_voice_id)
        target_design_spec = target_row.design_spec
    elif body.target_voice_id.startswith(voicebox.PREFIX):
        problem = voicebox.check_choice(settings, db, tenant_id, body.target_voice_id)
        if problem:
            raise _unprocessable("target_voice_id", problem)
    else:
        from video_studio.voices import parse_voice_id

        if parse_voice_id(body.target_voice_id) is None:
            raise _unprocessable(
                "target_voice_id",
                "unknown target voice; use a custom:<uuid> voice, a voicebox:<id> profile, or a Kokoro voice id",
            )

    src_path = ingest.source_path(settings.data_dir, tenant_id, upload.id)
    if not src_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload source file not found")

    run_id = uuid.uuid4()
    consent_dict = body.consent_attestation.model_dump(mode="json")
    try:
        res = voice_cloning.run_voice_change(
            settings=settings,
            tenant_id=tenant_id,
            run_id=run_id,
            source_path=src_path,
            source_kind=upload_kind,  # type: ignore[arg-type]
            source_container=upload.container,
            target_voice_id=body.target_voice_id,
            target_design_spec=target_design_spec,
            model=model,
            consent_attestation=consent_dict,
            pitch_shift_override=body.pitch_shift_semitones,
        )
    except ProviderError as exc:
        voice_cloning.delete_change_files(settings.data_dir, tenant_id, run_id)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    row = VoiceChangeRun(
        id=run_id,
        tenant_id=tenant_id,
        source_upload_id=upload.id,
        target_voice_id=body.target_voice_id,
        model_id=model.id,
        model_license=model.license,
        source_kind=upload_kind,
        output_format=res["output_format"],
        output_object_key=res["output_object_key"],
        output_sha256=res["output_sha256"],
        duration_ms=res["duration_ms"],
        watermark_id=res["watermark_id"],
        consent_attestation=consent_dict,
        provenance=res["provenance"],
        created_at=utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    audit(
        "voice_studio.changed",
        run_id=str(row.id),
        source_kind=upload_kind,
        target_voice_id=body.target_voice_id,
        model_id=model.id,
    )
    return _change_out(row)


@router.get("/v1/voice-studio/changes", response_model=list[VoiceChangeRunOut])
def list_voice_changes(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[VoiceChangeRunOut]:
    """List this tenant's voice-changer conversion runs."""
    stmt = (
        select(VoiceChangeRun)
        .where(VoiceChangeRun.tenant_id == tenant_id)
        .order_by(VoiceChangeRun.created_at.desc())
        .limit(limit)
    )
    return [_change_out(r) for r in db.scalars(stmt).all()]


@router.get("/v1/voice-studio/changes/{run_id}", response_model=VoiceChangeRunOut)
def get_voice_change(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> VoiceChangeRunOut:
    """Inspect one voice-changer conversion run (404 for another tenant's)."""
    return _change_out(_owned_change_or_404(db, tenant_id, run_id))


@router.get("/v1/voice-studio/changes/{run_id}/output", response_class=FileResponse)
def download_voice_change_output(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> FileResponse:
    """Download the watermarked converted audio or video output (404 for another tenant's)."""
    row = _owned_change_or_404(db, tenant_id, run_id)
    settings = get_settings()
    path = (settings.data_dir / row.output_object_key).resolve()
    root = voice_cloning.voice_change_dir(settings.data_dir, tenant_id, row.id).resolve()
    if not str(path).startswith(str(root)) or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "voice change output not found")
    media_type = "video/mp4" if row.output_format == "mp4" else "audio/wav"
    return FileResponse(
        path,
        media_type=media_type,
        filename=f"voice-change-{row.id}.{row.output_format}",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.delete("/v1/voice-studio/changes/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_voice_change(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    """Delete a voice-changer conversion run and its stored output file."""
    row = _owned_change_or_404(db, tenant_id, run_id)
    rid = row.id
    db.delete(row)
    db.commit()
    voice_cloning.delete_change_files(get_settings().data_dir, tenant_id, rid)
    audit("voice_studio.change_deleted", run_id=str(rid))


__all__ = [
    "ConsentPhraseOut",
    "CustomVoiceOut",
    "CustomVoicePatchIn",
    "VALID_AGE_GROUPS",
    "VALID_GENDERS",
    "VALID_TONES",
    "VoiceChangeIn",
    "VoiceChangeRunOut",
    "VoiceCloneIn",
    "VoiceDesignIn",
    "VoiceModelOut",
    "VoiceModelsCatalogOut",
    "VoiceSynthesizeIn",
    "VoiceSynthesizeOut",
    "router",
]
