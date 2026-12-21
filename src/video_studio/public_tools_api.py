"""Free public search-traffic tools HTTP API & zero-login HTML pages (VS-09-005).

Unauthenticated, per-IP rate-limited, cost-capped public routes (zero login required):
  GET    /tools                              SEO index page of all free public tools
  GET    /tools/{tool_slug}                  individual zero-login public tool HTML page
  GET    /v1/public-tools                    public tool catalog, limits, and media-rights policy
  POST   /v1/public-tools/script             offline-first short-form script generator
  POST   /v1/public-tools/hooks              offline-first multi-angle viral hook generator
  POST   /v1/public-tools/safe-zone/check    9:16 safe-zone checker (TikTok, Shorts, Reels)
  POST   /v1/public-tools/safe-zone/guide.png 1080x1920 annotated safe-zone guide PNG
  POST   /v1/public-tools/subtitles/convert  lossless bidirectional SRT <-> WebVTT converter

Authenticated, strict 404-isolated tenant workspace promotion routes:
  POST   /v1/public-tools/artifacts                 save a public-tool output to tenant workspace
  GET    /v1/public-tools/artifacts                 list this tenant's saved public-tool artifacts
  GET    /v1/public-tools/artifacts/{artifact_id}   fetch one saved artifact (404 for cross-tenant)
  DELETE /v1/public-tools/artifacts/{artifact_id}   delete one saved artifact (404 for cross-tenant)
"""

import base64
import binascii
import threading
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from video_studio import public_tools as pt
from video_studio.config import get_settings
from video_studio.observability import audit

_TRUSTED_PROXIES = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_LIMITER_LOCK = threading.Lock()
_PUBLIC_LIMITER: pt.PublicIpRateLimiter | None = None

# Optional cost-capped LLM hooks (None by default -> deterministic offline fallback with $0 spend).
_SCRIPT_LLM_FN: Callable[[dict[str, Any]], dict[str, Any] | str] | None = None
_HOOKS_LLM_FN: Callable[[dict[str, Any]], list[dict[str, Any]] | dict[str, Any] | str] | None = None


def get_public_limiter() -> pt.PublicIpRateLimiter:
    global _PUBLIC_LIMITER
    with _LIMITER_LOCK:
        if _PUBLIC_LIMITER is None:
            _PUBLIC_LIMITER = pt.PublicIpRateLimiter()
        return _PUBLIC_LIMITER


def reset_public_limiter(limiter: pt.PublicIpRateLimiter | None = None) -> None:
    """Replace or clear the process-wide public per-IP rate limiter (used in tests)."""
    global _PUBLIC_LIMITER
    with _LIMITER_LOCK:
        _PUBLIC_LIMITER = limiter


def _workspace_store() -> pt.PublicToolWorkspaceStore:
    return pt.PublicToolWorkspaceStore(pt.public_tools_db_path(get_settings().data_dir))


def _has_configured_llm_key() -> bool:
    s = get_settings()
    return bool(
        (getattr(s, "openrouter_api_key", None) or "").strip()
        or (getattr(s, "openai_api_key", None) or "").strip()
        or (getattr(s, "anthropic_api_key", None) or "").strip()
    )


def _extract_client_ip(request: Request) -> str:
    peer = (request.client.host if request.client else "").strip()
    if peer in _TRUSTED_PROXIES or not peer:
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
        if forwarded:
            return forwarded
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        if peer in ("localhost", "testclient", ""):
            return "127.0.0.1"
    return peer


def _handle_pt_error(exc: pt.PublicToolError) -> HTTPException:
    if isinstance(exc, pt.PublicToolRateLimitError):
        audit("public_tool.rate_limited", retry_after_s=exc.retry_after_s)
        return HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            str(exc),
            headers={
                "Retry-After": str(exc.retry_after_s),
                "X-RateLimit-Remaining": "0",
            },
        )
    if isinstance(exc, pt.PublicToolNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, pt.ProhibitedMediaSourceError):
        audit("public_tool.prohibited_source")
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    return HTTPException(exc.status_code, str(exc))


def _decode_image_b64(raw_b64: str | None) -> bytes | None:
    if raw_b64 is None:
        return None
    text = raw_b64.strip()
    if not text:
        raise pt.PublicToolError("image_base64 cannot be empty when provided")
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1].strip()
    max_b64_len = (pt.MAX_SAFE_ZONE_IMAGE_BYTES * 4 // 3) + 64
    if len(text) > max_b64_len:
        raise pt.PublicToolError(
            f"image payload exceeds maximum size of {pt.MAX_SAFE_ZONE_IMAGE_BYTES} bytes",
            status_code=413,
        )
    try:
        decoded = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise pt.PublicToolError(f"invalid base64 image payload: {exc}") from exc
    if len(decoded) > pt.MAX_SAFE_ZONE_IMAGE_BYTES:
        raise pt.PublicToolError(
            f"image payload exceeds maximum size of {pt.MAX_SAFE_ZONE_IMAGE_BYTES} bytes",
            status_code=413,
        )
    return decoded


# ---------------------------------------------------------------------------
# Request / Response Models
# ---------------------------------------------------------------------------


class PublicScriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=500)
    target_duration_s: int = Field(default=45, ge=15, le=180)
    tone: str = Field(default="bold", min_length=1, max_length=40)
    template_id: str | None = Field(default=None, max_length=40)
    audience: str = Field(default="general creators", min_length=1, max_length=120)
    action: str | None = Field(default=None, max_length=80)


class PublicHooksRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=500)
    count: int = Field(default=5, ge=1, le=10)
    angles: list[pt.HookAngle] | None = None
    action: str | None = Field(default=None, max_length=80)


class OverlayBoxIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="overlay", min_length=1, max_length=80)
    x: int = Field(ge=0, le=pt.SAFE_ZONE_CANVAS_W)
    y: int = Field(ge=0, le=pt.SAFE_ZONE_CANVAS_H)
    width: int = Field(gt=0, le=pt.SAFE_ZONE_CANVAS_W)
    height: int = Field(gt=0, le=pt.SAFE_ZONE_CANVAS_H)


class PublicSafeZoneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overlay_boxes: list[OverlayBoxIn] | None = Field(default=None, max_length=32)
    image_base64: str | None = None
    platforms: list[pt.PlatformId] | None = None
    pixel_danger_threshold: float = Field(default=0.025, gt=0.0, le=1.0, allow_inf_nan=False)
    action: str | None = Field(default=None, max_length=80)


class PublicSafeZoneGuideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overlay_boxes: list[OverlayBoxIn] | None = Field(default=None, max_length=32)
    image_base64: str | None = None
    platforms: list[pt.PlatformId] | None = None
    action: str | None = Field(default=None, max_length=80)


class PublicSubtitleConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: str = Field(min_length=1)
    target_format: pt.SubtitleFormat
    source_format: Literal["auto", "srt", "vtt"] = "auto"
    action: str | None = Field(default=None, max_length=80)


class PublicArtifactSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_kind: pt.ToolKind
    title: str = Field(min_length=1, max_length=160)
    payload: dict[str, Any]
    artifact_id: str | None = Field(default=None, min_length=1, max_length=128)


class PublicArtifactOut(BaseModel):
    artifact_id: str
    tenant_id: str
    tool_kind: pt.ToolKind
    title: str
    payload: dict[str, Any]
    created_at: str


class PublicArtifactDeletedOut(BaseModel):
    artifact_id: str
    deleted: bool


