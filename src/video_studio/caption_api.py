"""Caption style catalog with preview PNGs, and tenant caption fonts.

  GET    /v1/caption-styles                       named styles (shared by generated and uploaded videos)
  GET    /v1/caption-styles/{id}/preview.png      a still of the style mid-phrase; no key needed (no tenant data)
  POST   /v1/caption-fonts?name=&filename=&license_attestation=   raw TTF/OTF bytes as the body
  GET    /v1/caption-fonts                        this tenant's fonts
  GET    /v1/caption-fonts/{id}
  DELETE /v1/caption-fonts/{id}
Pass a font id as `caption_font` in POST /v1/jobs.
"""

import tempfile
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import CaptionFont, session_scope
from video_studio.observability import audit

router = APIRouter()


@router.get("/v1/caption-styles")
def caption_styles(_tenant_id: TenantId) -> list[dict]:
    """Named caption styles; same shape as GET /v1/templates plus animation, accent colour, font, position, box,
    emoji, active_word and a preview_url."""
    from video_studio.caption_styles import catalog

    return [{**s, "preview_url": f"/v1/caption-styles/{s['id']}/preview.png"} for s in catalog()]


@lru_cache(maxsize=64)
def _preview_png(style_id: str) -> bytes:
    from video_studio.caption_styles import get_style, render_preview

    with tempfile.TemporaryDirectory(prefix="vs-preview-") as tmp:
        out = render_preview(get_style(style_id), Path(tmp) / "preview.png", 360, 640, background=True)
        return out.read_bytes()


@router.get("/v1/caption-styles/{style_id}/preview.png")
def caption_style_preview(style_id: str) -> Response:
    """A 360x640 still of the style on a gradient, third word just spoken. Public: it holds no tenant data, so the
    dashboard can use it as a plain <img> source."""
    from video_studio.caption_presets import is_known_caption_style
    from video_studio.caption_styles import STYLES

    if style_id not in STYLES and not is_known_caption_style(style_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "caption style not found")
    return Response(_preview_png(style_id), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


class CaptionFontOut(BaseModel):
    id: uuid.UUID
    name: str
    filename: str
    format: str
    family: str
    size_bytes: int
    sha256: str
    license_attestation: str
    created_at: datetime


def _font_out(font: CaptionFont) -> CaptionFontOut:
    return CaptionFontOut.model_validate(font, from_attributes=True)


def owned_font(db: Session, tenant_id: uuid.UUID, font_id: uuid.UUID) -> CaptionFont:
    font = db.execute(
        select(CaptionFont).where(CaptionFont.id == font_id, CaptionFont.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if font is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "caption font not found")
    return font


def _store_font(tenant_id: uuid.UUID, name: str, filename: str, attestation: str, data: bytes) -> CaptionFontOut:
    import hashlib

    from video_studio.fonts import FontRejected, check_font, clean_name, font_key, font_path
    from video_studio.ingest import clean_filename

    s = get_settings()
    try:
        checked = check_font(data, filename, s.caption_font_max_bytes)
    except FontRejected as exc:
        status_code = (
            status.HTTP_413_CONTENT_TOO_LARGE if "limit" in str(exc) else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(status_code, str(exc)) from exc
    with session_scope() as db:
        count = db.scalar(select(func.count()).select_from(CaptionFont).where(CaptionFont.tenant_id == tenant_id))
        if (count or 0) >= s.caption_fonts_per_tenant:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"{s.caption_fonts_per_tenant} fonts are already uploaded; delete one first"
            )
        font = CaptionFont(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            name=clean_name(name) or checked.family,
            filename=clean_filename(filename),
            format=checked.format,
            family=checked.family,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            license_attestation=" ".join(attestation.split()),
        )
        path = font_path(s.data_dir, tenant_id, font.id, checked.format)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".partial")
        tmp.write_bytes(data)
        tmp.replace(path)
        if s.storage_backend == "s3":
            from video_studio.objectstore import from_settings

            from_settings(s).put_file(font_key(tenant_id, font.id), path, "application/octet-stream")
        db.add(font)
        db.flush()
        out = _font_out(font)
    audit("caption_font.created", font_id=str(out.id), size_bytes=out.size_bytes)
    return out


@router.post("/v1/caption-fonts", status_code=status.HTTP_201_CREATED, response_model=CaptionFontOut)
async def upload_caption_font(
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=5, max_length=200, description="must end in .ttf or .otf")],
    license_attestation: Annotated[
        str,
        Query(
            min_length=10,
            max_length=1000,
            description="your statement that you may use this font in videos (e.g. 'SIL OFL 1.1' or 'licensed')",
        ),
    ],
    name: Annotated[str, Query(max_length=100)] = "",
) -> CaptionFontOut:
    """Upload a TTF or OTF font (raw bytes as the request body) for this tenant's captions."""
    limit = get_settings().caption_font_max_bytes
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > limit:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"fonts are at most {limit} bytes")
    return await run_in_threadpool(_store_font, tenant_id, name, filename, license_attestation, bytes(data))


@router.get("/v1/caption-fonts", response_model=list[CaptionFontOut])
def list_caption_fonts(tenant_id: TenantId, db: DbSession) -> list[CaptionFontOut]:
    rows = db.execute(
        select(CaptionFont).where(CaptionFont.tenant_id == tenant_id).order_by(CaptionFont.created_at.desc())
    ).scalars()
    return [_font_out(f) for f in rows]


@router.get("/v1/caption-fonts/{font_id}", response_model=CaptionFontOut)
def get_caption_font(font_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> CaptionFontOut:
    return _font_out(owned_font(db, tenant_id, font_id))


@router.delete("/v1/caption-fonts/{font_id}", response_model=CaptionFontOut)
def delete_caption_font(font_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> CaptionFontOut:
    """Delete the font. Finished videos keep it (each job holds its own copy); a queued job that has not started
    rendering falls back to the default font."""
    from video_studio.fonts import font_key, font_path

    font = owned_font(db, tenant_id, font_id)
    out = _font_out(font)
    s = get_settings()
    font_path(s.data_dir, tenant_id, font.id, font.format).unlink(missing_ok=True)
    if s.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        from_settings(s).delete_prefix(font_key(tenant_id, font.id))
    db.delete(font)
    db.commit()
    audit("caption_font.deleted", font_id=str(out.id))
    return out
