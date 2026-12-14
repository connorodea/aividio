"""Style-from-URL domain models, SSRF-guarded fetch stage, and TTL scratch hygiene.

Reuses VS-15-001 (`YtDlpReferenceMediaProvider`, `HttpProfileMediaProvider`, `netguard`)
and enforces analysis-only provenance (`REFERENCE_ANALYSIS_ONLY`). Downloaded media lives
only in tenant-scoped temporary scratch with a strict TTL and is never used as footage
in renders.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field

from video_studio.config import Settings
from video_studio.db import utcnow
from video_studio.intel import profile as ref_profile
from video_studio.intel import reference_download
from video_studio.intel.providers import tenant_intel_dir
from video_studio.observability import audit
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

log = logging.getLogger(__name__)

StyleStage = Literal["fetch", "analyze", "synthesize", "preview"]
STAGE_ORDER: tuple[StyleStage, ...] = ("fetch", "analyze", "synthesize", "preview")
Completeness = Literal["full", "partial"]

DEFAULT_MEDIA_TTL_S = 1800  # 30 minutes max retention for analysis-only scratch media
DEFAULT_FETCH_RETRIES = 3
DEFAULT_BACKOFF_BASE_S = 1.5
_MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024
_MAX_CAPTION_BYTES = 512 * 1024
_JS_RUNTIMES = ("deno", "node", "bun")
_RETRYABLE_FETCH_RE = re.compile(
    r"\b(?:HTTP Error (?:403|429|5\d\d)|403|429|too many requests|forbidden|timed? out|"
    r"connection (?:reset|refused|aborted)|temporarily unavailable)\b",
    re.IGNORECASE,
)


class StyleFromUrlError(Exception):
    """Domain error with HTTP status mapping for Style-from-URL workflows."""

    def __init__(self, message: str, *, status_code: int = 422, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class StageState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StyleStage
    status: Literal["pending", "running", "succeeded", "failed", "skipped"] = "pending"
    started_at: str | None = None
    finished_at: str | None = None
    detail: str | None = None
    error: str | None = None
    resumed_from_cache: bool = False


class StyleProgressEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=1)
    stage: StyleStage | Literal["pipeline"]
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "partial"]
    progress: float = Field(ge=0.0, le=1.0)
    detail: str
    agent: str | None = None
    timestamp: str


class FetchArtifact(BaseModel):
    """Result of the `fetch` stage (analysis-only provenance)."""

    model_config = ConfigDict(extra="forbid")

    source_url: str
    canonical_url: str
    platform: str
    completeness: Completeness
    fallback_reason: str | None = None
    title: str | None = None
    channel: str | None = None
    duration_s: float | None = None
    video_path: str | None = None
    thumbnail_paths: list[str] = Field(default_factory=list)
    captions_text: str | None = None
    chapters: list[dict[str, Any]] = Field(default_factory=list)
    provenance: str = REFERENCE_ANALYSIS_ONLY
    js_runtime: str | None = None
    attempts: int = 1
    fetched_at: str
    expires_at: str


class FieldCitation(BaseModel):
    """Links every synthesized template field back to the measurement that produced it."""

    model_config = ConfigDict(extra="forbid")

    field: str
    value: Any
    source_metric: str | None = None
    measured_value: Any = None
    rule: str
    is_default: bool = False
    flagged_reason: str | None = None


class StoryboardSlot(BaseModel):
    """One scene slot in the synthesized storyboard skeleton."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    role: Literal["hook", "intro", "section", "broll", "talking_head", "cta", "outro"]
    label: str
    start_s: float = Field(ge=0.0)
    duration_s: float = Field(gt=0.0)
    target_shots: int = Field(ge=1)
    motion: str
    overlay_types: list[str] = Field(default_factory=list)
    audio_cues: list[str] = Field(default_factory=list)
    caption_guidance: str
    notes: str = ""


class StyleReport(BaseModel):
    """Structured + human-readable report returned by GET /v1/templates/from-url/{id}/report."""

    model_config = ConfigDict(extra="forbid")

    completeness: Completeness
    fallback_reason: str | None = None
    summary: str
    unmeasured_defaults: list[str] = Field(default_factory=list)
    field_citations: list[FieldCitation] = Field(default_factory=list)
    storyboard_skeleton: list[StoryboardSlot] = Field(default_factory=list)
    measured_profile: dict[str, Any] = Field(default_factory=dict)
    format_profile: dict[str, Any] | None = None
    report_markdown: str = ""


