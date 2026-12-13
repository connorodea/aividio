"""REST API for Style Bibles, Animation Style Catalog, No-VO Film Workflow, and Shot Reference-Frame Gates.

Style bibles (versioned `ChannelProfileVersion.config["style_bible"]` using `director.models.StyleBible`):
  POST   /v1/style-bibles
  GET    /v1/style-bibles
  GET    /v1/style-bibles/active
  GET    /v1/style-bibles/{bible_ref}
  PATCH  /v1/style-bibles/{bible_ref}
  POST   /v1/style-bibles/{bible_ref}/use
  DELETE /v1/style-bibles/{bible_ref}

Animation style catalog & side-by-side comparison (`graphics.render.render_scene`):
  GET    /v1/films/styles
  POST   /v1/films/style-test

No-voiceover film workflow (DB `films` manifest, canonical `timeline.Timeline`, Commissioning approvals, real Jobs):
  POST   /v1/films/ideas
  GET    /v1/films
  POST   /v1/films/plan
  GET    /v1/films/{film_id}
  POST   /v1/films/{film_id}/approve
  POST   /v1/films/{film_id}/revise
  POST   /v1/films/{film_id}/render
  POST   /v1/films/{film_id}/fix
  POST   /v1/films/{film_id}/export
  POST   /v1/films/{film_id}/thumbnails
  POST   /v1/films/{film_id}/titles

Commissioning-backed shot reference-frame approval gates (`gate_id` == `Commission.id`):
  POST   /v1/films/shots/preview
  GET    /v1/films/shots/{gate_id}
  GET    /v1/films/shots/{gate_id}/frame
  POST   /v1/films/shots/{gate_id}/approve
  POST   /v1/films/shots/{gate_id}/reject
  POST   /v1/films/shots/{gate_id}/render
"""

from __future__ import annotations

import base64
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import IntegrityError

from video_studio import film as film_mod
from video_studio import film_styles, style_bible
from video_studio.api import DbSession, JobOut, TenantId
from video_studio.commissioning.service import Conflict
from video_studio.config import get_settings
from video_studio.db import Film
from video_studio.observability import audit
from video_studio.studio_api import queue
from video_studio.validation_errors import public_errors

router = APIRouter()
MAX_REFERENCE_IMAGE_BYTES = 10 * 1024 * 1024


# ---------- Pydantic request/response schemas ----------


class StyleBibleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    style_id: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    activate: bool = False
    channel_profile_id: uuid.UUID | None = None


class StyleBiblePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    config: dict[str, Any] = Field(default_factory=dict)
    replace: bool = False
    rewrite_for_style: str | None = None


class StyleTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    styles: list[str] = Field(
        default_factory=lambda: list(film_styles.DEFAULT_STYLE_TEST_STYLES), min_length=1, max_length=6
    )
    duration_s: float = Field(default=10.0, ge=2.0, le=30.0)
    title: str = Field(default="STYLE TEST", min_length=1, max_length=60)
    style_bible_id: str | None = None


class FilmIdeasRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference_image_b64: str | None = Field(default=None, description="Base64-encoded PNG/JPEG/WebP channel screenshot")
    topic_hint: str = Field(default="", max_length=500)
    style_bible_id: str | None = None
    count: int = Field(default=10, ge=1, le=15)


class FilmPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idea: str = Field(min_length=3, max_length=2000)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    style_id: str | None = None
    style_bible_id: str | None = None
    duration_s: int | None = Field(default=None, ge=4, le=600)
    scenes: list[dict[str, Any]] | None = None


class FilmNotesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: str = Field(min_length=2, max_length=4000)


class FilmFixRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: str = Field(min_length=2, max_length=4000)
    auto_render: bool = True
    skip_frame_gate: bool = True


class FilmRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skip_frame_gate: bool = False
    shot_id: str | None = Field(default=None, max_length=80)


class FilmExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["mp4"] = "mp4"
    quality: Literal["high", "standard"] = "high"


class FilmThumbnailsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    concepts: list[dict[str, Any]] | None = None
    offline: bool = False


class ShotPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    film_id: uuid.UUID | None = None
    shot_id: str = Field(default="shot_1", min_length=1, max_length=80)
    style_id: str | None = None
    style_bible_id: str | None = None
    scene: dict[str, Any] | None = None
    scene_index: int = Field(default=0, ge=0, le=100)


class ShotGateDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: str = Field(default="", max_length=1000)


class ShotRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skip_frame_gate: bool = False
    scene: dict[str, Any] | None = None
    style_id: str | None = None


# ---------- helpers ----------


def _validation_422(exc: ValidationError, prefix: tuple[str, ...] = ("body", "config")) -> HTTPException:
    errors = [
        {**e, "loc": (*prefix, *e.get("loc", ()))}
        for e in exc.errors(include_url=False, include_context=False, include_input=False)
    ]
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, public_errors(errors))


def _resolve_bible_for_request(db: DbSession, tenant_id: uuid.UUID, ref: str | None) -> dict[str, Any] | None:
    if ref is not None:
        row = style_bible.find_bible(db, tenant_id, ref)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "style bible not found")
        return style_bible.serialize_bible(db, row)
    return style_bible.load_active_bible(db, tenant_id)


def _owned_film(db: DbSession, tenant_id: uuid.UUID, film_id: uuid.UUID) -> Film:
    row = film_mod.get_film_row(db, tenant_id, film_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "film not found")
    return row


def _film_payload(db: DbSession, row: Film, job: JobOut | None = None) -> dict[str, Any]:
    data = film_mod.serialize_film(db, row)
    if job is not None:
        return {"film_id": data["id"], "film": data, "job": job.model_dump(mode="json")}
    return data


def _refresh_film_after_queue(db: DbSession, tenant_id: uuid.UUID, film_id: uuid.UUID, job: JobOut) -> dict[str, Any]:
    db.expire_all()
    row = _owned_film(db, tenant_id, film_id)
    return _film_payload(db, row, job)


# ---------- Style Bible endpoints (backed by ChannelProfile + ChannelProfileVersion) ----------


@router.post("/v1/style-bibles", status_code=status.HTTP_201_CREATED)
def create_style_bible(body: StyleBibleCreate, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        profile = style_bible.create_bible(
            db,
            tenant_id,
            body.name,
            style_id=body.style_id,
            config=body.config,
            activate=body.activate,
            channel_profile_id=body.channel_profile_id,
        )
    except ValidationError as exc:
        db.rollback()
        raise _validation_422(exc) from exc
    except KeyError as exc:
        db.rollback()
        msg = str(exc.args[0])
        code = status.HTTP_404_NOT_FOUND if "channel profile" in msg else status.HTTP_422_UNPROCESSABLE_CONTENT
        raise HTTPException(code, msg) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"a style bible named {body.name!r} already exists") from exc

    audit("style_bible.created", style_bible_id=str(profile.id), name=profile.name)
    return style_bible.serialize_bible(db, profile)


@router.get("/v1/style-bibles")
def list_style_bibles(tenant_id: TenantId, db: DbSession) -> list[dict[str, Any]]:
    return [style_bible.serialize_bible(db, r) for r in style_bible.list_bibles(db, tenant_id)]


@router.get("/v1/style-bibles/active")
def get_active_style_bible(tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    active = style_bible.load_active_bible(db, tenant_id)
    if active is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no active style bible")
    return active


@router.get("/v1/style-bibles/{bible_ref}")
def get_style_bible(
    bible_ref: str,
    tenant_id: TenantId,
    db: DbSession,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> dict[str, Any]:
    row = style_bible.find_bible(db, tenant_id, bible_ref)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "style bible not found")
    try:
        return style_bible.serialize_bible(db, row, version=version)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc.args[0])) from exc


@router.patch("/v1/style-bibles/{bible_ref}")
def edit_style_bible(
    bible_ref: str,
    body: StyleBiblePatch,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    row = style_bible.find_bible(db, tenant_id, bible_ref)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "style bible not found")
    try:
        updated = style_bible.edit_bible(
            db,
            tenant_id,
            row,
            name=body.name,
            config=body.config,
            replace=body.replace,
            rewrite_for_style=body.rewrite_for_style,
        )
    except ValidationError as exc:
        db.rollback()
        raise _validation_422(exc) from exc
    except KeyError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc.args[0])) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"a style bible named {body.name!r} already exists") from exc

    audit("style_bible.updated", style_bible_id=str(updated.id), version=updated.version)
    return style_bible.serialize_bible(db, updated)


