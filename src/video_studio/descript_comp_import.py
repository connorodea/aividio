"""Submit one composition from newly imported private video sources."""

import hashlib
import json
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from video_studio.config import get_settings
from video_studio.db import Job, utcnow
from video_studio.descript_callbacks import attach_callback, check_callback_replay
from video_studio.descript_http import OptionalField
from video_studio.graphics.video_stage import MAX_STAGED_VIDEO_BYTES
from video_studio.ingest import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, clean_filename
from video_studio.studio.existing_sources import available_names, ready_project
from video_studio.studio.import_reservation import RESERVATION, reserve
from video_studio.studio.import_source import SEALED_SOURCE, public_text, sealed_options
from video_studio.studio_api import ImportBody
from video_studio.usage import admit


class ScriptClip(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media: str = Field(min_length=1, max_length=200)
    mute: bool = Field(default=False, strict=True)


class ScriptComposition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: OptionalField[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=lambda: None)
    width: int = Field(default=1920, ge=16, le=4096, multiple_of=2, strict=True)
    height: int = Field(default=1080, ge=16, le=4096, multiple_of=2, strict=True)
    fps: OptionalField[Annotated[float, Field(strict=True, allow_inf_nan=False)]] = Field(default_factory=lambda: None)
    clips: list[ScriptClip] = Field(min_length=1, max_length=64)


def _validated(body):
    from video_studio.descript_import import DirectSource, ImportSource
    from video_studio.studio_api import clean_folder

    if get_settings().storage_backend != "local":
        raise HTTPException(400, "Composition imports require the local media store.")
    composition = body.add_compositions[0] if body.add_compositions else None
    if composition and any(clip.media not in body.add_media for clip in composition.clips):
        raise HTTPException(400, "Every clip must name an imported video.")
    for title in (body.project_name, composition.name if composition else None):
        if title is not None and (not title.strip() or not title.isprintable() or public_text(title, "") != title):
            raise HTTPException(400, "Invalid project or composition name.")
    direct_count = sum(isinstance(source, DirectSource) for source in body.add_media.values())
    if direct_count and (not composition or body.project_id or direct_count != 1 or len(body.add_media) < 2):
        raise HTTPException(400, "Mixed compositions require one signed upload and at least one HTTPS source.")
    try:
        folder = clean_folder("/" if body.project_id else body.folder_name)
    except ValueError:
        raise HTTPException(400, "Invalid project folder.") from None
    languages = set()
    for name, source in body.add_media.items():
        if not name or name != clean_filename(name) or not name.isprintable() or public_text(name, "") != name:
            raise HTTPException(400, "Use plain source filenames without folders or URLs.")
        if composition and Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
            raise HTTPException(400, "Composition imports accept MP4, MOV, WebM or MKV videos.")
        if Path(name).suffix.lower() not in VIDEO_EXTENSIONS | AUDIO_EXTENSIONS:
            raise HTTPException(400, "Unsupported project source file type.")
        try:
            if isinstance(source, ImportSource):
                ImportBody(url=source.url, filename=name, folder=folder)
        except ValidationError:
            raise HTTPException(400, "Invalid source URL or project folder.") from None
        if isinstance(source, DirectSource) and source.file_size >= MAX_STAGED_VIDEO_BYTES:
            raise HTTPException(400, "Mixed sources exceed the composition staging limit.")
        languages.add(source.language)
    if composition and len(languages) != 1:
        raise HTTPException(400, "Use a single transcription language or omit it for all source videos.")
    return composition, folder, languages.pop() if composition else None


def _replay(db, tenant_id, key, digest, callback_url):
    if key is None:
        return None
    existing = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key))
    if existing is not None:
        if existing.kind != "studio_import" or (existing.options or {}).get("_composition_digest") != digest:
            raise HTTPException(409, "Idempotency key reused with a different request.")
        check_callback_replay(db, existing.id, tenant_id, callback_url)
    return existing


