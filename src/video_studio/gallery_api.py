"""Authenticated, tenant-isolated HTTP API for the first-party example gallery and remixable projects (VS-09-006).

Routes (all require API key auth via `TenantId`; tenant remix resources enforce strict 404 isolation):
  GET    /v1/gallery/samples                         List curated first-party gallery samples with provenance
  GET    /v1/gallery/samples/{sample_id}             Inspect one sample (scenes, script, template, voice, provenance)
  GET    /v1/gallery/samples/{sample_id}/poster.png  Deterministic 540x960 poster card PNG
  GET    /v1/gallery/samples/{sample_id}/video       Stream verified 1080x1920 H.264+AAC first-party sample MP4
  POST   /v1/gallery/samples/{sample_id}/prefill     'Use this' job prefill payload (topic, template, voice, script)
  POST   /v1/gallery/remixes                         Create a tenant-isolated remix draft from a gallery sample
  GET    /v1/gallery/remixes                         List this tenant's remix drafts
  GET    /v1/gallery/remixes/{remix_id}              Inspect one owned remix draft (404 cross-tenant)
  PATCH  /v1/gallery/remixes/{remix_id}              Update one owned remix draft (404 cross-tenant)
  DELETE /v1/gallery/remixes/{remix_id}              Delete one owned remix draft (404 cross-tenant)
  POST   /v1/gallery/remixes/{remix_id}/render       Render owned remix draft to verified 1080x1920 H.264+AAC MP4
  GET    /v1/gallery/remixes/{remix_id}/video        Stream rendered MP4 for an owned remix (404 cross-tenant)
  GET    /v1/gallery/remixes/{remix_id}/verify       Return verification & provenance report for an owned rendered remix
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from video_studio import gallery
from video_studio.api import TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter(prefix="/v1/gallery", tags=["gallery"])

_SAMPLE_RENDER_LOCKS_GUARD = threading.Lock()
_SAMPLE_RENDER_LOCKS: dict[str, threading.Lock] = {}


def _sample_lock(sample_id: str) -> threading.Lock:
    with _SAMPLE_RENDER_LOCKS_GUARD:
        lock = _SAMPLE_RENDER_LOCKS.get(sample_id)
        if lock is None:
            lock = threading.Lock()
            _SAMPLE_RENDER_LOCKS[sample_id] = lock
        return lock


def _gallery_root() -> Path:
    root = (Path(get_settings().data_dir) / "gallery").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _remix_store() -> gallery.GalleryRemixStore:
    return gallery.GalleryRemixStore(_gallery_root() / "remixes")


def _raise_for_gallery_error(exc: gallery.GalleryError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _sanitize_verification(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    cleaned = dict(raw)
    frames = cleaned.get("sampled_frames")
    if isinstance(frames, list):
        cleaned["sampled_frames"] = [Path(str(p)).name for p in frames]
    return cleaned


def _sample_summary_out(item: dict[str, Any]) -> dict[str, Any]:
    sid = item["sample_id"]
    return {
        **item,
        "poster_url": f"/v1/gallery/samples/{sid}/poster.png",
        "video_url": f"/v1/gallery/samples/{sid}/video",
        "prefill_url": f"/v1/gallery/samples/{sid}/prefill",
    }


def _remix_out(draft: dict[str, Any]) -> dict[str, Any]:
    rid = draft["remix_id"]
    has_video = draft["status"] == "rendered" and bool(draft.get("output_mp4"))
    source_sample = gallery.GALLERY_SAMPLES.get(draft["source_sample_id"])
    provenance = source_sample.provenance.model_dump() if source_sample is not None else None
    return {
        "remix_id": rid,
        "source_sample_id": draft["source_sample_id"],
        "title": draft["title"],
        "topic": draft["topic"],
        "template": draft["template"],
        "voice": draft["voice"],
        "script": draft["script"],
        "scenes": draft["scenes"],
        "status": draft["status"],
        "has_video": has_video,
        "video_url": f"/v1/gallery/remixes/{rid}/video" if has_video else None,
        "verify_url": f"/v1/gallery/remixes/{rid}/verify" if has_video else None,
        "provenance": provenance,
        "verification": _sanitize_verification(draft.get("verification")),
        "created_at": draft["created_at"],
        "updated_at": draft["updated_at"],
    }


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GalleryPrefillIn(_StrictIn):
    topic: str | None = Field(default=None, min_length=3, max_length=240)
    template: str | None = Field(default=None, min_length=1, max_length=64)
    voice: str | None = Field(default=None, min_length=1, max_length=64)


class GalleryRemixCreateIn(_StrictIn):
    sample_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=140)
    topic: str | None = Field(default=None, min_length=3, max_length=240)
    template: str | None = Field(default=None, min_length=1, max_length=64)
    voice: str | None = Field(default=None, min_length=1, max_length=64)
    script: str | None = Field(default=None, min_length=1, max_length=10000)


class GalleryRemixUpdateIn(_StrictIn):
    title: str | None = Field(default=None, min_length=1, max_length=140)
    topic: str | None = Field(default=None, min_length=3, max_length=240)
    template: str | None = Field(default=None, min_length=1, max_length=64)
    voice: str | None = Field(default=None, min_length=1, max_length=64)
    script: str | None = Field(default=None, min_length=1, max_length=10000)
    scenes: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=12)


class GallerySampleOut(BaseModel):
    sample_id: str
    title: str
    category: str
    topic: str
    summary: str
    template_id: str
    voice_id: str
    duration_target_s: int
    scene_count: int
    palette: list[str]
    provenance: dict[str, Any]
    poster_url: str
    video_url: str
    prefill_url: str


class GallerySampleDetailOut(GallerySampleOut):
    scenes: list[dict[str, Any]]
    script: str
    caption_style: dict[str, Any]


class GalleryPrefillOut(BaseModel):
    source_sample_id: str
    category: str
    title: str
    topic: str
    script: str
    scenes: list[dict[str, Any]]
    template: str
    voice: str
    caption_style: dict[str, Any]
    duration_target_s: int
    provenance_summary: dict[str, Any]


class GalleryRemixOut(BaseModel):
    remix_id: str
    source_sample_id: str
    title: str
    topic: str
    template: str
    voice: str
    script: str
    scenes: list[dict[str, Any]]
    status: str
    has_video: bool
    video_url: str | None = None
    verify_url: str | None = None
    provenance: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    created_at: str
    updated_at: str


class GalleryRemixDeleteOut(BaseModel):
    remix_id: str
    deleted: bool


def _ensure_sample_poster(sample_id: str) -> Path:
    sample = gallery.get_gallery_sample(sample_id)
    posters_dir = _gallery_root() / "posters"
    poster_path = (posters_dir / f"{sample.sample_id}.png").resolve()
    if not poster_path.is_relative_to(posters_dir.resolve()):
        raise gallery.GalleryNotFoundError(f"gallery sample {sample_id!r} not found")
    if not poster_path.is_file():
        gallery.render_gallery_poster_png(sample, poster_path)
    return poster_path


def _ensure_sample_video(sample_id: str) -> Path:
    sample = gallery.get_gallery_sample(sample_id)
    samples_dir = _gallery_root() / "samples"
    sample_dir = (samples_dir / sample.sample_id).resolve()
    if not sample_dir.is_relative_to(samples_dir.resolve()):
        raise gallery.GalleryNotFoundError(f"gallery sample {sample_id!r} not found")
    mp4_path = sample_dir / "sample_showcase.mp4"
    with _sample_lock(sample.sample_id):
        if not mp4_path.is_file():
            gallery.render_gallery_sample_mp4(sample, sample_dir, out_mp4=mp4_path)
    return mp4_path


@router.get("/samples", response_model=list[GallerySampleOut])
def list_gallery_samples(
    tenant_id: TenantId,  # noqa: ARG001
    category: Annotated[str | None, Query(max_length=64, description="Filter by category")] = None,
    template_id: Annotated[str | None, Query(max_length=64, description="Filter by template ID")] = None,
) -> list[GallerySampleOut]:
    """List curated first-party Video Studio gallery samples with mandatory provenance."""
    items = gallery.list_gallery_samples(category=category, template_id=template_id)
    return [GallerySampleOut.model_validate(_sample_summary_out(item)) for item in items]


@router.get("/samples/{sample_id}", response_model=GallerySampleDetailOut)
def get_gallery_sample(sample_id: str, tenant_id: TenantId) -> GallerySampleDetailOut:  # noqa: ARG001
    """Inspect one curated first-party gallery sample, including scenes, script, and provenance."""
    try:
        sample = gallery.get_gallery_sample(sample_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    return GallerySampleDetailOut.model_validate(_sample_summary_out(gallery.sample_detail_dict(sample)))


@router.get("/samples/{sample_id}/poster.png")
async def get_gallery_sample_poster(sample_id: str, tenant_id: TenantId) -> FileResponse:  # noqa: ARG001
    """Return the deterministic 540x960 poster card PNG for a curated gallery sample."""
    try:
        poster_path = await run_in_threadpool(_ensure_sample_poster, sample_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    return FileResponse(poster_path, media_type="image/png", filename=f"{sample_id}.png")


@router.get("/samples/{sample_id}/video")
async def get_gallery_sample_video(sample_id: str, tenant_id: TenantId) -> FileResponse:  # noqa: ARG001
    """Stream the verified 1080x1920@30fps H.264+AAC first-party sample MP4."""
    try:
        mp4_path = await run_in_threadpool(_ensure_sample_video, sample_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    return FileResponse(mp4_path, media_type="video/mp4", filename=f"{sample_id}.mp4")


@router.post("/samples/{sample_id}/prefill", response_model=GalleryPrefillOut)
def prefill_gallery_sample(
    sample_id: str,
    tenant_id: TenantId,  # noqa: ARG001
    body: GalleryPrefillIn | None = None,
) -> GalleryPrefillOut:
    """Build a 'Use this' job prefill payload (topic, template, voice, script, scenes, provenance)."""
    req = body or GalleryPrefillIn()
    try:
        payload = gallery.build_remix_prefill(
            sample_id,
            topic_override=req.topic,
            template_override=req.template,
            voice_override=req.voice,
        )
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    return GalleryPrefillOut.model_validate(payload)


@router.post("/remixes", status_code=status.HTTP_201_CREATED, response_model=GalleryRemixOut)
def create_gallery_remix(body: GalleryRemixCreateIn, tenant_id: TenantId) -> GalleryRemixOut:
    """Create a tenant-isolated remix draft prefilled from a first-party gallery sample."""
    store = _remix_store()
    try:
        draft = store.create_remix_draft(
            str(tenant_id),
            body.sample_id,
            title=body.title,
            topic_override=body.topic,
            template_override=body.template,
            voice_override=body.voice,
            script_override=body.script,
        )
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    audit("gallery.remix_created", remix_id=draft["remix_id"], source_sample_id=draft["source_sample_id"])
    return GalleryRemixOut.model_validate(_remix_out(draft))


@router.get("/remixes", response_model=list[GalleryRemixOut])
def list_gallery_remixes(tenant_id: TenantId) -> list[GalleryRemixOut]:
    """List remix drafts owned by the authenticated tenant."""
    store = _remix_store()
    try:
        drafts = store.list_remix_drafts(str(tenant_id))
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    return [GalleryRemixOut.model_validate(_remix_out(d)) for d in drafts]


@router.get("/remixes/{remix_id}", response_model=GalleryRemixOut)
def get_gallery_remix(remix_id: str, tenant_id: TenantId) -> GalleryRemixOut:
    """Inspect one owned remix draft; unknown or cross-tenant IDs return 404."""
    store = _remix_store()
    try:
        draft = store.get_remix_draft(str(tenant_id), remix_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    return GalleryRemixOut.model_validate(_remix_out(draft))


@router.patch("/remixes/{remix_id}", response_model=GalleryRemixOut)
def update_gallery_remix(
    remix_id: str,
    body: GalleryRemixUpdateIn,
    tenant_id: TenantId,
) -> GalleryRemixOut:
    """Update an owned remix draft's title, topic, template, voice, script, or scenes (404 cross-tenant)."""
    store = _remix_store()
    try:
        draft = store.update_remix_draft(
            str(tenant_id),
            remix_id,
            title=body.title,
            topic=body.topic,
            template=body.template,
            voice=body.voice,
            script=body.script,
            scenes=body.scenes,
        )
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    audit("gallery.remix_updated", remix_id=draft["remix_id"])
    return GalleryRemixOut.model_validate(_remix_out(draft))