@router.post("/v1/style-bibles/{bible_ref}/use")
def use_style_bible(bible_ref: str, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    row = style_bible.find_bible(db, tenant_id, bible_ref)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "style bible not found")
    row = style_bible.activate_bible(db, tenant_id, row)
    audit("style_bible.activated", style_bible_id=str(row.id))
    return style_bible.serialize_bible(db, row)


@router.delete("/v1/style-bibles/{bible_ref}")
def delete_style_bible(bible_ref: str, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    row = style_bible.find_bible(db, tenant_id, bible_ref)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "style bible not found")
    out = style_bible.delete_bible(db, tenant_id, row)
    audit("style_bible.deleted", style_bible_id=out["id"])
    return out


# ---------- Style Catalog & Style-Test ----------


@router.get("/v1/films/styles")
def list_animation_styles(_tenant_id: TenantId) -> list[dict[str, Any]]:
    return film_styles.list_styles()


@router.post("/v1/films/style-test", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def start_style_test(
    body: StyleTestRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> JobOut:
    try:
        canonical = [film_styles.normalize_style_id(s) for s in body.styles]
    except KeyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc.args[0])) from exc
    bible = _resolve_bible_for_request(db, tenant_id, body.style_bible_id)
    opts = {
        "styles": canonical,
        "duration_s": body.duration_s,
        "title": body.title,
        **({"style_bible": bible["config"]} if bible else {}),
    }
    return queue(db, tenant_id, "film_style_test", f"style test: {', '.join(canonical)}", opts, idempotency_key)


# ---------- Film Workflow (Ideas -> Plan -> Approve/Revise -> Render -> Fix -> Export -> Thumbnails/Titles) ----------


@router.post("/v1/films/ideas", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def create_film_ideas(
    body: FilmIdeasRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> JobOut:
    if body.reference_image_b64 is not None:
        try:
            raw = base64.b64decode(body.reference_image_b64, validate=True)
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "reference_image_b64 must be valid base64"
            ) from exc
        if len(raw) == 0 or len(raw) > MAX_REFERENCE_IMAGE_BYTES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "reference image must be 1 byte to 10 MiB")
    bible = _resolve_bible_for_request(db, tenant_id, body.style_bible_id)
    opts: dict[str, Any] = {
        "topic_hint": body.topic_hint,
        "count": body.count,
        **({"reference_image_b64": body.reference_image_b64} if body.reference_image_b64 else {}),
        **({"style_bible": bible} if bible else {}),
    }
    topic = body.topic_hint or "film ideas from reference"
    return queue(db, tenant_id, "film_ideas", topic, opts, idempotency_key)