def detect_js_runtime() -> str | None:
    """Detect an installed JS runtime (`deno`, `node`, or `bun`) for yt-dlp YouTube challenge solving."""
    for runtime in _JS_RUNTIMES:
        if shutil.which(runtime):
            return runtime
    return None


def redact_url_for_display(url: str) -> str:
    """Keep scheme + host + path (plus YouTube `v` parameter) while stripping arbitrary query tokens."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        with suppress(reference_download.ReferenceDownloadError):
            return reference_download.page_url(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", "", ""))


def validate_style_source_url(url: str, *, check_dns: bool = False) -> tuple[str, str]:
    """Validate a public video/page URL and classify platform (`youtube|tiktok|instagram|direct`).

    Enforces scheme/credentials rules and SSRF checks via `providers/netguard.py` for direct URLs,
    and VS-15-001 allow-listed page canonicalization for platform URLs.
    """
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > 2048 or any(ch.isspace() for ch in cleaned):
        raise StyleFromUrlError("Provide a valid public HTTP(S) video or page URL", status_code=422)
    try:
        parsed = urlsplit(cleaned)
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        raise StyleFromUrlError("Provide a valid public HTTP(S) video or page URL", status_code=422) from None
    if parsed.scheme not in {"https", "http"} or not host or "@" in parsed.netloc or parsed.username or parsed.password:
        raise StyleFromUrlError("Provide a public HTTP(S) URL without embedded credentials", status_code=422)

    if reference_download.is_platform_url(cleaned):
        try:
            canonical = reference_download.page_url(cleaned)
        except reference_download.ReferenceDownloadError as exc:
            raise StyleFromUrlError(str(exc), status_code=422) from exc
        if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
            platform = "youtube"
        elif host in {"tiktok.com", "www.tiktok.com"}:
            platform = "tiktok"
        else:
            platform = "instagram"
        return canonical, platform

    # Non-platform direct URL: require HTTPS (or HTTP only when explicitly validated) and enforce SSRF netguard.
    if parsed.scheme != "https":
        raise StyleFromUrlError("Direct video URLs must use HTTPS", status_code=422)
    effective_port = port or 443
    if check_dns:
        try:
            netguard.public_addresses(host, effective_port)
        except ProviderError as exc:
            raise StyleFromUrlError(f"URL blocked by SSRF guard: {exc}", status_code=422) from exc
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")), "direct"


def style_work_root(settings: Settings, tenant_id: UUID, style_job_id: UUID) -> Path:
    """Tenant-scoped persistent stage artifact folder (never contains raw downloaded video after cleanup)."""
    return tenant_intel_dir(settings.data_dir, tenant_id, "style-from-url", str(style_job_id))


def style_scratch_dir(settings: Settings, tenant_id: UUID, style_job_id: UUID) -> Path:
    """Tenant-scoped temporary analysis-only media scratch directory with TTL cleanup."""
    return tenant_intel_dir(settings.data_dir, tenant_id, "style-from-url-scratch", str(style_job_id))


def _write_scratch_manifest(scratch: Path, *, tenant_id: UUID, style_job_id: UUID, expires_at: datetime) -> None:
    scratch.mkdir(parents=True, exist_ok=True)
    ref_profile.write_json(
        scratch / ".ttl.json",
        {
            "tenant_id": str(tenant_id),
            "style_job_id": str(style_job_id),
            "provenance": REFERENCE_ANALYSIS_ONLY,
            "created_at": utcnow().isoformat(),
            "expires_at": expires_at.isoformat(),
            "expires_epoch": expires_at.timestamp(),
        },
    )


def cleanup_scratch(scratch: Path, *, reason: str = "completed") -> None:
    """Remove analysis-only downloaded video/scratch files and emit an audit trail."""
    if not scratch.exists():
        return
    meta: dict[str, Any] = {}
    with suppress(OSError, ValueError):
        meta = json.loads((scratch / ".ttl.json").read_text(encoding="utf-8"))
    shutil.rmtree(scratch, ignore_errors=True)
    audit(
        "style_from_url.scratch_deleted",
        style_job_id=meta.get("style_job_id", scratch.name),
        reason=reason,
        provenance=REFERENCE_ANALYSIS_ONLY,
    )


def sweep_expired_scratch(settings: Settings) -> int:
    """Delete any analysis-only scratch directories whose TTL has expired."""
    root = settings.data_dir / "tenants"
    if not root.is_dir():
        return 0
    now_ts = time.time()
    removed = 0
    for scratch in root.glob("*/intel/style-from-url-scratch/*"):
        if scratch.is_symlink() or not scratch.is_dir():
            continue
        expired = False
        ttl_file = scratch / ".ttl.json"
        try:
            if ttl_file.is_file():
                meta = json.loads(ttl_file.read_text(encoding="utf-8"))
                expired = float(meta.get("expires_epoch", 0)) <= now_ts
            else:
                expired = scratch.stat().st_mtime <= now_ts - DEFAULT_MEDIA_TTL_S
        except (OSError, ValueError, TypeError):
            expired = True
        if expired:
            cleanup_scratch(scratch, reason="ttl_expired")
            removed += 1
    return removed


def _yt_dlp_extra_args(js_runtime: str | None) -> list[str]:
    if not js_runtime:
        return []
    return ["--js-runtimes", js_runtime]


def _run_yt_dlp_metadata_fallback(
    url: str,
    scratch: Path,
    *,
    js_runtime: str | None,
    checkpoint: Callable[[], None],
) -> tuple[dict[str, Any], str | None, list[str]]:
    """Best-effort metadata + auto-captions + thumbnail extraction when full media download fails."""
    args = [
        "--dump-single-json",
        "--skip-download",
        "--write-auto-subs",
        "--write-subs",
        "--sub-langs",
        "en.*,en",
        "--sub-format",
        "vtt/srt/best",
        "--output",
        str(scratch / "meta.%(ext)s"),
        *_yt_dlp_extra_args(js_runtime),
        "--",
        url,
    ]
    cmd = [
        os.sys.executable,
        "-I",
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--proxy",
        "",
        "--no-playlist",
        "--socket-timeout",
        "20",
        "--retries",
        "0",
        "--no-progress",
        *args,
    ]
    env = {"PATH": os.defpath + os.pathsep + os.environ.get("PATH", ""), "HOME": str(scratch)}
    info: dict[str, Any] = {}
    try:
        proc = run_bounded(
            cmd,
            timeout=60,
            env=env,
            cwd=scratch,
            text=True,
            on_tick=checkpoint,
            tick_interval_s=0.5,
        )
        if proc.returncode == 0 and (proc.stdout or "").strip():
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, dict):
                info = parsed
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError, ValueError):
        info = {}

    captions_text: str | None = None
    for pattern in ("meta.*.vtt", "meta.*.srt", "*.vtt", "*.srt"):
        for sub_file in sorted(scratch.glob(pattern)):
            if sub_file.is_file() and 0 < sub_file.stat().st_size <= _MAX_CAPTION_BYTES:
                captions_text = sub_file.read_text(encoding="utf-8", errors="replace")
                break
        if captions_text:
            break

    thumb_paths: list[str] = []
    thumb_url = info.get("thumbnail")
    if isinstance(thumb_url, str) and thumb_url.startswith("https://"):
        with suppress(ProviderError, httpx.HTTPError, OSError):
            downloaded = _download_public_thumbnail(thumb_url, scratch / "thumbnail.jpg")
            if downloaded is not None:
                thumb_paths.append(str(downloaded))
    return info, captions_text, thumb_paths


def _download_public_thumbnail(url: str, dest: Path) -> Path | None:
    """Download a thumbnail image only after SSRF validation via netguard."""
    host, port = netguard.https_destination(url)
    addresses = netguard.public_addresses(host, port)
    ip = addresses[0]
    parsed = urlsplit(url)
    address = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    pinned = urlunsplit((parsed.scheme, address, parsed.path or "/", parsed.query, ""))
    headers = {"Host": parsed.netloc, "User-Agent": "VideoStudioStyleFromUrl/1.0"}
    with (
        httpx.Client(trust_env=False, timeout=15.0) as client,
        client.stream(
            "GET", pinned, headers=headers, extensions={"sni_hostname": host}, follow_redirects=False
        ) as resp,
    ):
        if resp.status_code != 200:
            return None
        ctype = resp.headers.get("content-type", "").split(";", 1)[0].lower()
        if not ctype.startswith("image/"):
            return None
        written = 0
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as fh:
            for chunk in resp.iter_raw():
                written += len(chunk)
                if written > _MAX_THUMBNAIL_BYTES:
                    dest.unlink(missing_ok=True)
                    return None
                fh.write(chunk)
        return dest if written > 0 else None


def _is_retryable_error(exc: Exception) -> bool:
    if isinstance(exc, ProviderError) and exc.retryable:
        return True
    return bool(_RETRYABLE_FETCH_RE.search(str(exc)))


def fetch_reference_media(
    *,
    url: str,
    tenant_id: UUID,
    style_job_id: UUID,
    settings: Settings,
    provider: ref_profile.ProfileMediaProvider | None = None,
    checkpoint: Callable[[], None] = lambda: None,
    on_event: Callable[[str, float], None] | None = None,
    max_retries: int = DEFAULT_FETCH_RETRIES,
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    metadata_fallback_fn: Callable[[str, Path, str | None], tuple[dict[str, Any], str | None, list[str]]] | None = None,
    media_ttl_s: int = DEFAULT_MEDIA_TTL_S,
) -> FetchArtifact:
    """Stage `fetch`: analysis-only download with JS runtime, 429/403 retry backoff, TTL, and partial fallback."""
    canonical_url, platform = validate_style_source_url(url, check_dns=provider is None)
    scratch = style_scratch_dir(settings, tenant_id, style_job_id)
    now = utcnow()
    expires_at = now + timedelta(seconds=max(60, int(media_ttl_s)))
    _write_scratch_manifest(scratch, tenant_id=tenant_id, style_job_id=style_job_id, expires_at=expires_at)

    js_runtime = detect_js_runtime()
    if on_event:
        on_event(f"Validating {platform} reference URL (analysis-only)", 0.05)

    active_provider = provider
    if active_provider is None:
        if platform in {"youtube", "tiktok", "instagram"}:
            active_provider = _StyleYtDlpProvider(
                tenant_id=tenant_id,
                settings=settings,
                checkpoint=checkpoint,
                js_runtime=js_runtime,
            )
        else:
            active_provider = ref_profile.HttpProfileMediaProvider(
                tenant_id=tenant_id,
                allow_network=True,
                public_only=True,
                checkpoint=checkpoint,
            )

    last_error: Exception | None = None
    attempts = 0
    for attempt in range(1, max(1, max_retries) + 1):
        checkpoint()
        attempts = attempt
        try:
            if on_event:
                on_event(f"Fetching reference media (attempt {attempt}/{max_retries})", 0.10 + 0.04 * (attempt - 1))
            fetched = active_provider.fetch_profile_media(canonical_url, scratch)
            source = dict(fetched.source or {})
            chapters = [dict(c) for c in (fetched.chapters or ()) if isinstance(c, dict)]
            return FetchArtifact(
                source_url=redact_url_for_display(url),
                canonical_url=canonical_url,
                platform=platform,
                completeness="full",
                fallback_reason=None,
                title=str(source["title"]) if source.get("title") else None,
                channel=str(source["channel"]) if source.get("channel") else None,
                duration_s=float(source["duration_s"]) if source.get("duration_s") is not None else None,
                video_path=str(fetched.video_path),
                thumbnail_paths=[],
                captions_text=fetched.captions_text,
                chapters=chapters,
                provenance=REFERENCE_ANALYSIS_ONLY,
                js_runtime=js_runtime,
                attempts=attempts,
                fetched_at=now.isoformat(),
                expires_at=expires_at.isoformat(),
            )
        except Exception as exc:
            last_error = exc
            if attempt < max_retries and _is_retryable_error(exc):
                delay = backoff_base_s * (2 ** (attempt - 1))
                if on_event:
                    on_event(f"Transient fetch error ({exc}); backing off {delay:.1f}s", 0.12)
                sleep_fn(delay)
                continue
            break

    # Download failed: fall back to metadata + captions + thumbnails and mark the profile "partial".
    fallback_reason = str(last_error) if last_error is not None else "Reference media download failed"
    if on_event:
        on_event("Media download unavailable; falling back to metadata + captions + thumbnails (partial)", 0.22)

    if metadata_fallback_fn is not None:
        info, captions_text, thumb_paths = metadata_fallback_fn(canonical_url, scratch, js_runtime)
    elif platform in {"youtube", "tiktok", "instagram"}:
        info, captions_text, thumb_paths = _run_yt_dlp_metadata_fallback(
            canonical_url, scratch, js_runtime=js_runtime, checkpoint=checkpoint
        )
    else:
        info, captions_text, thumb_paths = {}, None, []

    raw_duration = info.get("duration")
    duration_s = (
        float(raw_duration)
        if isinstance(raw_duration, (int, float)) and math.isfinite(raw_duration) and raw_duration > 0
        else None
    )
    raw_chapters = info.get("chapters")
    chapters = [dict(c) for c in raw_chapters if isinstance(c, dict)] if isinstance(raw_chapters, list) else []

    return FetchArtifact(
        source_url=redact_url_for_display(url),
        canonical_url=canonical_url,
        platform=platform,
        completeness="partial",
        fallback_reason=fallback_reason[:300],
        title=str(info["title"])[:300] if isinstance(info.get("title"), str) else None,
        channel=str(info["channel"] or info.get("uploader") or "")[:300] or None
        if isinstance(info.get("channel") or info.get("uploader"), str)
        else None,
        duration_s=duration_s,
        video_path=None,
        thumbnail_paths=thumb_paths,
        captions_text=captions_text,
        chapters=chapters,
        provenance=REFERENCE_ANALYSIS_ONLY,
        js_runtime=js_runtime,
        attempts=attempts,
        fetched_at=now.isoformat(),
        expires_at=expires_at.isoformat(),
    )


_YTDLP_RUN_LOCK = threading.Lock()


class _StyleYtDlpProvider(reference_download.YtDlpReferenceMediaProvider):
    """Extends VS-15-001 YtDlpReferenceMediaProvider with JS runtime flags for YouTube challenges."""

    def __init__(
        self,
        *,
        tenant_id: UUID,
        settings: Settings,
        checkpoint: Callable[[], None] = lambda: None,
        js_runtime: str | None = None,
    ) -> None:
        super().__init__(tenant_id=tenant_id, settings=settings, checkpoint=checkpoint)
        self.js_runtime = js_runtime

    def _fetch(self, url: str, work_dir: Path) -> ref_profile.FetchedProfileMedia:
        if not self.js_runtime:
            return super()._fetch(url, work_dir)
        # Guard the module-level _run wrapper with a lock so concurrent worker threads never race.
        js_args = _yt_dlp_extra_args(self.js_runtime)
        with _YTDLP_RUN_LOCK:
            orig_run = reference_download._run

            def _run_with_js(args: list[str], work: Path, **kwargs: Any) -> str:
                return orig_run([*js_args, *args], work, **kwargs)

            reference_download._run = _run_with_js  # type: ignore[assignment]
            try:
                return super()._fetch(url, work_dir)
            finally:
                reference_download._run = orig_run  # type: ignore[assignment]


def skeleton_to_storyboard(
    title: str,
    slots: list[StoryboardSlot] | list[dict[str, Any]],
    *,
    canvas: tuple[int, int] = (1080, 1920),
    fps: int = 30,
) -> Any:
    """Convert a Style-from-URL ``storyboard_skeleton`` into the canonical ``video_studio.storyboard.Storyboard``."""
    from video_studio.storyboard import (
        AssetRef,
        DialogueLine,
        MotionSpec,
        OverlaySpec,
        Scene,
        Storyboard,
        StoryboardProvenance,
        TransitionOut,
        VisualSpec,
        normalize_overlay_type,
    )

    scenes: list[Scene] = []
    cursor_ms = 0
    for idx, raw_slot in enumerate(slots, start=1):
        slot = raw_slot if isinstance(raw_slot, StoryboardSlot) else StoryboardSlot.model_validate(raw_slot)
        dur_ms = max(500, int(round(slot.duration_s * 1000)))
        start_ms = cursor_ms
        end_ms = cursor_ms + dur_ms
        cursor_ms = end_ms
        motion_type = (
            slot.motion if slot.motion in ("none", "zoom_in", "zoom_out", "pan_left", "pan_right") else "zoom_in"
        )
        overlays: list[OverlaySpec] = []
        for ov_type_raw in slot.overlay_types[:4]:
            otype = normalize_overlay_type(ov_type_raw) or "callout"
            overlays.append(OverlaySpec(type=otype, text=slot.label[:72], position="top"))
        scenes.append(
            Scene(
                scene_id=f"SC-{idx:02d}",
                start_ms=start_ms,
                end_ms=end_ms,
                dialogue=[DialogueLine(speaker="Narrator", text=(slot.notes or slot.label)[:500])],
                visual=VisualSpec(
                    asset_ref=AssetRef(generate_prompt=f"{slot.role}: {slot.label}"[:1000]),
                    motion=MotionSpec(type=motion_type),  # type: ignore[arg-type]
                ),
                overlays=overlays,
                transition_out=TransitionOut(type="hard_cut", duration_ms=0),
            )
        )
    if not scenes:
        raise ValueError("storyboard_skeleton must contain at least one slot")
    return Storyboard(
        title=title.strip()[:200] or "Style Template Storyboard",
        canvas=canvas,
        fps=fps,
        target_duration_ms=cursor_ms,
        scenes=scenes,
        provenance=StoryboardProvenance(source="style_from_url", generator="skeleton_to_storyboard"),
    )