def submit_project_sources(db, tenant_id: UUID, body, key):
    from kombu.exceptions import OperationalError as BrokerUnavailable
    from redis.exceptions import RedisError

    from video_studio.descript_import import DirectSource, ImportSource
    from video_studio.direct_upload import WAITING, expire_waiting_uploads, reserve_direct_source, signed_target
    from video_studio.observability import audit
    from video_studio.providers import netguard
    from video_studio.providers.base import ProviderError
    from video_studio.worker import enqueue

    composition, folder, language = _validated(body)
    direct = next(((name, source) for name, source in body.add_media.items() if isinstance(source, DirectSource)), None)
    if direct:
        expire_waiting_uploads(db, tenant=tenant_id)
    exclude = {"callback_url"} if body.project_id else {"callback_url", "project_id", "workspace_name"}
    digest = hashlib.sha256(
        json.dumps(body.model_dump(mode="json", exclude=exclude), sort_keys=True).encode()
    ).hexdigest()
    if body.project_id:
        ready_project(db, tenant_id, body.project_id)
    existing = _replay(db, tenant_id, key, digest, body.callback_url)
    if existing is not None:
        return existing
    public_sources = True
    try:
        destinations = dict.fromkeys(
            netguard.https_destination(source.url)
            for source in body.add_media.values()
            if isinstance(source, ImportSource)
        )
        for host, port in destinations:
            netguard.public_addresses(host, port)
    except ProviderError:
        public_sources = False
    # A concurrent submission can commit during DNS, including when this lookup failed.
    decision = admit(db, tenant_id, utcnow())
    existing = _replay(db, tenant_id, key, digest, body.callback_url)
    if existing is not None:
        return existing
    if not decision.allowed:
        raise HTTPException(429, decision.reason, headers={"Retry-After": str(decision.retry_after_s or 60)})
    if not public_sources:
        raise HTTPException(400, "Composition imports require public HTTPS sources.")
    inputs = {
        name: {"id": str(uuid4()), "sealed": sealed_options(tenant_id, {"url": source.url})[SEALED_SOURCE]}
        for name, source in body.add_media.items()
        if isinstance(source, ImportSource)
    }
    if direct:
        name, source = direct
        upload = reserve_direct_source(db, tenant_id, name, source.file_size, source.content_type)
        inputs[name] = {"id": str(upload.id), "direct": True}
    if body.project_id:
        project = ready_project(db, tenant_id, body.project_id, lock=True)
        available_names(db, project, inputs)
        for name, item in inputs.items():
            item["language"] = body.add_media[name].language
        spec = {"existing_project": True, "inputs": inputs}
    else:
        project = reserve(
            db, tenant_id, {"name": body.project_name or composition.name or "Composition", "folder": folder}
        )
        spec = {
            "name": composition.name or project.name,
            "width": composition.width,
            "height": composition.height,
            "clips": [clip.model_dump() for clip in composition.clips],
            "inputs": inputs,
            "master_id": str(uuid4()),
        }
    job = Job(
        tenant_id=tenant_id,
        kind="studio_import",
        topic="Project media import" if body.project_id else "Composition import",
        idempotency_key=key,
        options={
            RESERVATION: str(project.id),
            "_composition_digest": digest,
            "_composition": spec,
            "_transcribe_import": True,
            "language": language,
        },
    )
    if direct:
        job.source_upload_id = upload.id
        job.stage = WAITING
        job.options = {**job.options, "_direct_artifact": str(uuid4())}
    db.add(job)
    db.flush()
    attach_callback(db, job, body.callback_url)
    if direct:
        signed_target(job)  # Verify signing configuration before committing the reservation.
    db.commit()
    if direct:
        return job
    try:
        enqueue(job.id)
    except (BrokerUnavailable, RedisError, OSError):
        audit("studio.composition_import_dispatch_uncertain", job_id=str(job.id))
    return job
