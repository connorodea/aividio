"""Authenticated, tenant-isolated HTTP API for Motion-Graphics Scenes (VS-10-009).

Routes (all require API key auth via ``TenantId``):
  GET    /v1/motion-graphics/templates                         list bundled motion-graphics templates
  GET    /v1/motion-graphics/templates/{template_id}           get one template schema & variants
  POST   /v1/motion-graphics/validate                          validate a motion-graphics scene spec
  POST   /v1/motion-graphics/scenes                            create a tenant-owned motion-graphics scene
  GET    /v1/motion-graphics/scenes                            list this tenant's scenes
  GET    /v1/motion-graphics/scenes/{scene_id}                 get one scene (404 cross-tenant)
  PATCH  /v1/motion-graphics/scenes/{scene_id}                 update a scene (404 cross-tenant)
  DELETE /v1/motion-graphics/scenes/{scene_id}                 delete a scene + its artifacts (404 cross-tenant)
  POST   /v1/motion-graphics/scenes/{scene_id}/preview         render a single PNG preview frame (404 cross-tenant)
  POST   /v1/motion-graphics/scenes/{scene_id}/render          render a playable H.264+AAC MP4 (404 cross-tenant)
  GET    /v1/motion-graphics/scenes/{scene_id}/artifacts/{fn}  download output.mp4 or preview.png (404 cross-tenant)
"""

from __future__ import annotations

import base64
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import MotionScene, utcnow
from video_studio.graphics.motion_scenes import (
    MOTION_TEMPLATE_IDS,
    AudioCueChoice,
    MotionGraphicsSceneSpec,
    MotionRenderReceipt,
    RendererMode,
    compile_motion_scene_spec,
    get_motion_template,
    list_motion_templates,
    render_motion_preview,
    render_motion_scene,
    resolve_renderer,
)
from video_studio.render import RenderError

router = APIRouter(prefix="/v1/motion-graphics", tags=["motion-graphics"])

_ALLOWED_ARTIFACTS: dict[str, str] = {
    "output.mp4": "video/mp4",
    "preview.png": "image/png",
}
_MAX_SCENES_PER_TENANT = 500


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MotionSceneCreateIn(_StrictIn):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    spec: MotionGraphicsSceneSpec


class MotionSceneUpdateIn(_StrictIn):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    spec: MotionGraphicsSceneSpec | None = None


class MotionScenePreviewIn(_StrictIn):
    t_s: float | None = Field(default=None, ge=0.0, le=60.0)
    include_png_b64: bool = False


class MotionSceneRenderIn(_StrictIn):
    renderer: RendererMode | None = None
    audio_cue: AudioCueChoice | None = None


class MotionValidateOut(BaseModel):
    valid: bool
    template: str | None = None
    frame_count: int | None = None
    duration_ms: int | None = None
    renderer_resolved: str | None = None
    errors: list[str] = Field(default_factory=list)


class MotionSceneOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    template: str
    spec: dict[str, Any]
    version: int
    last_render_meta: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


class MotionPreviewOut(BaseModel):
    scene_id: uuid.UUID
    artifact_url: str
    filename: str
    width: int
    height: int
    frame_index: int
    t_s: float
    sha256: str
    size_bytes: int
    renderer_used: str
    png_b64: str | None = None


class MotionRenderOut(BaseModel):
    scene_id: uuid.UUID
    version: int
    artifact_url: str
    filename: str
    receipt: MotionRenderReceipt


def _scene_dir(tenant_id: uuid.UUID, scene_id: uuid.UUID) -> Path:
    root = (Path(get_settings().data_dir) / "tenants" / str(tenant_id) / "motion-graphics").resolve()
    target = (root / str(scene_id)).resolve()
    if not target.is_relative_to(root) or target == root:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid scene storage path")
    return target