def build_router() -> APIRouter:
    from video_studio.api import TenantId

    router = APIRouter()

    # ---------------------------------------------------------------------------
    # Unauthenticated Public HTML Pages (SEO search traffic, per-IP rate-limited)
    # ---------------------------------------------------------------------------

    @router.get("/tools", response_class=HTMLResponse)
    def public_tools_index_page(request: Request) -> HTMLResponse:
        """Zero-login public HTML directory of free creator tools (rate-limited per IP)."""
        try:
            get_public_limiter().enforce(_extract_client_ip(request), "pages")
            html_doc = pt.render_public_tool_page(None, base_url=get_settings().public_base_url)
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        return HTMLResponse(html_doc, headers={"Cache-Control": "public, max-age=300"})

    @router.get("/tools/{tool_slug}", response_class=HTMLResponse)
    def public_tool_page(tool_slug: str, request: Request) -> HTMLResponse:
        """Zero-login public HTML page for one free tool; rejects platform video downloaders (422)."""
        try:
            get_public_limiter().enforce(_extract_client_ip(request), "pages")
            html_doc = pt.render_public_tool_page(tool_slug, base_url=get_settings().public_base_url)
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        return HTMLResponse(html_doc, headers={"Cache-Control": "public, max-age=300"})

    # ---------------------------------------------------------------------------
    # Unauthenticated Public Tool JSON & PNG Endpoints (per-IP rate-limited)
    # ---------------------------------------------------------------------------

    @router.get("/v1/public-tools")
    def get_public_tools_catalog(request: Request) -> dict[str, Any]:
        """List free public tools, rate limits, supported presets/platforms, and media-rights rules (no login)."""
        try:
            get_public_limiter().enforce(_extract_client_ip(request), "catalog")
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        return pt.public_tools_catalog(get_settings().public_base_url)

    @router.post("/v1/public-tools/script")
    def run_public_script_generator(body: PublicScriptRequest, request: Request) -> dict[str, Any]:
        """Generate a structured 9:16 script with zero login; uses offline fallback when no LLM key is configured."""
        llm_fn = _SCRIPT_LLM_FN if _has_configured_llm_key() else None
        try:
            return pt.generate_public_script(
                body.topic,
                target_duration_s=body.target_duration_s,
                tone=body.tone,
                template_id=body.template_id,
                audience=body.audience,
                action=body.action,
                client_ip=_extract_client_ip(request),
                limiter=get_public_limiter(),
                llm_fn=llm_fn,
            )
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc

    @router.post("/v1/public-tools/hooks")
    def run_public_hook_generator(body: PublicHooksRequest, request: Request) -> dict[str, Any]:
        """Generate 1-10 multi-angle 3-second viral hooks with zero login; uses offline fallback without LLM key."""
        llm_fn = _HOOKS_LLM_FN if _has_configured_llm_key() else None
        try:
            return pt.generate_public_hooks(
                body.topic,
                count=body.count,
                angles=body.angles,
                action=body.action,
                client_ip=_extract_client_ip(request),
                limiter=get_public_limiter(),
                llm_fn=llm_fn,
            )
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc

    @router.post("/v1/public-tools/safe-zone/check")
    def run_public_safe_zone_check(body: PublicSafeZoneRequest, request: Request) -> dict[str, Any]:
        """Check 9:16 overlay boxes and/or a base64 PNG/JPEG frame against TikTok, Shorts, and Reels UI chrome."""
        try:
            image_bytes = _decode_image_b64(body.image_base64)
            boxes = [b.model_dump() for b in body.overlay_boxes] if body.overlay_boxes else None
            return pt.check_safe_zones(
                overlay_boxes=boxes,
                image_bytes=image_bytes,
                platforms=body.platforms,
                pixel_danger_threshold=body.pixel_danger_threshold,
                action=body.action,
                client_ip=_extract_client_ip(request),
                limiter=get_public_limiter(),
            )
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc

    @router.post("/v1/public-tools/safe-zone/guide.png")
    def render_public_safe_zone_guide(body: PublicSafeZoneGuideRequest, request: Request) -> Response:
        """Render an annotated 1080x1920 9:16 PNG safe-zone guide (no login, per-IP rate-limited)."""
        try:
            image_bytes = _decode_image_b64(body.image_base64)
            boxes = [b.model_dump() for b in body.overlay_boxes] if body.overlay_boxes else None
            png = pt.render_safe_zone_guide_png(
                overlay_boxes=boxes,
                image_bytes=image_bytes,
                platforms=body.platforms,
                action=body.action,
                client_ip=_extract_client_ip(request),
                limiter=get_public_limiter(),
            )
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @router.post("/v1/public-tools/subtitles/convert")
    def run_public_subtitle_converter(body: PublicSubtitleConvertRequest, request: Request) -> dict[str, Any]:
        """Validate monotonic timestamps and losslessly convert subtitles between SRT and WebVTT (no login)."""
        try:
            return pt.convert_subtitles(
                body.payload,
                target_format=body.target_format,
                source_format=body.source_format,
                action=body.action,
                client_ip=_extract_client_ip(request),
                limiter=get_public_limiter(),
            )
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc

    # ---------------------------------------------------------------------------
    # Authenticated Tenant Workspace Artifacts (Strict 404 Tenant Isolation)
    # ---------------------------------------------------------------------------

    @router.post(
        "/v1/public-tools/artifacts",
        status_code=status.HTTP_201_CREATED,
        response_model=PublicArtifactOut,
    )
    def save_public_tool_artifact(body: PublicArtifactSaveRequest, tenant_id: TenantId) -> PublicArtifactOut:
        """Promote a public-tool output into the authenticated tenant workspace (404 on cross-tenant ID collision)."""
        try:
            saved = _workspace_store().save_tool_artifact(
                str(tenant_id),
                tool_kind=body.tool_kind,
                title=body.title,
                payload=body.payload,
                artifact_id=body.artifact_id,
            )
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        audit("public_tool.artifact_saved", artifact_id=saved["artifact_id"], tool_kind=saved["tool_kind"])
        return PublicArtifactOut(**saved)

    @router.get("/v1/public-tools/artifacts", response_model=list[PublicArtifactOut])
    def list_public_tool_artifacts(
        tenant_id: TenantId,
        tool_kind: Annotated[pt.ToolKind | None, Query()] = None,
    ) -> list[PublicArtifactOut]:
        """List this tenant's saved public-tool workspace artifacts, newest first."""
        try:
            rows = _workspace_store().list_tool_artifacts(str(tenant_id), tool_kind=tool_kind)
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        return [PublicArtifactOut(**row) for row in rows]

    @router.get("/v1/public-tools/artifacts/{artifact_id}", response_model=PublicArtifactOut)
    def get_public_tool_artifact(artifact_id: str, tenant_id: TenantId) -> PublicArtifactOut:
        """Fetch one tenant-owned public-tool artifact (404 for unknown, malformed, or cross-tenant IDs)."""
        try:
            row = _workspace_store().get_tool_artifact(str(tenant_id), artifact_id)
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        return PublicArtifactOut(**row)

    @router.delete("/v1/public-tools/artifacts/{artifact_id}", response_model=PublicArtifactDeletedOut)
    def delete_public_tool_artifact(artifact_id: str, tenant_id: TenantId) -> PublicArtifactDeletedOut:
        """Delete one tenant-owned public-tool artifact (404 for unknown, malformed, or cross-tenant IDs)."""
        try:
            out = _workspace_store().delete_tool_artifact(str(tenant_id), artifact_id)
        except pt.PublicToolError as exc:
            raise _handle_pt_error(exc) from exc
        audit("public_tool.artifact_deleted", artifact_id=out["artifact_id"])
        return PublicArtifactDeletedOut(**out)

    return router
