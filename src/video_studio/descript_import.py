"""Import one named file, or assemble named HTTPS videos into one new private project composition.

Single sources support signed direct uploads. A composition retains the originals and an editable master.
The native offline speech engine transcribes the resulting timeline. A muted script layer has no spoken words.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from video_studio.api import DbSession, TenantId
from video_studio.db import Tenant
from video_studio.descript_callbacks import CallbackUrl
from video_studio.descript_comp_import import ScriptComposition, submit_project_sources
from video_studio.descript_http import DescriptRoute, OptionalField, error_responses
from video_studio.descript_jobs import get_import_job
from video_studio.direct_upload import MAX_DIRECT_BYTES, direct_receipt, signed_target
from video_studio.ingest import UploadRejected, check_extension, clean_filename
from video_studio.studio.import_source import public_text
from video_studio.studio_api import IdempotencyKey, ImportBody, submit_import

router = APIRouter(route_class=DescriptRoute)


# ISO 639-1 languages recognized by the native Whisper tokenizer; Whisper calls Javanese "jw".
_IMPORT_LANGUAGES = frozenset(
    "af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu ha he hi hr ht hu hy id "
    "is it ja jv ka kk km kn ko la lb ln lo lt lv mg mi mk ml mn mr ms mt my ne nl nn no oc pa pl ps pt ro ru sa "
    "sd si sk sl sn so sq sr su sv sw ta te tg th tk tl tr tt uk ur uz vi yi yo zh".split()
)


class MediaInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: OptionalField[Annotated[str, Field(pattern=r"^[a-z]{2}$")]] = Field(
        default_factory=lambda: None, description="ISO 639-1 code, detected when omitted"
    )

    @field_validator("language")
    @classmethod
    def supported_language(cls, value):
        if value is not None and value not in _IMPORT_LANGUAGES:
            raise HTTPException(400, "This language is unavailable for transcription.")
        return value

    @model_validator(mode="before")
    @classmethod
    def supported_source(cls, data):
        if isinstance(data, dict):
            if "tracks" in data:
                raise HTTPException(400, "Multitrack sequence imports are unavailable.")
        return data


class ImportSource(MediaInput):
    url: str = Field(min_length=12, max_length=2048)


class DirectSource(MediaInput):
    content_type: str = Field(min_length=1, max_length=100)
    file_size: int = Field(strict=True, gt=0, le=MAX_DIRECT_BYTES)


class ImportProjectMedia(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: OptionalField[UUID] = Field(default_factory=lambda: None)
    workspace_name: OptionalField[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=lambda: None
    )
    callback_url: CallbackUrl = Field(default_factory=lambda: None)
    add_media: dict[str, ImportSource | DirectSource] = Field(default_factory=dict, max_length=100)
    add_compositions: OptionalField[list[ScriptComposition]] = Field(
        default_factory=lambda: None, min_length=1, max_length=16
    )
    project_name: OptionalField[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=lambda: None
    )
    folder_name: str = Field("/", max_length=200)
    team_access: Literal["edit", "comment", "view", "none"] = "none"

    @model_validator(mode="before")
    @classmethod
    def supported_request(cls, data):
        if isinstance(data, dict):
            if "project_id" in data:
                if not data.get("add_compositions") and not data.get("add_media"):
                    raise HTTPException(400, "Provide media or named compositions.")
                return data
            if isinstance(data.get("add_compositions"), list) and len(data["add_compositions"]) > 1:
                raise HTTPException(400, "New project imports support one composition.")
            if not data.get("add_media"):
                raise HTTPException(
                    400, "Provide exactly one audio or video source, or include named media for a composition."
                )
            if "workspace_name" in data:
                raise HTTPException(400, "Named workspaces are unavailable.")
            if data.get("team_access", "none") != "none":
                raise HTTPException(400, "Only private project imports are available.")
            if "add_compositions" in data and not data["add_compositions"]:
                raise HTTPException(400, "Composition imports require one composition.")
            if (
                "add_compositions" not in data
                and isinstance(data.get("add_media"), dict)
                and len(data["add_media"]) != 1
            ):
                raise HTTPException(400, "Provide exactly one audio or video source.")
        return data


class SignedUpload(BaseModel):
    asset_id: UUID
    artifact_id: UUID
    upload_url: str = Field(json_schema_extra={"format": "uri"})


class CreatedMediaImport(BaseModel):
    job_id: UUID
    drive_id: UUID
    drive_name: str
    project_id: UUID
    project_url: str
    upload_urls: OptionalField[dict[str, SignedUpload]] = Field(default_factory=lambda: None)


@router.post(
    "/jobs/import/project_media",
    status_code=201,
    operation_id="importProjectMedia",
    response_model_exclude_none=True,
    responses=error_responses(400, 404, 409),
)
def create_import(
    body: ImportProjectMedia, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> CreatedMediaImport:
    """Import media or build one composition from verified videos."""
    if body.add_compositions or body.project_id:
        if body.project_id and body.add_compositions:
            from video_studio.studio.named_compositions import save_named

            job = save_named(db, tenant_id, body, idempotency_key)
        else:
            job = submit_project_sources(db, tenant_id, body, idempotency_key)
        public = get_import_job(job.id, tenant_id, db)
        upload_urls = {}
        if job.options.get("_direct_artifact"):
            name = next(name for name, source in body.add_media.items() if isinstance(source, DirectSource))
            upload_urls[name] = SignedUpload(**signed_target(job))
        return CreatedMediaImport(
            job_id=job.id,
            drive_id=tenant_id,
            drive_name=db.get_one(Tenant, tenant_id).name,
            project_id=public.project_id,
            project_url=public.project_url,
            **({"upload_urls": upload_urls} if upload_urls else {}),
        )
    name, source = next(iter(body.add_media.items()))
    if not name or clean_filename(name) != name or public_text(name, "") != name:
        raise HTTPException(400, "Use a plain media filename without a folder or URL.")
    if body.project_name and (
        not body.project_name.strip()
        or public_text(body.project_name, "") != body.project_name
        or not body.project_name.isprintable()
    ):
        raise HTTPException(400, "Invalid project name.")
    try:
        check_extension(name)
    except UploadRejected as exc:
        raise HTTPException(400, str(exc)) from None
    upload_urls = None
    if isinstance(source, DirectSource):
        job, target = direct_receipt(
            db,
            tenant_id,
            idempotency_key,
            {
                "filename": name,
                "content_type": source.content_type,
                "file_size": source.file_size,
                "language": source.language,
                "name": body.project_name,
                "folder": body.folder_name,
            },
            callback_url=body.callback_url,
        )
        upload_urls = {name: SignedUpload(**target)}
    else:
        try:
            native = ImportBody(url=source.url, filename=name, name=body.project_name, folder=body.folder_name)
        except ValidationError:
            raise HTTPException(400, "Invalid source URL or project folder.") from None
        try:
            job = submit_import(
                native,
                tenant_id,
                db,
                idempotency_key,
                transcribe=True,
                language=source.language,
                callback_url=body.callback_url,
            )
        except HTTPException as exc:
            if exc.status_code == 422:
                raise HTTPException(400, "The source must be a public HTTPS media URL.") from None
            raise
    try:
        status = get_import_job(job.id, tenant_id, db)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(409, "This import no longer has an accessible project.") from None
        raise
    tenant = db.get_one(Tenant, tenant_id)
    return CreatedMediaImport(
        job_id=job.id,
        drive_id=tenant.id,
        drive_name=tenant.name,
        project_id=status.project_id,
        project_url=status.project_url,
        **({"upload_urls": upload_urls} if upload_urls else {}),
    )