def _load_scene_or_404(db: Session, tenant_id: uuid.UUID, scene_id: uuid.UUID) -> MotionScene:
    row = db.execute(
        select(MotionScene).where(MotionScene.id == scene_id, MotionScene.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "motion scene not found")
    return row


def _to_out(row: MotionScene) -> MotionSceneOut:
    return MotionSceneOut(
        id=row.id,
        name=row.name,
        description=row.description,
        template=row.template,
        spec=row.spec,
        version=row.version,
        last_render_meta=row.last_render_meta,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/templates")
def get_templates(_tenant: TenantId) -> dict[str, Any]:
    templates = list_motion_templates()
    return {"templates": templates, "count": len(templates)}


@router.get("/templates/{template_id}")
def get_template(template_id: str, _tenant: TenantId) -> dict[str, Any]:
    found = get_motion_template(template_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "motion template not found")
    return found


@router.post("/validate", response_model=MotionValidateOut)
def validate_scene_spec(payload: dict[str, Any], _tenant: TenantId) -> MotionValidateOut:
    try:
        spec = MotionGraphicsSceneSpec.model_validate(payload)
        compile_motion_scene_spec(spec)
        resolved = resolve_renderer(spec.renderer)
    except ValidationError as exc:
        errs = [
            f"{'.'.join(map(str, e['loc'])) or 'spec'}: {e['msg']}"
            for e in exc.errors(include_input=False, include_context=False, include_url=False)
        ]
        return MotionValidateOut(valid=False, errors=errs)
    except (ValueError, RenderError) as exc:
        return MotionValidateOut(valid=False, errors=[str(exc)])
    return MotionValidateOut(
        valid=True,
        template=spec.template,
        frame_count=spec.frame_count,
        duration_ms=spec.duration_ms,
        renderer_resolved=resolved,
        errors=[],
    )


@router.post("/scenes", status_code=status.HTTP_201_CREATED, response_model=MotionSceneOut)
def create_scene(body: MotionSceneCreateIn, tenant_id: TenantId, db: DbSession) -> MotionSceneOut:
    count = len(db.execute(select(MotionScene.id).where(MotionScene.tenant_id == tenant_id)).scalars().all())
    if count >= _MAX_SCENES_PER_TENANT:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"motion scene limit ({_MAX_SCENES_PER_TENANT}) reached")
    clean_name = body.name.strip()
    if not clean_name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "name must not be blank")
    now = utcnow()
    row = MotionScene(
        tenant_id=tenant_id,
        name=clean_name,
        description=body.description.strip() if body.description is not None else None,
        template=body.spec.template,
        spec=body.spec.model_dump(mode="json"),
        version=1,
        last_render_meta=None,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"motion scene named {clean_name!r} already exists") from None
    return _to_out(row)


@router.get("/scenes", response_model=list[MotionSceneOut])
def list_scenes(
    tenant_id: TenantId,
    db: DbSession,
    template: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[MotionSceneOut]:
    if template is not None and template not in MOTION_TEMPLATE_IDS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"unknown template {template!r}; choose one of {', '.join(MOTION_TEMPLATE_IDS)}",
        )
    stmt = select(MotionScene).where(MotionScene.tenant_id == tenant_id)
    if template is not None:
        stmt = stmt.where(MotionScene.template == template)
    stmt = stmt.order_by(MotionScene.updated_at.desc()).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_to_out(row) for row in rows]


@router.get("/scenes/{scene_id}", response_model=MotionSceneOut)
def get_scene(scene_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> MotionSceneOut:
    return _to_out(_load_scene_or_404(db, tenant_id, scene_id))


@router.patch("/scenes/{scene_id}", response_model=MotionSceneOut)
def update_scene(
    scene_id: uuid.UUID,
    body: MotionSceneUpdateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> MotionSceneOut:
    if body.name is None and body.description is None and body.spec is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "provide at least one field to update")
    row = _load_scene_or_404(db, tenant_id, scene_id)
    if body.name is not None:
        clean_name = body.name.strip()
        if not clean_name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "name must not be blank")
        row.name = clean_name
    if body.description is not None:
        row.description = body.description.strip()
    if body.spec is not None:
        row.template = body.spec.template
        row.spec = body.spec.model_dump(mode="json")
    row.version += 1
    row.updated_at = utcnow()
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"motion scene named {row.name!r} already exists") from None
    return _to_out(row)