@router.get("/v1/films")
def list_tenant_films(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[dict[str, Any]]:
    return [_film_payload(db, f) for f in film_mod.list_film_rows(db, tenant_id, limit=limit)]


@router.post("/v1/films/plan", status_code=status.HTTP_202_ACCEPTED)
def create_film_plan(
    body: FilmPlanRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    bible = _resolve_bible_for_request(db, tenant_id, body.style_bible_id)
    bible_cfg = bible["config"] if bible else style_bible.parse_style_bible(None).model_dump(mode="json")
    raw_style = body.style_id or (bible.get("style_id") if bible else None) or "flat_design"
    try:
        canonical_style = film_styles.normalize_style_id(raw_style)
    except KeyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc.args[0])) from exc

    if body.scenes is not None:
        try:
            [film_mod.FilmScene.model_validate(s) for s in body.scenes]
        except ValidationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                public_errors(exc.errors(include_url=False, include_context=False, include_input=False)),
            ) from exc

    row = film_mod.create_film_row(
        db,
        tenant_id,
        idea=body.idea,
        title=body.title or body.idea[:80].strip(),
        style_id=canonical_style,
        style_bible_dict=bible_cfg,
        channel_profile_id=uuid.UUID(bible["channel_profile_id"]) if bible else None,
        profile_version=int(bible["version"]) if bible else None,
    )
    film_id = row.id
    film_title = row.title
    db.commit()

    opts: dict[str, Any] = {
        "film_id": str(film_id),
        "mode": "plan",
        **({"title": body.title} if body.title else {}),
        **({"duration_s": body.duration_s} if body.duration_s else {}),
        **({"scenes": body.scenes} if body.scenes is not None else {}),
    }
    job = queue(db, tenant_id, "film_plan", f"plan: {film_title}", opts, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


@router.get("/v1/films/{film_id}")
def get_film(film_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    return _film_payload(db, _owned_film(db, tenant_id, film_id))


@router.post("/v1/films/{film_id}/approve")
def approve_film(film_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    if row.status not in ("awaiting_approval", "approved", "rendered"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"film is in status {row.status!r} and cannot be approved right now",
        )
    if not row.scene_plan:
        raise HTTPException(status.HTTP_409_CONFLICT, "film has no scenes to approve")
    try:
        film_mod.approve_film_via_commissioning(db, row)
    except Conflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    audit("film.approved", film_id=str(row.id), revision=row.revision, commission_id=str(row.commission_id))
    return _film_payload(db, row)


@router.post("/v1/films/{film_id}/revise", status_code=status.HTTP_202_ACCEPTED)
def revise_film(
    film_id: uuid.UUID,
    body: FilmNotesRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    opts = {"film_id": str(row.id), "mode": "revise", "notes": body.notes}
    job = queue(db, tenant_id, "film_plan", f"revise: {row.title}", opts, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


@router.post("/v1/films/{film_id}/render", status_code=status.HTTP_202_ACCEPTED)
def render_film_route(
    film_id: uuid.UUID,
    body: FilmRenderRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    if row.status in ("planning", "awaiting_approval"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"film plan is {row.status!r}; approve it with POST /v1/films/{film_id}/approve before rendering",
        )
    if not row.scene_plan:
        raise HTTPException(status.HTTP_409_CONFLICT, "film has no scenes to render")

    opts = {
        "film_id": str(row.id),
        "skip_frame_gate": body.skip_frame_gate,
        **({"shot_id": body.shot_id} if body.shot_id else {}),
    }
    job = queue(db, tenant_id, "film_render", f"render: {row.title}", opts, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


@router.post("/v1/films/{film_id}/fix", status_code=status.HTTP_202_ACCEPTED)
def fix_film(
    film_id: uuid.UUID,
    body: FilmFixRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    opts = {
        "film_id": str(row.id),
        "notes": body.notes,
        "auto_render": body.auto_render,
        "skip_frame_gate": body.skip_frame_gate,
    }
    job = queue(db, tenant_id, "film_fix", f"fix: {row.title}", opts, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


@router.post("/v1/films/{film_id}/export", status_code=status.HTTP_202_ACCEPTED)
def export_film(
    film_id: uuid.UUID,
    body: FilmExportRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    if row.status in ("planning", "awaiting_approval"):
        raise HTTPException(status.HTTP_409_CONFLICT, "film must be approved before exporting")
    opts = {"film_id": str(row.id), "format": body.format, "quality": body.quality}
    job = queue(db, tenant_id, "film_export", f"export: {row.title}", opts, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


@router.post("/v1/films/{film_id}/thumbnails", status_code=status.HTTP_202_ACCEPTED)
def create_film_thumbnails(
    film_id: uuid.UUID,
    body: FilmThumbnailsRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    opts: dict[str, Any] = {
        "film_id": str(row.id),
        "offline": body.offline,
        **({"concepts": body.concepts} if body.concepts is not None else {}),
    }
    job = queue(db, tenant_id, "film_thumbnails", f"thumbnails: {row.title}", opts, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


@router.post("/v1/films/{film_id}/titles", status_code=status.HTTP_202_ACCEPTED)
def create_film_titles(
    film_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    row = _owned_film(db, tenant_id, film_id)
    job = queue(db, tenant_id, "film_titles", f"titles: {row.title}", {"film_id": str(row.id)}, idempotency_key)
    return _refresh_film_after_queue(db, tenant_id, film_id, job)


# ---------- Commissioning-backed Shot Reference-Frame Gate ----------


@router.post("/v1/films/shots/preview", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def preview_shot_reference_frame(
    body: ShotPreviewRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> JobOut:
    if body.film_id is not None:
        _owned_film(db, tenant_id, body.film_id)
    bible = _resolve_bible_for_request(db, tenant_id, body.style_bible_id)
    style_id = body.style_id or (bible.get("style_id") if bible else None) or "flat_design"
    try:
        canonical = film_styles.normalize_style_id(style_id)
    except KeyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc.args[0])) from exc
    opts: dict[str, Any] = {
        "shot_id": body.shot_id,
        "style_id": canonical,
        "scene_index": body.scene_index,
        **({"film_id": str(body.film_id)} if body.film_id else {}),
        **({"style_bible": bible["config"]} if bible else {}),
        **({"scene": body.scene} if body.scene is not None else {}),
    }
    return queue(db, tenant_id, "film_shot_preview", f"shot preview: {body.shot_id}", opts, idempotency_key)


@router.get("/v1/films/shots/{gate_id}")
def get_shot_gate(gate_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    loaded = film_mod.load_shot_gate(db, tenant_id, gate_id)
    if loaded is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reference frame gate not found")
    comm, rev = loaded
    return film_mod.shot_gate_summary(db, comm, rev)


@router.get("/v1/films/shots/{gate_id}/frame")
def get_shot_gate_frame(gate_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> FileResponse:
    loaded = film_mod.load_shot_gate(db, tenant_id, gate_id)
    if loaded is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reference frame gate not found")
    _, rev = loaded
    path = film_mod.shot_gate_frame_path(get_settings().data_dir, tenant_id, rev.payload or {})
    if path is None or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reference frame image missing")
    return FileResponse(path, media_type="image/png", filename="reference_frame.png")


@router.post("/v1/films/shots/{gate_id}/approve")
def approve_shot_gate(
    gate_id: uuid.UUID, body: ShotGateDecisionRequest, tenant_id: TenantId, db: DbSession
) -> dict[str, Any]:
    try:
        comm, rev, _ = film_mod.decide_shot_gate(db, tenant_id, gate_id, decision="approve", notes=body.notes)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc.args[0])) from exc
    except Conflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    summary = film_mod.shot_gate_summary(db, comm, rev)
    audit("film.shot_frame_approved", gate_id=summary["id"], shot_id=summary["shot_id"])
    return summary


@router.post("/v1/films/shots/{gate_id}/reject")
def reject_shot_gate(
    gate_id: uuid.UUID, body: ShotGateDecisionRequest, tenant_id: TenantId, db: DbSession
) -> dict[str, Any]:
    try:
        comm, rev, _ = film_mod.decide_shot_gate(db, tenant_id, gate_id, decision="reject", notes=body.notes)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc.args[0])) from exc
    except Conflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    summary = film_mod.shot_gate_summary(db, comm, rev)
    audit("film.shot_frame_rejected", gate_id=summary["id"], shot_id=summary["shot_id"])
    return summary


@router.post("/v1/films/shots/{gate_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def render_shot_from_gate(
    gate_id: uuid.UUID,
    body: ShotRenderRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> JobOut:
    loaded = film_mod.load_shot_gate(db, tenant_id, gate_id)
    if loaded is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reference frame gate not found")
    comm, rev = loaded
    payload = rev.payload or {}
    if not body.skip_frame_gate and comm.status != "approved":
        gate_status = film_mod._COMMISSION_TO_GATE_STATUS.get(comm.status, comm.status)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"reference frame {comm.id} is {gate_status}; approve it before full render or pass skip_frame_gate=true",
        )
    shot_id = str(payload.get("shot_id") or "shot_1")
    opts: dict[str, Any] = {
        "gate_id": str(comm.id),
        "shot_id": shot_id,
        "skip_frame_gate": body.skip_frame_gate,
        **({"film_id": payload["film_id"]} if payload.get("film_id") else {}),
        **({"scene": body.scene} if body.scene is not None else {}),
        **({"style_id": body.style_id} if body.style_id else {}),
    }
    return queue(db, tenant_id, "film_shot_render", f"shot render: {shot_id}", opts, idempotency_key)