@router.delete("/remixes/{remix_id}", response_model=GalleryRemixDeleteOut)
def delete_gallery_remix(remix_id: str, tenant_id: TenantId) -> GalleryRemixDeleteOut:
    """Delete an owned remix draft and its local artifacts (404 cross-tenant)."""
    store = _remix_store()
    try:
        res = store.delete_remix_draft(str(tenant_id), remix_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    audit("gallery.remix_deleted", remix_id=remix_id)
    return GalleryRemixDeleteOut.model_validate(res)


@router.post("/remixes/{remix_id}/render", response_model=GalleryRemixOut)
async def render_gallery_remix(remix_id: str, tenant_id: TenantId) -> GalleryRemixOut:
    """Render an owned remix draft into a verified 1080x1920@30fps H.264+AAC MP4 with provenance."""
    store = _remix_store()
    try:
        draft = await run_in_threadpool(store.render_remix_draft, str(tenant_id), remix_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    audit("gallery.remix_rendered", remix_id=draft["remix_id"], source_sample_id=draft["source_sample_id"])
    return GalleryRemixOut.model_validate(_remix_out(draft))


@router.get("/remixes/{remix_id}/video")
def download_gallery_remix_video(remix_id: str, tenant_id: TenantId) -> FileResponse:
    """Stream the verified rendered MP4 for an owned remix draft (404 if missing, unrendered, or cross-tenant)."""
    store = _remix_store()
    try:
        draft = store.get_remix_draft(str(tenant_id), remix_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    raw_mp4 = draft.get("output_mp4")
    if draft["status"] != "rendered" or not raw_mp4:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "remix video not rendered yet")
    mp4_path = Path(str(raw_mp4)).resolve()
    root_resolved = store.workspace_root.resolve()
    if not mp4_path.is_relative_to(root_resolved) or not mp4_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "remix video file not found")
    return FileResponse(mp4_path, media_type="video/mp4", filename=f"{draft['remix_id']}.mp4")


@router.get("/remixes/{remix_id}/verify")
def get_gallery_remix_verify(remix_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Return the verification and provenance report for an owned rendered remix (404 cross-tenant)."""
    store = _remix_store()
    try:
        draft = store.get_remix_draft(str(tenant_id), remix_id)
    except gallery.GalleryError as exc:
        _raise_for_gallery_error(exc)
    ver = _sanitize_verification(draft.get("verification"))
    if draft["status"] != "rendered" or ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "remix verification not available yet")
    return ver