@router.delete("/scenes/{scene_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scene(scene_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Response:
    row = _load_scene_or_404(db, tenant_id, scene_id)
    db.delete(row)
    db.flush()
    storage = _scene_dir(tenant_id, scene_id)
    if storage.is_dir():
        shutil.rmtree(storage, ignore_errors=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/scenes/{scene_id}/preview", response_model=MotionPreviewOut)
async def preview_scene(
    scene_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: MotionScenePreviewIn | None = None,
) -> MotionPreviewOut:
    req = body or MotionScenePreviewIn()
    row = _load_scene_or_404(db, tenant_id, scene_id)
    spec = MotionGraphicsSceneSpec.model_validate(row.spec)
    out_png = _scene_dir(tenant_id, scene_id) / "preview.png"
    try:
        meta = await run_in_threadpool(render_motion_preview, spec, out_png, t_s=req.t_s)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except RenderError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None
    png_b64 = base64.b64encode(out_png.read_bytes()).decode("ascii") if req.include_png_b64 else None
    return MotionPreviewOut(
        scene_id=scene_id,
        artifact_url=f"/v1/motion-graphics/scenes/{scene_id}/artifacts/preview.png",
        filename="preview.png",
        width=meta["width"],
        height=meta["height"],
        frame_index=meta["frame_index"],
        t_s=meta["t_s"],
        sha256=meta["sha256"],
        size_bytes=meta["size_bytes"],
        renderer_used=meta["renderer_used"],
        png_b64=png_b64,
    )


@router.post("/scenes/{scene_id}/render", response_model=MotionRenderOut)
async def render_scene_endpoint(
    scene_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: MotionSceneRenderIn | None = None,
) -> MotionRenderOut:
    req = body or MotionSceneRenderIn()
    row = _load_scene_or_404(db, tenant_id, scene_id)
    spec_data = dict(row.spec)
    if req.renderer is not None:
        spec_data["renderer"] = req.renderer
    if req.audio_cue is not None:
        spec_data["audio_cue"] = req.audio_cue
    spec = MotionGraphicsSceneSpec.model_validate(spec_data)
    out_mp4 = _scene_dir(tenant_id, scene_id) / "output.mp4"
    try:
        receipt = await run_in_threadpool(render_motion_scene, spec, out_mp4)
    except RenderError as exc:
        code = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if "chromium renderer requested" in str(exc)
            else status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        raise HTTPException(code, str(exc)) from None
    row.last_render_meta = {
        "filename": "output.mp4",
        "sha256": receipt.sha256,
        "size_bytes": receipt.size_bytes,
        "renderer_used": receipt.renderer_used,
        "width": receipt.width,
        "height": receipt.height,
        "fps": receipt.fps,
        "duration_ms": receipt.duration_ms,
        "video_codec": receipt.ffprobe.video_codec,
        "audio_codec": receipt.ffprobe.audio_codec,
        "audio_audible": receipt.ffprobe.audio_audible,
        "frame_diff_mean": receipt.frame_diff_mean,
        "rendered_at": utcnow().isoformat(),
    }
    row.updated_at = utcnow()
    db.flush()
    return MotionRenderOut(
        scene_id=scene_id,
        version=row.version,
        artifact_url=f"/v1/motion-graphics/scenes/{scene_id}/artifacts/output.mp4",
        filename="output.mp4",
        receipt=receipt,
    )


@router.get("/scenes/{scene_id}/artifacts/{filename}")
def download_artifact(scene_id: uuid.UUID, filename: str, tenant_id: TenantId, db: DbSession) -> FileResponse:
    if filename not in _ALLOWED_ARTIFACTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    _load_scene_or_404(db, tenant_id, scene_id)
    target = (_scene_dir(tenant_id, scene_id) / filename).resolve()
    if not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not rendered yet")
    return FileResponse(path=target, media_type=_ALLOWED_ARTIFACTS[filename], filename=filename)
