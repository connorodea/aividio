"""MCP server (VS-07-009, expanded for full CLI/API parity): lets an agent make, edit, manage and publish videos
through the HTTP API with the tenant's own API key.

It runs on the user's machine over stdio (default) or Streamable HTTP (`--http --port`) and holds no privileges of its
own: it reads VS_API_URL and VS_API_KEY (or the `video-studio login` config) and every call is an ordinary API request,
so quotas and tenant isolation apply unchanged.
"""

import argparse
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID

import httpx
from pydantic import Field

from video_studio.client import Client, ClientConfig, ClientError
from video_studio.usage import CREATIVE_RENDER_KIND

DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_HTTP_PATH = "/mcp"

_STATUS_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    500: "internal_error",
    502: "bad_gateway",
    504: "gateway_timeout",
}

_DISABLED_HINTS = ("is off", "turned off", "disabled", "not enabled", "not configured", "not available")


def format_tool_error(exc: BaseException) -> dict[str, Any]:
    """Map API/transport/input exceptions into a structured MCP error payload with `code` and `retryable`."""
    if isinstance(exc, ClientError):
        status = exc.status
        message = str(exc)
        lower = message.lower()
        retry_after = exc.retry_after
        if exc.code:
            code = exc.code
        elif status is None:
            code = "not_configured" if ("vs_api_key" in lower or "not logged in" in lower) else "transport_error"
        elif status == 429:
            if "concurrency" in lower:
                code = "concurrency_limit"
            elif "quota" in lower or "monthly" in lower:
                code = "quota_exceeded"
            elif "rate" in lower or retry_after is not None:
                code = "rate_limited"
            else:
                code = "limit_exceeded"
        elif status == 503:
            if any(hint in lower for hint in _DISABLED_HINTS) and retry_after is None:
                code = "feature_disabled"
            else:
                code = "service_unavailable"
        elif status in _STATUS_CODES:
            code = _STATUS_CODES[status]
        elif status >= 500:
            code = "server_error"
        else:
            code = "client_error"

        if status is None:
            retryable = code == "transport_error"
        elif status == 429:
            retryable = code in {"rate_limited", "concurrency_limit"}
        elif status == 503:
            retryable = code != "feature_disabled"
        elif status >= 500:
            retryable = True
        else:
            retryable = False

        err: dict[str, Any] = {
            "code": code,
            "message": message,
            "status": status,
            "retryable": retryable,
        }
        if retry_after is not None:
            err["retry_after"] = retry_after
        return {"error": err}

    if isinstance(exc, httpx.HTTPError):
        return {
            "error": {
                "code": "transport_error",
                "message": str(exc) or type(exc).__name__,
                "status": None,
                "retryable": True,
            }
        }

    return {
        "error": {
            "code": "invalid_input",
            "message": str(exc),
            "status": None,
            "retryable": False,
        }
    }


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SLUG_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SAFE_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(?:mp4|mov|webm|mkv)$", re.IGNORECASE)
_WORKFLOW_STAGES = frozenset({"look", "motion", "qa"})
_PUBLICATION_ACTIONS = frozenset({"submit", "approve", "cancel", "reconcile", "resolve"})


def _validate_uuid(value: str | UUID, name: str = "id") -> str:
    """Validate a strict hyphenated UUID (or UUID instance) and return its canonical lowercase string."""
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise ValueError(f"invalid {name}: expected UUID")
    return str(UUID(value))


def _validate_slug_id(value: str, name: str = "id") -> str:
    """Validate a lowercase hyphenated slug identifier (e.g. catalog type id)."""
    if not isinstance(value, str) or len(value) > 64 or not _SLUG_ID_RE.fullmatch(value):
        raise ValueError(f"invalid {name}: expected lowercase slug identifier")
    return value


def _validate_identifier(value: str, name: str = "id") -> str:
    """Validate a creative library or design identifier."""
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"invalid {name}: expected identifier")
    return value


def _validate_artifact_id(value: str, name: str = "artifact_id") -> str:
    """Validate a public-tool artifact identifier with no path traversal or query characters."""
    if not isinstance(value, str) or ".." in value or not _SAFE_ARTIFACT_ID_RE.fullmatch(value):
        raise ValueError(f"invalid {name}: expected safe artifact identifier")
    return value


def _validate_asset_name(value: str, name: str = "name") -> str:
    """Validate a B-roll video asset filename with no path traversal, separators, query, or fragment characters."""
    if not isinstance(value, str) or ".." in value or not _ASSET_NAME_RE.fullmatch(value):
        raise ValueError(f"invalid {name}: expected video asset filename")
    return value


def _validate_choice(value: str, allowed: frozenset[str], name: str) -> str:
    """Validate an enumerated path segment against an explicit allowlist."""
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"invalid {name}: must be one of {sorted(allowed)}")
    return value


def _build_api_path(prefix: str, *segments: str) -> str:
    """Build an API path from a fixed prefix and validated segments, URL-encoding every segment."""
    base = prefix.rstrip("/")
    if not segments:
        return base
    encoded = "/".join(quote(seg, safe="") for seg in segments)
    return f"{base}/{encoded}"


def _safe_download_target(folder: Path, file_name: str) -> Path:
    if file_name in {"", ".", ".."} or "/" in file_name or "\\" in file_name or Path(file_name).name != file_name:
        raise ValueError(f"unsafe download file name: {file_name!r}")
    root = folder.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / file_name
    if dest.is_symlink() or not dest.resolve().is_relative_to(root):
        raise ValueError(f"refusing to write outside destination folder: {file_name!r}")
    return dest


def _safe_save_path(save_to: str) -> Path:
    target = Path(save_to).expanduser()
    if target.is_symlink() or target.is_dir():
        raise ValueError(f"refusing to overwrite symlink or directory: {save_to}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _existing_file(file_path: str) -> Path:
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise ValueError(f"no file at {file_path}")
    return path


def build_server(
    client_factory: Callable[[], Client] | None = None,
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    streamable_http_path: str = DEFAULT_HTTP_PATH,
    stateless_http: bool = False,
    json_response: bool = False,
):
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

    from video_studio.creative_contracts import (
        MAX_REVISIONS_PER_TENANT,
        BatchInput,
        ElementCatalogEntry,
        ElementManifest,
        RenderRequest,
        Revision,
        summarize_element,
    )
    from video_studio.graphics.creative_design import DesignValues
    from video_studio.graphics.creative_spec import Identifier

    make_client = client_factory or (lambda: Client(ClientConfig.load()))

    class _VideoStudioMCP(FastMCP):
        async def call_tool(self, name: str, arguments: dict[str, Any]):
            try:
                return await super().call_tool(name, arguments)
            except ToolError as exc:
                cause = exc.__cause__
                payload = (
                    format_tool_error(cause)
                    if isinstance(cause, (ClientError, httpx.HTTPError, ValueError, OSError))
                    else {
                        "error": {
                            "code": "invalid_input",
                            "message": str(exc),
                            "status": None,
                            "retryable": False,
                        }
                    }
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                    structuredContent=payload,
                    isError=True,
                )

    server = _VideoStudioMCP(
        "video-studio",
        host=host,
        port=port,
        streamable_http_path=streamable_http_path,
        stateless_http=stateless_http,
        json_response=json_response,
    )

    def api(
        method: str,
        path: str,
        body: dict | None = None,
        params: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        if not path.startswith("/v1/studio/") or "?" in path or "#" in path or "\\" in path or ".." in path.split("/"):
            raise ValueError(f"unsafe studio API path: {path!r}")
        kw = {"headers": headers} if headers else {}
        return make_client().studio(method, path, json=body, params=params, **kw)

    def project(project_id: str, *tail: str) -> str:
        return _build_api_path("/v1/studio/projects", _validate_uuid(project_id, "project_id"), *tail)

    # ---------- videos, jobs, scripts, batches & experiments ----------

    @server.tool()
    def create_job(
        topic: Annotated[
            str, Field(description="Video subject (3-500 chars); becomes title and fallback search term.")
        ],
        template: Annotated[str, Field(description="Template id from list_templates, or 'auto'.")] = "bold",
        script: Annotated[str | None, Field(description="Exact script to narrate instead of generating one.")] = None,
        voice: Annotated[str | None, Field(description="Voice id from list_voices (e.g. 'af_bella').")] = None,
        speed: Annotated[
            float | None, Field(ge=0.7, le=1.3, description="Narration speed multiplier (0.7-1.3).")
        ] = None,
        visuals: Annotated[Literal["ai", "stock"] | None, Field(description="Visual source: 'ai' or 'stock'.")] = None,
        visual_style: Annotated[
            str | None,
            Field(
                min_length=2,
                max_length=64,
                description="Visual style preset slug or custom UUID (e.g. anime, watercolor, claymation, cinematic).",
            ),
        ] = None,
        quality_tier: Annotated[
            Literal["standard", "high", "ultra"] | None,
            Field(description="fal.ai model quality tier: 'standard', 'high', or 'ultra'."),
        ] = None,
        transition: Annotated[str | None, Field(description="Transition id from list_transitions.")] = None,
        effects: Annotated[bool | None, Field(description="Enable template effects pack (default true).")] = None,
        music: Annotated[str | None, Field(description="Music track id or 'none' to mute music bed.")] = None,
        webhook_url: Annotated[
            str | None, Field(description="Public HTTPS webhook URL for completion delivery.")
        ] = None,
        preset_id: Annotated[str | None, Field(description="Preset UUID from list_presets to fill defaults.")] = None,
        brand_kit_id: Annotated[str | None, Field(description="Brand kit UUID from list_presets.")] = None,
        voiceover_upload_id: Annotated[
            str | None, Field(description="Ready audio upload UUID to narrate instead of TTS.")
        ] = None,
        caption_style: Annotated[str | None, Field(description="Caption style id from list_caption_styles.")] = None,
        caption_font: Annotated[str | None, Field(description="Caption font UUID from list_caption_fonts.")] = None,
        caption_emoji: Annotated[
            bool | None, Field(description="Show keyword emojis (requires caption_style).")
        ] = None,
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Idempotency key for safe retries.")
        ] = None,
    ) -> dict:
        """Queue one 9:16 narrated video about `topic`. Returns the job; poll job_status or wait_for_job with its id.

        Counts against the account's quota. `script` narrates that text instead of writing one. See list_templates and
        list_voices for valid names. `preset_id` / `brand_kit_id` (see list_presets) fill in the options you leave out.
        `webhook_url` needs a signing secret (POST /v1/webhooks/secret). Reuse an
        `idempotency_key` to retry without making a second video."""
        if music is not None:
            return make_client().create_job_with_options(
                topic,
                idempotency_key=idempotency_key,
                template=template,
                script=script,
                voice=voice,
                speed=speed,
                visuals=visuals,
                transition=transition,
                effects=effects,
                music=music,
                voiceover_upload_id=voiceover_upload_id,
                caption_style=caption_style,
                caption_font=caption_font,
                caption_emoji=caption_emoji,
                webhook_url=webhook_url,
                preset_id=preset_id,
                brand_kit_id=brand_kit_id,
            )
        return make_client().create_job(
            topic,
            idempotency_key=idempotency_key,
            template=template,
            script=script,
            voice=voice,
            speed=speed,
            visuals=visuals,
            visual_style=visual_style,
            quality_tier=quality_tier,
            transition=transition,
            effects=effects,
            voiceover_upload_id=voiceover_upload_id,
            caption_style=caption_style,
            caption_font=caption_font,
            caption_emoji=caption_emoji,
            webhook_url=webhook_url,
            preset_id=preset_id,
            brand_kit_id=brand_kit_id,
        )

    @server.tool()
    def create_source_job(
        kind: Annotated[
            Literal["url", "pdf", "social_post", "audio"],
            Field(description="Multimodal source kind: 'url', 'pdf', 'social_post', or 'audio'."),
        ],
        url: Annotated[
            str | None,
            Field(description="Public HTTPS article URL (required when kind='url'; validated by netguard)."),
        ] = None,
        upload_id: Annotated[
            str | None,
            Field(description="Ready PDF or audio upload UUID (required when kind='pdf' or kind='audio')."),
        ] = None,
        text: Annotated[
            str | None,
            Field(description="Social post or thread text (required when kind='social_post')."),
        ] = None,
        author_handle: Annotated[
            str | None, Field(description="Optional author handle for kind='social_post'.")
        ] = None,
        platform: Annotated[str | None, Field(description="Optional source platform for kind='social_post'.")] = None,
        language: Annotated[
            str | None, Field(description="Optional ISO 639-1 language code for kind='audio' transcription.")
        ] = None,
        topic: Annotated[
            str | None, Field(description="Optional override title (3-500 chars); derived from source when omitted.")
        ] = None,
        template: Annotated[str, Field(description="Template id from list_templates, or 'auto'.")] = "bold",
        caption_style: Annotated[str | None, Field(description="Caption style id from list_caption_styles.")] = None,
        webhook_url: Annotated[
            str | None, Field(description="Public HTTPS webhook URL for completion delivery.")
        ] = None,
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Idempotency key for safe retries.")
        ] = None,
    ) -> dict:
        """Queue one 9:16 video from an article URL, PDF upload, social post text, or audio upload (POST /v1/jobs).

        Article URLs are checked by netguard (public HTTPS only); PDFs and articles are summarized into scenes,
        social posts/threads are structured into scenes, and audio uploads are transcribed with matched visuals."""
        source: dict[str, Any] = {"kind": kind}
        if kind == "url":
            if not url or not url.strip():
                raise ValueError("url is required when kind='url'")
            source["url"] = url.strip()
        elif kind in ("pdf", "audio"):
            if not upload_id:
                raise ValueError(f"upload_id is required when kind='{kind}'")
            source["upload_id"] = _validate_uuid(upload_id, "upload_id")
            if kind == "audio" and language:
                source["language"] = language
        elif kind == "social_post":
            if not text or not text.strip():
                raise ValueError("text is required when kind='social_post'")
            source["text"] = text
            if author_handle:
                source["author_handle"] = author_handle
            if platform:
                source["platform"] = platform
        return make_client().create_source_job(
            source,
            topic=topic,
            template=template,
            caption_style=caption_style,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def job_status(job_id: Annotated[str, Field(description="Job UUID.")]) -> dict:
        """One job: status (queued, running, succeeded, failed, cancelled), progress, error and result."""
        return make_client().job(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def list_jobs(
        limit: Annotated[int, Field(ge=1, le=100, description="Max jobs to return (1-100).")] = 20,
        before: Annotated[str | None, Field(description="ISO 8601 timestamp cursor for pagination.")] = None,
    ) -> list:
        """Recent jobs, newest first: videos and studio jobs (see each one's kind)."""
        return make_client().jobs(limit, before=before)

    @server.tool()
    def wait_for_job(
        job_id: Annotated[str, Field(description="Job UUID to wait on.")],
        timeout_seconds: Annotated[int, Field(ge=1, le=900, description="Max seconds to wait (1-900).")] = 120,
    ) -> dict:
        """Hold on a job until it succeeds, fails or is cancelled, or the time is up (then it still shows running)."""
        return make_client().wait_for_job(_validate_uuid(job_id, "job_id"), min(max(timeout_seconds, 1), 900))

    @server.tool()
    def cancel_job(job_id: Annotated[str, Field(description="Job UUID to cancel.")]) -> dict:
        """Stop a queued or running job."""
        return make_client().cancel(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def purge_job(
        job_id: Annotated[str, Field(description="Finished job UUID whose stored files should be purged.")],
    ) -> dict:
        """Delete a finished job's rendered media files from storage (confirming you already downloaded them)."""
        return make_client().purge(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def job_files(job_id: Annotated[str, Field(description="Succeeded job UUID.")]) -> dict:
        """List finished job files. For creative renders, use download_job_files to save the listed files."""
        jid = _validate_uuid(job_id, "job_id")
        client = make_client()
        kind = client.job(jid).get("kind")
        files = client.files(jid)
        return {"files": sorted(files)} if kind == CREATIVE_RENDER_KIND else files

    @server.tool()
    def download_job_files(
        job_id: Annotated[str, Field(description="Succeeded job UUID.")],
        dest_dir: Annotated[str, Field(description="Local directory path to save downloaded files into.")],
        names: Annotated[list[str] | None, Field(description="Optional subset of file names to download.")] = None,
    ) -> dict:
        """Save a finished job's files (the video, transcripts, edit files, clips) into a folder on this computer."""
        jid = _validate_uuid(job_id, "job_id")
        client, folder = make_client(), Path(dest_dir)
        links = client.files(jid)
        saved = {}
        for file_name, url in links.items():
            if names is None or file_name in names:
                dest = _safe_download_target(folder, file_name)
                saved[file_name] = str(client.download(url, dest))
        return {"saved": saved}

    @server.tool()
    def write_script(
        topic: Annotated[str, Field(min_length=3, max_length=500, description="Topic to write a script for.")],
        script: Annotated[
            str | None, Field(max_length=5000, description="Optional custom script markup to parse into spoken lines.")
        ] = None,
    ) -> dict:
        """Generate or parse a narration script without queueing a video job. Nothing is stored."""
        return make_client().write_script(topic, script=script)

    @server.tool()
    def edit_job_captions(
        job_id: Annotated[str, Field(description="Succeeded topic job UUID.")],
        captions: Annotated[
            list[dict], Field(description="Caption edit list, e.g. [{'index': 0, 'text': 'Updated line'}].")
        ],
        caption_style: Annotated[dict | None, Field(description="Optional caption style overrides.")] = None,
    ) -> dict:
        """Re-render a finished video job with edited captions as a new child job, reusing media and narration."""
        return make_client().edit(_validate_uuid(job_id, "job_id"), captions, caption_style=caption_style)

    @server.tool()
    def list_job_scenes(
        job_id: Annotated[str, Field(description="Succeeded topic job UUID.")],
    ) -> dict:
        """Inspect the ordered visual scenes, assets, timings, and captions of a finished video job."""
        return make_client().job_scenes(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def edit_job_scenes(
        job_id: Annotated[str, Field(description="Succeeded topic job UUID.")],
        ops: Annotated[
            list[dict],
            Field(
                min_length=1,
                description=(
                    "Atomic list of scene-edit ops: {'op':'reorder','order':[...]}, "
                    "{'op':'replace','scene_index':N,'upload_id':'<uuid>','motion':...}, or "
                    "{'op':'regenerate','scene_index':N,'prompt':'...','motion':...}."
                ),
            ),
        ],
    ) -> dict:
        """Reorder scenes, replace a scene with an upload, or regenerate a scene from a prompt as a child job."""
        return make_client().edit_job_scenes(_validate_uuid(job_id, "job_id"), ops)

    @server.tool()
    def list_job_versions(
        job_id: Annotated[str, Field(description="Any job UUID in a version lineage chain.")],
    ) -> dict:
        """Return the ordered, hash-chain verified version history (v1..vK) for a job and its child edits."""
        return make_client().job_versions(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def translate_job_captions(
        job_id: Annotated[str, Field(description="Succeeded job UUID.")],
        language: Annotated[str, Field(description="Target ISO 639-1 language code (e.g. 'es', 'fr', 'de').")],
        captions: Annotated[
            list[str] | None, Field(description="Optional pre-translated caption lines (one per original caption).")
        ] = None,
        hook: Annotated[str | None, Field(max_length=80, description="Optional translated hook title.")] = None,
    ) -> dict:
        """Re-render a finished job with translated captions in another language as a new child job."""
        return make_client().translate_job(_validate_uuid(job_id, "job_id"), language, captions=captions, hook=hook)

    @server.tool()
    def get_export_capabilities() -> dict:
        """Return this tenant's plan-scoped export resolutions (1080p/1440p/2160p), fps, presets, and duration caps."""
        return make_client().export_capabilities()

    @server.tool()
    def export_job(
        job_id: Annotated[str, Field(description="Succeeded topic job UUID.")],
        preset: Annotated[
            Literal["vertical", "portrait", "portrait45", "square", "landscape"],
            Field(
                description=(
                    "Target aspect ratio preset: 'vertical'/'portrait' (9:16), "
                    "'portrait45' (4:5), 'square' (1:1), or 'landscape' (16:9)."
                )
            ),
        ] = "vertical",
        fps: Annotated[
            Literal[30, 60],
            Field(description="Output frame rate: 30 or 60 (60 fps requires a paid plan)."),
        ] = 30,
        resolution: Annotated[
            Literal["1080p", "1440p", "2160p", "2k", "4k"],
            Field(
                description=(
                    "Target resolution tier: '1080p' (all plans), '1440p'/'2k' (pro+), or '2160p'/'4k' (business)."
                )
            ),
        ] = "1080p",
        include_gif: Annotated[
            bool,
            Field(description="Also export an animated Lanczos palette GIF (preview.gif) downloadable via job_files."),
        ] = False,
        include_greenscreen_captions: Annotated[
            bool,
            Field(description=("Also export a caption-only chroma-key MP4 (captions_greenscreen.mp4) via job_files.")),
        ] = False,
        chroma_hex: Annotated[
            str,
            Field(
                pattern=r"^#[0-9A-Fa-f]{6}$",
                description="Hex background color for green-screen captions (default #00FF00).",
            ),
        ] = "#00FF00",
        gif_width: Annotated[
            int,
            Field(ge=64, le=1920, description="Even pixel width for optional preview.gif (default 540)."),
        ] = 540,
        gif_fps: Annotated[
            int,
            Field(ge=1, le=30, description="Frame rate for optional preview.gif (default 15)."),
        ] = 15,
        gif_max_duration_ms: Annotated[
            int,
            Field(gt=0, le=60_000, description="Maximum GIF duration in milliseconds (default 15000)."),
        ] = 15_000,
    ) -> dict:
        """Re-render a finished job at another aspect ratio, resolution (1080p/1440p/2160p), and/or fps."""
        jid = _validate_uuid(job_id, "job_id")
        if (
            fps == 30
            and resolution == "1080p"
            and not include_gif
            and not include_greenscreen_captions
            and chroma_hex == "#00FF00"
            and gif_width == 540
            and gif_fps == 15
            and gif_max_duration_ms == 15_000
        ):
            return make_client().export(jid, preset)
        return make_client().export_video(
            jid,
            preset,
            fps=fps,
            resolution=resolution,
            include_gif=include_gif,
            include_greenscreen_captions=include_greenscreen_captions,
            chroma_hex=chroma_hex,
            gif_width=gif_width,
            gif_fps=gif_fps,
            gif_max_duration_ms=gif_max_duration_ms,
        )

    @server.tool()
    def create_batch(
        name: Annotated[str, Field(min_length=1, max_length=200, description="Batch campaign name.")],
        topics: Annotated[list[str], Field(min_length=1, description="List of video topics to queue in one batch.")],
        template: Annotated[str, Field(description="Template id from list_templates (built-in or custom).")] = "bold",
        voice: Annotated[str | None, Field(description="Voice id from list_voices.")] = None,
        speed: Annotated[float | None, Field(ge=0.7, le=1.3, description="Narration speed multiplier.")] = None,
        visuals: Annotated[Literal["ai", "stock"] | None, Field(description="Visual source: 'ai' or 'stock'.")] = None,
        preset_id: Annotated[str | None, Field(description="Preset UUID from list_presets to fill defaults.")] = None,
        brand_kit_id: Annotated[str | None, Field(description="Brand kit UUID from list_presets.")] = None,
        transition: Annotated[str | None, Field(description="Transition id from list_transitions.")] = None,
        effects: Annotated[bool | None, Field(description="Enable template effects pack (default true).")] = None,
        music: Annotated[str | None, Field(description="Music track id or 'none' to disable music bed.")] = None,
        caption_style: Annotated[str | None, Field(description="Caption style id from list_caption_styles.")] = None,
        caption_font: Annotated[str | None, Field(description="Caption font UUID from list_caption_fonts.")] = None,
        caption_emoji: Annotated[
            bool | None, Field(description="Show keyword emojis (requires caption_style).")
        ] = None,
        visual_style: Annotated[
            str | None,
            Field(
                min_length=2,
                max_length=64,
                description="Visual style preset slug or custom style UUID.",
            ),
        ] = None,
        quality_tier: Annotated[
            Literal["standard", "high", "ultra"] | None,
            Field(description="fal.ai model quality tier: 'standard', 'high', or 'ultra'."),
        ] = None,
    ) -> dict:
        """Queue a batch of videos across topics with presets, custom templates, visual styles, and quality tiers."""
        pid = _validate_uuid(preset_id, "preset_id") if preset_id is not None else None
        bkid = _validate_uuid(brand_kit_id, "brand_kit_id") if brand_kit_id is not None else None
        cfid = _validate_uuid(caption_font, "caption_font") if caption_font is not None else None
        if any(x is not None for x in (pid, bkid, transition, effects, music, caption_style, cfid, caption_emoji)):
            tpl_arg = None if ((pid or bkid) and template == "bold") else template
            return make_client().create_batch_with_preset(
                name,
                topics,
                preset_id=pid,
                brand_kit_id=bkid,
                template=tpl_arg,
                voice=voice,
                speed=speed,
                visuals=visuals,
                transition=transition,
                effects=effects,
                music=music,
                caption_style=caption_style,
                caption_font=cfid,
                caption_emoji=caption_emoji,
                visual_style=visual_style,
                quality_tier=quality_tier,
            )
        return make_client().create_batch(
            name,
            topics,
            template=template,
            voice=voice,
            speed=speed,
            visuals=visuals,
            visual_style=visual_style,
            quality_tier=quality_tier,
        )

    @server.tool()
    def get_batch(batch_id: Annotated[str, Field(description="Batch UUID from create_batch.")]) -> dict:
        """Read a batch campaign and the status of every job in it."""
        return make_client().batch(_validate_uuid(batch_id, "batch_id"))

    @server.tool()
    def create_experiment(
        topic: Annotated[str, Field(min_length=3, max_length=500, description="Topic shared by all variants.")],
        templates: Annotated[
            list[str], Field(min_length=2, max_length=4, description="2-4 template ids to compare as variants A-D.")
        ],
    ) -> dict:
        """Create an A/B experiment rendering one topic across 2-4 templates (variants A-D)."""
        return make_client().create_experiment(topic, templates)

    @server.tool()
    def get_experiment(experiment_id: Annotated[str, Field(description="Experiment UUID.")]) -> dict:
        """Read an A/B experiment's variants, job statuses, and statistical comparison results."""
        return make_client().experiment(_validate_uuid(experiment_id, "experiment_id"))

    @server.tool()
    def record_experiment_observation(
        experiment_id: Annotated[str, Field(description="Experiment UUID.")],
        variant: Annotated[Literal["A", "B", "C", "D"], Field(description="Variant key ('A', 'B', 'C', or 'D').")],
        impressions: Annotated[int, Field(ge=0, description="Total impressions.")],
        views: Annotated[int, Field(ge=0, description="Total views (must be <= impressions).")],
        watch_seconds: Annotated[float, Field(ge=0, description="Total watch time in seconds.")],
        likes: Annotated[int, Field(ge=0, description="Total likes.")],
    ) -> dict:
        """Record performance metrics for one variant of an A/B experiment and return updated results."""
        return make_client().record_observation(
            _validate_uuid(experiment_id, "experiment_id"),
            variant=variant,
            impressions=impressions,
            views=views,
            watch_seconds=watch_seconds,
            likes=likes,
        )

    @server.tool()
    def get_recommendation(
        half_life_days: Annotated[
            float, Field(gt=0, le=365, description="Recency decay half-life in days (default 30).")
        ] = 30.0,
    ) -> dict:
        """Recommend a default template based on this account's significant A/B experiments."""
        return make_client().recommendation(half_life_days=half_life_days)

    # ---------- drafts (review & edit script before rendering) ----------

    @server.tool()
    def create_draft(
        topic: Annotated[str, Field(min_length=3, max_length=500, description="Video topic (3-500 chars).")],
        script: Annotated[
            str | None,
            Field(max_length=5000, description="Optional custom script markup; omit to have the server write one."),
        ] = None,
        style: Annotated[
            Literal["listicle", "story", "how-to", "news", "motivational"] | None,
            Field(description="Writing style when the server generates the script (omit when providing `script`)."),
        ] = None,
    ) -> dict:
        """Create an editable script draft without charging render quota.

        Edit with update_draft and render with render_draft."""
        return make_client().create_draft(topic, script=script, style=style)

    @server.tool()
    def list_drafts(
        limit: Annotated[int, Field(ge=1, le=100, description="Max drafts to return (1-100).")] = 50,
    ) -> list:
        """List saved script drafts for this account, newest first."""
        return make_client().drafts(limit=limit)

    @server.tool()
    def get_draft(draft_id: Annotated[str, Field(description="Draft UUID.")]) -> dict:
        """Read one script draft's title, script markup, style, provider, and linked job_id."""
        return make_client().draft(_validate_uuid(draft_id, "draft_id"))

    @server.tool()
    def update_draft(
        draft_id: Annotated[str, Field(description="Draft UUID.")],
        title: Annotated[str | None, Field(min_length=3, max_length=500, description="New draft title.")] = None,
        script: Annotated[str | None, Field(max_length=5000, description="New script markup.")] = None,
    ) -> dict:
        """Update a draft's title and/or script before rendering (give at least one)."""
        return make_client().update_draft(_validate_uuid(draft_id, "draft_id"), title=title, script=script)

    @server.tool()
    def delete_draft(draft_id: Annotated[str, Field(description="Draft UUID to delete.")]) -> dict:
        """Delete a script draft. Any video job already rendered from it is kept."""
        did = _validate_uuid(draft_id, "draft_id")
        make_client().delete_draft(did)
        return {"deleted": True, "draft_id": did}

    @server.tool()
    def render_draft(
        draft_id: Annotated[str, Field(description="Draft UUID to render.")],
        template: Annotated[str | None, Field(description="Template id from list_templates.")] = None,
        transition: Annotated[str | None, Field(description="Transition id from list_transitions.")] = None,
        effects: Annotated[bool | None, Field(description="Enable template effects pack.")] = None,
        voice: Annotated[str | None, Field(description="Voice id from list_voices.")] = None,
        speed: Annotated[float | None, Field(ge=0.7, le=1.3, description="Narration speed (0.7-1.3).")] = None,
        visuals: Annotated[Literal["ai", "stock"] | None, Field(description="Visual source: 'ai' or 'stock'.")] = None,
        visual_style: Annotated[
            str | None,
            Field(
                min_length=2,
                max_length=64,
                description="Visual style preset slug or custom style UUID.",
            ),
        ] = None,
        quality_tier: Annotated[
            Literal["standard", "high", "ultra"] | None,
            Field(description="fal.ai model quality tier: 'standard', 'high', or 'ultra'."),
        ] = None,
        caption_style: Annotated[str | None, Field(description="Caption style id from list_caption_styles.")] = None,
        caption_font: Annotated[str | None, Field(description="Caption font UUID from list_caption_fonts.")] = None,
        caption_emoji: Annotated[
            bool | None, Field(description="Show keyword emojis (requires caption_style).")
        ] = None,
    ) -> dict:
        """Render a saved draft into a video job (202). Charges render quota; poll with job_status or wait_for_job."""
        return make_client().render_draft(
            _validate_uuid(draft_id, "draft_id"),
            template=template,
            transition=transition,
            effects=effects,
            voice=voice,
            speed=speed,
            visuals=visuals,
            visual_style=visual_style,
            quality_tier=quality_tier,
            caption_style=caption_style,
            caption_font=caption_font,
            caption_emoji=caption_emoji,
        )

    # ---------- uploads & captioning ----------

    @server.tool()
    def upload_file(
        file_path: Annotated[
            str,
            Field(description="Local path to a video, audio voiceover (.wav/.mp3/.m4a/.flac), or image file."),
        ],
    ) -> dict:
        """Upload a local file via the resumable chunked upload API and complete verification.

        Use the returned upload `id` with create_caption_job (for videos), create_job `voiceover_upload_id` (for audio),
        or create_project (for Studio word-based editing)."""
        return make_client().upload(_existing_file(file_path))

    @server.tool()
    def list_uploads(
        limit: Annotated[int, Field(ge=1, le=100, description="Max uploads to return (1-100).")] = 20,
    ) -> list:
        """List this account's non-deleted uploads, newest first."""
        return make_client().uploads(limit=limit)

    @server.tool()
    def get_upload(upload_id: Annotated[str, Field(description="Upload UUID.")]) -> dict:
        """Inspect one upload's status, byte progress, media kind, duration, dimensions and SHA-256."""
        return make_client().get_upload(_validate_uuid(upload_id, "upload_id"))

    @server.tool()
    def delete_upload(upload_id: Annotated[str, Field(description="Upload UUID to delete.")]) -> dict:
        """Delete an uploaded file (refused while a queued or running job uses it)."""
        return make_client().delete_upload(_validate_uuid(upload_id, "upload_id"))

    @server.tool()
    def create_caption_job(
        upload_id: Annotated[str, Field(description="Ready video upload UUID from upload_file or list_uploads.")],
        style: Annotated[
            str | None, Field(description="Caption style id from list_caption_styles (default 'pop').")
        ] = None,
        remove_silences: Annotated[bool | None, Field(description="Cut pauses and dead air (default true).")] = None,
        silence_threshold_ms: Annotated[
            int | None, Field(ge=200, le=3000, description="Pause threshold in ms (200-3000).")
        ] = None,
        silence_pace: Annotated[
            Literal["natural", "fast", "extra_fast"] | None,
            Field(description="Preset silence cut pace; overrides silence_threshold_ms."),
        ] = None,
        remove_fillers: Annotated[bool | None, Field(description="Cut filler words and false starts.")] = None,
        zoom: Annotated[bool | None, Field(description="Punch-in zoom on jump cuts and emphasis words.")] = None,
        hook_title: Annotated[bool | None, Field(description="Show an opening hook title card.")] = None,
        hook_text: Annotated[str | None, Field(max_length=80, description="Custom hook title (<= 80 chars).")] = None,
        language: Annotated[
            str | None, Field(description="ISO 639-1 speech language code; omit to auto-detect.")
        ] = None,
        broll_frequency: Annotated[
            int | None, Field(ge=0, le=100, description="Auto B-roll coverage percentage (0-100).")
        ] = None,
        broll_layout: Annotated[
            str | None,
            Field(
                description=(
                    "Default B-roll layout: cover/full, split/split_50_50/split-50, "
                    "split-35, pip/pip-br, pip-tr, or rounded."
                )
            ),
        ] = None,
        broll_layout_cycle: Annotated[
            list[str] | None,
            Field(max_length=20, description="Optional per-insert layout cycle across auto-planned B-roll slots."),
        ] = None,
        broll_manual: Annotated[
            list[dict] | None,
            Field(
                max_length=50,
                description=(
                    "Optional manual B-roll cutaway objects ({start_ms, end_ms, query, layout, asset_upload_id})."
                ),
            ),
        ] = None,
    ) -> dict:
        """Queue a captioning and auto-cut job for a ready uploaded video."""
        raw = {
            "style": style,
            "remove_silences": remove_silences,
            "silence_threshold_ms": silence_threshold_ms,
            "silence_pace": silence_pace,
            "remove_fillers": remove_fillers,
            "zoom": zoom,
            "hook_title": hook_title,
            "hook_text": hook_text,
            "language": language,
            "broll_frequency": broll_frequency,
            "broll_layout": broll_layout,
            "broll_layout_cycle": broll_layout_cycle,
            "broll_manual": broll_manual,
        }
        options = {k: v for k, v in raw.items() if v is not None} or None
        return make_client().create_caption_job(upload_id, options=options)

    # ---------- creative library, renders & batches ----------

    @server.tool()
    def list_creative_elements(
        library_id: Identifier | None = None,
        offset: Annotated[int, Field(ge=0, le=MAX_REVISIONS_PER_TENANT)] = 0,
        limit: Annotated[int, Field(ge=1, le=50)] = 25,
    ) -> list[ElementCatalogEntry]:
        """Find saved design revisions in the creative library."""
        rows = make_client().creative_elements(library_id, offset=offset, limit=limit)
        return [ElementCatalogEntry.model_validate(row) for row in rows]

    @server.tool()
    def get_creative_element(library_id: Identifier, design_id: Identifier, revision: Revision) -> ElementCatalogEntry:
        """Read one pinned design revision and its variable types."""
        lid = _validate_identifier(library_id, "library_id")
        did = _validate_identifier(design_id, "design_id")
        row = ElementManifest.model_validate(make_client().creative_element(lid, did, revision))
        return ElementCatalogEntry.model_validate(summarize_element(row).model_dump())

    @server.tool()
    def save_creative_element(
        manifest: Annotated[ElementManifest, Field(description="Immutable ElementManifest revision to publish.")],
    ) -> dict:
        """Publish an immutable design revision to the creative library (idempotent for identical content)."""
        return make_client().save_creative_element(manifest.model_dump(mode="json"))

    @server.tool()
    def resolve_creative_element(
        library_id: Identifier,
        design_id: Identifier,
        revision: Revision,
        sha256: Annotated[
            str, Field(min_length=64, max_length=64, description="Expected SHA-256 digest of the pinned revision.")
        ],
        values: Annotated[
            DesignValues | None,
            Field(description="Optional DesignValues overrides (e.g. {'overrides': [{'kind': 'text', ...}]})."),
        ] = None,
    ) -> dict:
        """Resolve a saved creative element revision with optional variable overrides and verify pinned assets."""
        lid = _validate_identifier(library_id, "library_id")
        did = _validate_identifier(design_id, "design_id")
        return make_client().resolve_creative_element(
            lid,
            did,
            revision,
            sha256,
            values=values.model_dump(mode="json") if values is not None else None,
        )

    @server.tool()
    def estimate_creative_render(request: RenderRequest) -> dict:
        """Validate saved render inputs and report the output size, duration and quota time."""
        return make_client().estimate_creative_render(request.model_dump(mode="json"))

    @server.tool()
    def submit_creative_render(
        request: RenderRequest,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")],
    ) -> dict:
        """Queue a PNG, JPEG or MP4 from a saved design revision. Uses workspace quota. Poll the returned job ID."""
        return make_client().submit_creative_render(request.model_dump(mode="json"), idempotency_key=idempotency_key)

    @server.tool()
    def submit_creative_batch(
        request: BatchInput, idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")]
    ) -> dict:
        """Queue one render per valid data row. Uses quota for each accepted row. Retry with the same key."""
        return make_client().submit_creative_batch(request.model_dump(mode="json"), idempotency_key=idempotency_key)

    @server.tool()
    def list_creative_batches(limit: Annotated[int, Field(ge=1, le=100)] = 20, before: str | None = None) -> list:
        """List saved batch receipts. Pass a creation timestamp to read older batches."""
        return make_client().creative_batches(limit=limit, before=before)

    @server.tool()
    def get_creative_batch(batch_id: UUID) -> dict:
        """Read the row statuses and job IDs for a creative render batch."""
        return make_client().creative_batch(_validate_uuid(batch_id, "batch_id"))

    @server.tool()
    def cancel_creative_batch(batch_id: UUID) -> dict:
        """Cancel unfinished jobs in a creative render batch. Finished jobs keep their files."""
        return make_client().cancel_creative_batch(_validate_uuid(batch_id, "batch_id"))

    # ---------- presets & brand kits ----------

    @server.tool()
    def list_presets(kind: Literal["preset", "brand_kit"] | None = None) -> list:
        """Saved presets (production settings) and brand kits (a client's caption look). `kind` is "preset" or
        "brand_kit". Pass an id to create_job as preset_id or brand_kit_id."""
        return make_client().presets(kind)

    @server.tool()
    def get_preset(preset_id: Annotated[str, Field(description="Preset or brand kit UUID.")]) -> dict:
        """Read one saved preset or brand kit by id."""
        return make_client().preset(_validate_uuid(preset_id, "preset_id"))

    @server.tool()
    def create_preset(kind: Literal["preset", "brand_kit"], name: str, config: dict) -> dict:
        """Save a preset (config keys: template, voice, speed, visuals, transition, effects, caption_style,
        caption_font, caption_emoji) or a brand_kit (caption_style, caption_font, caption_emoji, colors
        {primary, accent}, logo_url). Names are unique per kind."""
        return make_client().create_preset(kind, name, config)

    @server.tool()
    def update_preset(
        preset_id: Annotated[str, Field(description="Preset or brand kit UUID.")],
        name: Annotated[str | None, Field(min_length=1, max_length=100, description="New unique name.")] = None,
        config: Annotated[dict | None, Field(description="Replacement config object.")] = None,
    ) -> dict:
        """Rename a preset/brand kit or replace its config."""
        return make_client().update_preset(_validate_uuid(preset_id, "preset_id"), name=name, config=config)

    @server.tool()
    def delete_preset(preset_id: Annotated[str, Field(description="Preset or brand kit UUID.")]) -> dict:
        """Delete a preset or brand kit. Jobs already made from it keep their values."""
        return make_client().delete_preset(_validate_uuid(preset_id, "preset_id"))

    @server.tool()
    def save_preset_from_job(
        job_id: Annotated[str, Field(description="Source topic video job UUID.")],
        name: Annotated[str, Field(min_length=1, max_length=100, description="Unique preset name.")],
        overrides: Annotated[dict | None, Field(description="Optional PresetConfig field overrides.")] = None,
    ) -> dict:
        """Save a tenant-owned video job's settings (template, captions, voice, music, effects) as a named preset."""
        return make_client().save_preset_from_job(_validate_uuid(job_id, "job_id"), name, overrides=overrides)

    # ---------- catalog, options, fonts, assets, account & webhooks ----------

    @server.tool()
    def get_account() -> dict:
        """Current tenant, plan limits (monthly render seconds, concurrency, upload caps) and billing period usage."""
        return make_client().account()

    @server.tool()
    def get_analytics(
        days: Annotated[int, Field(ge=1, le=365, description="Trailing window in days (1-365).")] = 30,
    ) -> dict:
        """Aggregate video production metrics over the trailing `days` window."""
        return make_client().analytics(days=days)

    @server.tool()
    def list_templates() -> list:
        """Built-in video templates plus this tenant's custom templates, each with preview frame metadata."""
        return make_client().templates()

    @server.tool()
    def get_template(
        template_id: Annotated[
            str, Field(min_length=1, max_length=96, description="Built-in or custom template slug.")
        ],
    ) -> dict:
        """Read one built-in or tenant custom template with preview metadata."""
        if not _SLUG_ID_RE.fullmatch(template_id):
            raise ValueError("invalid template_id: expected lowercase slug identifier")
        return make_client().template(template_id)

    @server.tool()
    def create_custom_template(
        template_id: Annotated[
            str,
            Field(min_length=1, max_length=96, description="Unique lowercase slug id (cannot collide with built-ins)."),
        ],
        name: Annotated[str, Field(min_length=1, max_length=64, description="Display name.")],
        description: Annotated[str, Field(min_length=1, max_length=280, description="Template description.")],
        caption_style: Annotated[dict | None, Field(description="Optional CaptionStyle overrides.")] = None,
        motion_pattern: Annotated[list[str] | None, Field(description="Motion pattern list (1-4 entries).")] = None,
        words_per_caption: Annotated[int | None, Field(ge=2, le=6, description="Words per caption cue (2-6).")] = None,
        tts_words_per_minute: Annotated[
            int | None, Field(ge=130, le=200, description="Narration pacing WPM (130-200).")
        ] = None,
        tail_ms: Annotated[
            int | None, Field(ge=300, le=1500, description="Closing hold per caption in ms (300-1500).")
        ] = None,
        transition: Annotated[
            str | None, Field(description="Plain xfade transition name (e.g. 'fade', 'wipeleft').")
        ] = None,
        voice: Annotated[str | None, Field(description="Optional Kokoro voice id (e.g. 'af_heart').")] = None,
        effects: Annotated[dict | None, Field(description="Optional EffectsSpec object.")] = None,
    ) -> dict:
        """Create a tenant-owned custom video template and generate its deterministic PNG preview frame."""
        if not _SLUG_ID_RE.fullmatch(template_id):
            raise ValueError("invalid template_id: expected lowercase slug identifier")
        payload: dict[str, Any] = {"id": template_id, "name": name, "description": description}
        for key, value in (
            ("caption_style", caption_style),
            ("motion_pattern", motion_pattern),
            ("words_per_caption", words_per_caption),
            ("tts_words_per_minute", tts_words_per_minute),
            ("tail_ms", tail_ms),
            ("transition", transition),
            ("voice", voice),
            ("effects", effects),
        ):
            if value is not None:
                payload[key] = value
        return make_client().create_template(payload)

    @server.tool()
    def update_custom_template(
        template_id: Annotated[str, Field(min_length=1, max_length=96, description="Tenant custom template slug id.")],
        updates: Annotated[dict, Field(description="Partial template fields to update.")],
    ) -> dict:
        """Update a tenant-owned custom video template and regenerate its preview PNG."""
        if not _SLUG_ID_RE.fullmatch(template_id):
            raise ValueError("invalid template_id: expected lowercase slug identifier")
        return make_client().update_template(template_id, updates)

    @server.tool()
    def delete_custom_template(
        template_id: Annotated[str, Field(min_length=1, max_length=96, description="Tenant custom template slug id.")],
    ) -> dict:
        """Delete a tenant-owned custom video template and its preview PNG."""
        if not _SLUG_ID_RE.fullmatch(template_id):
            raise ValueError("invalid template_id: expected lowercase slug identifier")
        return make_client().delete_template(template_id)

    @server.tool()
    def download_template_preview(
        template_id: Annotated[
            str, Field(min_length=1, max_length=96, description="Built-in or custom template slug.")
        ],
        dest_dir: Annotated[str, Field(description="Local directory path to save the preview PNG into.")],
    ) -> dict:
        """Download a template's verified PNG preview frame into `dest_dir`."""
        if not _SLUG_ID_RE.fullmatch(template_id):
            raise ValueError("invalid template_id: expected lowercase slug identifier")
        dest = _safe_download_target(Path(dest_dir), f"template-{template_id}.png")
        saved = make_client().template_preview(template_id, dest)
        return {"template_id": template_id, "path": str(saved), "size_bytes": saved.stat().st_size}

    @server.tool()
    def list_voices() -> list:
        """The narrator voices this account can use."""
        return make_client().voices()

    @server.tool()
    def list_visuals() -> dict:
        """Per-job visual options ('ai' and 'stock'), server default, availability and cost notes."""
        return make_client().visuals()

    @server.tool()
    def list_visual_styles(
        origin: Annotated[
            Literal["builtin", "tenant"] | None,
            Field(description="Filter visual styles by origin ('builtin' or 'tenant')."),
        ] = None,
    ) -> dict:
        """List built-in and custom visual styles plus fal.ai quality tiers, models, caps, and plan eligibility."""
        return make_client().visual_styles(origin=origin)

    @server.tool()
    def get_visual_style(
        style_id: Annotated[str, Field(min_length=2, max_length=64, description="Built-in slug or custom style UUID.")],
    ) -> dict:
        """Inspect one built-in or tenant-owned visual style preset."""
        return make_client().visual_style(style_id)

    @server.tool()
    def create_visual_style(
        slug: Annotated[
            str, Field(min_length=2, max_length=64, description="Unique lowercase slug (e.g. 'studio-noir').")
        ],
        name: Annotated[str, Field(min_length=1, max_length=100, description="Display name for the visual style.")],
        prompt_suffix: Annotated[
            str, Field(min_length=3, max_length=500, description="Prompt style directives appended to fal.ai prompts.")
        ],
        description: Annotated[str, Field(max_length=500, description="Optional short description.")] = "",
        negative_prompt: Annotated[
            str | None, Field(max_length=500, description="Optional negative prompt tokens for fal.ai.")
        ] = None,
        default_quality_tier: Annotated[
            Literal["standard", "high", "ultra"] | None,
            Field(description="Optional default fal.ai quality tier when this style is used."),
        ] = None,
    ) -> dict:
        """Create a tenant-owned custom visual style preset mapped to fal.ai prompts."""
        return make_client().create_visual_style(
            slug=slug,
            name=name,
            prompt_suffix=prompt_suffix,
            description=description,
            negative_prompt=negative_prompt,
            default_quality_tier=default_quality_tier,
        )

    @server.tool()
    def update_visual_style(
        style_id: Annotated[str, Field(min_length=2, max_length=64, description="Custom visual style UUID or slug.")],
        name: Annotated[str | None, Field(min_length=1, max_length=100, description="New display name.")] = None,
        description: Annotated[str | None, Field(max_length=500, description="New description.")] = None,
        prompt_suffix: Annotated[
            str | None, Field(min_length=3, max_length=500, description="New fal.ai prompt directives.")
        ] = None,
        negative_prompt: Annotated[str | None, Field(max_length=500, description="New negative prompt tokens.")] = None,
        default_quality_tier: Annotated[
            Literal["standard", "high", "ultra"] | None,
            Field(description="New default fal.ai quality tier."),
        ] = None,
    ) -> dict:
        """Update a tenant-owned custom visual style preset (provide at least one field)."""
        fields = {
            k: v
            for k, v in (
                ("name", name),
                ("description", description),
                ("prompt_suffix", prompt_suffix),
                ("negative_prompt", negative_prompt),
                ("default_quality_tier", default_quality_tier),
            )
            if v is not None
        }
        return make_client().update_visual_style(style_id, **fields)

    @server.tool()
    def delete_visual_style(
        style_id: Annotated[str, Field(min_length=2, max_length=64, description="Custom visual style UUID or slug.")],
    ) -> dict:
        """Delete a tenant-owned custom visual style preset. Existing jobs keep their copied style prompt."""
        return make_client().delete_visual_style(style_id)

    @server.tool()
    def list_transitions() -> list:
        """Scene transition ids accepted by create_job and render_draft."""
        return make_client().transitions()

    @server.tool()
    def list_caption_styles() -> list:
        """Named animated caption styles accepted by create_job, create_caption_job, render_draft and studio render."""
        return make_client().caption_styles()

    @server.tool()
    def list_caption_fonts() -> list:
        """Custom TTF/OTF caption fonts uploaded for this account."""
        return make_client().caption_fonts()

    @server.tool()
    def get_caption_font(font_id: Annotated[str, Field(description="Caption font UUID.")]) -> dict:
        """Read metadata for one uploaded caption font."""
        return make_client().get_font(_validate_uuid(font_id, "font_id"))

    @server.tool()
    def upload_caption_font(
        file_path: Annotated[str, Field(description="Local path to a .ttf or .otf font file.")],
        license_attestation: Annotated[
            str,
            Field(
                min_length=10,
                max_length=1000,
                description="License statement confirming rights to use the font (e.g. 'SIL Open Font License 1.1').",
            ),
        ],
        name: Annotated[str, Field(max_length=100, description="Optional display name for the font.")] = "",
    ) -> dict:
        """Upload a local TTF or OTF font for burned-in captions."""
        return make_client().upload_caption_font(_existing_file(file_path), license_attestation, name=name)

    @server.tool()
    def delete_caption_font(font_id: Annotated[str, Field(description="Caption font UUID.")]) -> dict:
        """Delete an uploaded caption font. Finished videos retain their copied font."""
        return make_client().delete_caption_font(_validate_uuid(font_id, "font_id"))

    @server.tool()
    def list_catalog_models() -> list:
        """Catalog of AI video models and engines with strengths and whether each is wired on this server."""
        return make_client().catalog_models()

    @server.tool()
    def list_catalog_types() -> list:
        """Catalog of video style types with descriptions and built-in template mappings."""
        return make_client().catalog_types()

    @server.tool()
    def get_catalog_type(
        type_id: Annotated[str, Field(description="Video style type id from list_catalog_types.")],
    ) -> dict:
        """Read one video style type with templates, reference clips, and related clips."""
        return make_client().catalog_type(_validate_slug_id(type_id, "type_id"))

    @server.tool()
    def make_like_style(
        type_id: Annotated[str, Field(description="Video style type id from list_catalog_types.")],
        topic: Annotated[
            str | None, Field(max_length=500, description="Optional subject for the generated prompt.")
        ] = None,
    ) -> dict:
        """Build a ready-to-send prompt and default template id for a new video matching a catalog style type."""
        return make_client().make_like(_validate_slug_id(type_id, "type_id"), topic=topic)

    @server.tool()
    def get_webhook_secret_state() -> dict:
        """Check whether a webhook signing secret is configured for this account (never reveals the secret)."""
        return make_client().webhook_secret()

    @server.tool()
    def get_job_webhook(job_id: Annotated[str, Field(description="Job UUID.")]) -> dict:
        """Inspect webhook delivery state, attempts and last status code for a job."""
        return make_client().job_webhook(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def suggest_clips(
        srt: str | None = None,
        segments: list[dict] | None = None,
        min_seconds: int = 20,
        max_seconds: int = 60,
        count: int = 5,
    ) -> dict:
        """Best short-clip windows of a long video's transcript (Magic Clips).

        Send the transcript as `srt` text or as `segments` ([{start_ms, end_ms, text}]), not both. Lengths are 15-300
        seconds. Each clip has start_ms, end_ms, a `title` and a `virality` score (0-100: total, shareability,
        hook_strength, story_quality, emotional_impact). Costs nothing; no video is made."""
        return make_client().suggest_clips(
            srt=srt, segments=segments, min_seconds=min_seconds, max_seconds=max_seconds, count=count
        )

    @server.tool()
    def create_magic_clips(
        upload_id: Annotated[str, Field(description="Ready uploaded long video UUID.")],
        count: Annotated[int, Field(description="Number of vertical captioned Shorts to produce (1-20).")] = 5,
        min_seconds: Annotated[int, Field(description="Minimum clip duration in seconds (15-300).")] = 15,
        max_seconds: Annotated[int, Field(description="Maximum clip duration in seconds (15-300).")] = 60,
        srt: Annotated[str | None, Field(description="Optional SRT transcript text.")] = None,
        segments: Annotated[
            list[dict] | None, Field(description="Optional list of {start_ms, end_ms, text} transcript segments.")
        ] = None,
        caption_style: Annotated[str | None, Field(description="Optional caption style ID.")] = None,
        language: Annotated[str | None, Field(description="Optional ISO 639-1 language code.")] = None,
        name: Annotated[str | None, Field(description="Optional batch display name.")] = None,
    ) -> dict:
        """Turn an uploaded long video into N child jobs, one vertical captioned 1080x1920 Short each (POST /v1/clips).

        Quota counts render seconds of the produced clips; long sources over the plan cap (e.g. 60-min on free)
        are rejected with 429. Each child clip carries its score, virality breakdown, and reasons from clips.py."""
        return make_client().create_magic_clips(
            _validate_uuid(upload_id, "upload_id"),
            count=count,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            srt=srt,
            segments=segments,
            caption_style=caption_style,
            language=language,
            name=name,
        )

    @server.tool()
    def list_magic_clips(
        upload_id: Annotated[str | None, Field(description="Optional parent upload UUID filter.")] = None,
        batch_id: Annotated[str | None, Field(description="Optional Magic Clips batch UUID filter.")] = None,
        limit: Annotated[int, Field(description="Maximum clips to return (1-200).")] = 50,
    ) -> dict:
        """List Magic Clips child Short jobs sorted strictly by score descending (GET /v1/clips)."""
        return make_client().list_magic_clips(
            upload_id=_validate_uuid(upload_id, "upload_id") if upload_id is not None else None,
            batch_id=_validate_uuid(batch_id, "batch_id") if batch_id is not None else None,
            limit=limit,
        )

    @server.tool()
    def get_magic_clips_batch(
        batch_id: Annotated[str, Field(description="Magic Clips batch UUID.")],
    ) -> dict:
        """Inspect one Magic Clips batch and its child Short jobs sorted by score descending (GET /v1/clips/{id})."""
        return make_client().get_magic_clips_batch(_validate_uuid(batch_id, "batch_id"))

    @server.tool()
    def list_assets() -> list:
        """The B-roll clips in this account's library (name, size, tags, license, author). Captioned videos match a
        clip's tags to the narration and use it before any stock footage."""
        return make_client().assets()

    @server.tool()
    def upload_asset(path: str, tags: str = "", license: str = "", author: str = "") -> dict:
        """Add a local video file (.mp4, .mov, .webm, .mkv) to the B-roll library. `tags` is comma-separated; the words
        in the file name count as tags too. `license` and `author` appear in the video's credits."""
        return make_client().upload_asset(Path(path), tags, license, author)

    @server.tool()
    def delete_asset(name: str) -> dict:
        """Remove a clip from the B-roll library by the name list_assets shows."""
        return make_client().delete_asset(_validate_asset_name(name, "name"))

    # ---------- studio: media, transcripts, word edits, compositions, workflow & output ----------

    @server.tool()
    def upload_media(file_path: str, name: str | None = None, folder: str = "/") -> dict:
        """Send a video (mp4, mov, mkv, webm) or audio (wav, mp3, m4a) file from this computer and get its project.
        For files over 512 MB use upload_file (resumable), then create_project."""
        return make_client().upload_media(_existing_file(file_path), name, folder)

    @server.tool()
    def import_media_from_url(
        url: str, filename: str | None = None, name: str | None = None, folder: str = "/"
    ) -> dict:
        """Have the server fetch a media file from a public https link. Returns a job; its result has project_id.
        Give `filename` (with extension) when the link has none. Links to private networks are refused."""
        body = {"url": url, "folder": folder, **{k: v for k, v in {"filename": filename, "name": name}.items() if v}}
        return api("POST", "/v1/studio/media/import", body)

    @server.tool()
    def create_project(
        upload_id: str | None = None, job_id: str | None = None, name: str | None = None, folder: str = "/"
    ) -> dict:
        """Make an editable project from a ready upload (after upload_file) or from a finished video job."""
        body = {
            k: v for k, v in {"upload_id": upload_id, "job_id": job_id, "name": name, "folder": folder}.items() if v
        }
        return api("POST", "/v1/studio/projects", body)

    @server.tool()
    def list_projects(
        folder: str | None = None, recursive: bool = False, query: str | None = None, limit: int = 20
    ) -> list:
        """Projects, newest first. `query` matches words in a name or a transcript; `folder` like /interviews."""
        params = {k: v for k, v in {"folder": folder, "q": query, "limit": limit}.items() if v is not None}
        return api("GET", "/v1/studio/projects", params={**params, "recursive": str(recursive).lower()})

    @server.tool()
    def list_folders() -> list:
        """The folders that hold projects, with how many each holds."""
        return api("GET", "/v1/studio/folders")

    @server.tool()
    def get_project(project_id: str) -> dict:
        """One project: status (needs_transcript or ready), length, edited length, word count, edits in force."""
        return api("GET", project(project_id))

    @server.tool()
    def update_project(project_id: str, name: str | None = None, folder: str | None = None) -> dict:
        """Rename a project or move it to another folder."""
        return api("PATCH", project(project_id), {k: v for k, v in {"name": name, "folder": folder}.items() if v})

    @server.tool()
    def delete_project(project_id: str) -> dict:
        """Delete a project with its transcript and edit history. The media itself stays."""
        return api("DELETE", project(project_id))

    @server.tool()
    def get_project_source(
        project_id: Annotated[str, Field(description="Studio project UUID.")],
        asset_id: Annotated[str, Field(description="Source upload asset UUID attached to the project.")],
    ) -> dict:
        """Read metadata for one source asset belonging to a Studio project."""
        return api("GET", project(project_id, "sources", _validate_uuid(asset_id, "asset_id")))

    @server.tool()
    def get_project_markers(project_id: Annotated[str, Field(description="Studio project UUID.")]) -> dict:
        """Read a project's editorial point markers and their current revision hash."""
        return api("GET", project(project_id, "markers"))

    @server.tool()
    def set_project_markers(
        project_id: Annotated[str, Field(description="Studio project UUID.")],
        expected_revision: Annotated[
            str,
            Field(min_length=64, max_length=64, description="Current 64-hex revision hash from get_project_markers."),
        ],
        markers: Annotated[
            list[dict],
            Field(description="Full replacement marker list: [{'id': '<uuid>', 'source_ms': 1000, 'label': 'Intro'}]."),
        ],
    ) -> dict:
        """Replace a project's editorial markers atomically using optimistic locking (`expected_revision`)."""
        return api("PUT", project(project_id, "markers"), {"expected_revision": expected_revision, "markers": markers})

    @server.tool()
    def compose_project_sources(
        project_id: Annotated[str, Field(description="Source Studio project UUID.")],
        name: Annotated[str, Field(min_length=1, max_length=200, description="Name for the composed output project.")],
        graph: Annotated[
            dict,
            Field(
                description="CompositionPlan object: {'width': 1080, 'height': 1920, 'clips': [{'asset_id': '...'}]}."
            ),
        ],
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Optional idempotency key for safe retries.")
        ] = None,
    ) -> dict:
        """Create a new editable Studio project composed from ordered source assets of an existing project (202)."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return api("POST", project(project_id, "compositions"), {"name": name, "graph": graph}, headers=headers)

    @server.tool()
    def render_named_composition(
        project_id: Annotated[str, Field(description="Studio project UUID.")],
        composition_id: Annotated[str, Field(description="Saved named composition UUID.")],
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Optional idempotency key for safe retries.")
        ] = None,
    ) -> dict:
        """Queue a render job for a saved named composition within a Studio project."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        cid = _validate_uuid(composition_id, "composition_id")
        return api("POST", project(project_id, "compositions", cid, "render"), headers=headers)

    @server.tool()
    def list_studio_audio_effects(
        kind: Annotated[Literal["music", "sfx"] | None, Field(description="Filter by 'music' or 'sfx'.")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Max items to return (1-100).")] = 100,
    ) -> list:
        """List music beds and sound effects available in the server's configured local effects pack."""
        params: dict[str, Any] = {"limit": limit}
        if kind is not None:
            params["kind"] = kind
        return api("GET", "/v1/studio/audio-effects", params=params)

    @server.tool()
    def transcribe(
        project_id: str,
        model: str | None = None,
        language: str | None = None,
        reference_text: Annotated[
            str | None, Field(max_length=50000, description="Optional reference script to align spellings.")
        ] = None,
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Optional idempotency key.")
        ] = None,
    ) -> dict:
        """Transcribe a project with word timings (a job: use wait_for_job). `model` is a size such as tiny, base,
        small or medium (with .en for English only); `language` is a two-letter code, detected if left out."""
        body = {
            k: v
            for k, v in {"model": model, "language": language, "reference_text": reference_text}.items()
            if v is not None
        }
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return api("POST", project(project_id, "transcribe"), body, headers=headers)

    @server.tool()
    def get_transcript(
        project_id: str, format: Literal["json", "txt", "srt", "vtt"] = "json", edited: bool = False
    ) -> str:
        """The transcript. json lists numbered words with times; edit operations use those numbers. `edited` gives the
        words of the current cut, retimed."""
        return make_client().studio_text(
            project(project_id, "transcript"), {"format": format, "edited": str(edited).lower()}
        )

    @server.tool()
    def edit_transcript(project_id: str, ops: list[dict], label: str | None = None) -> dict:
        """Edit the media by editing its words. `ops` is a list of operations, applied in order, naming source word
        numbers (they never shift): {"op":"delete_words","from_word":3,"to_word":9}, {"op":"keep_words",...},
        {"op":"move_words","from_word":10,"to_word":20,"before_word":0},
        {"op":"delete_range","start_ms":0,"end_ms":5000}, {"op":"keep_range",...},
        {"op":"remove_fillers","words":["like"]}, {"op":"remove_silences","min_silence_ms":700,"keep_ms":250},
        {"op":"reset"}. Returns what was cut, put back or moved. Nothing is rendered."""
        return api("POST", project(project_id, "edits"), {"ops": ops, **({"label": label} if label else {})})

    @server.tool()
    def list_edits(project_id: str) -> list:
        """A project's edit history: who made each edit, what it changed, whether it was undone."""
        return api("GET", project(project_id, "edits"))

    @server.tool()
    def undo_edit(project_id: str) -> dict:
        """Take back the latest edit still in force."""
        return api("POST", project(project_id, "edits", "undo"))

    @server.tool()
    def edit_with_instruction(project_id: str, instruction: str, render: bool = False) -> dict:
        """Say what you want in plain words ("tighten the intro", "cut the first minute"). The server's editing agent
        edits the cut and answers with the edits it made and their diff. Needs the agent switched on; it spends from
        the account's agent budget."""
        return api("POST", project(project_id, "instructions"), {"instruction": instruction, "render": render})

    @server.tool()
    def render(
        project_id: str,
        aspect: Literal["source", "9:16"] = "source",
        caption_style: str | None = None,
        normalize: bool = True,
        soundtrack: Annotated[
            dict | None, Field(description="Optional soundtrack config (music id, gain, ducking, sfx cues).")
        ] = None,
        broll: Annotated[
            list[dict] | None, Field(description="Optional list of up to 8 B-roll cutaway placements.")
        ] = None,
        editing_look_sha256: Annotated[
            str | None, Field(description="Approved editing-workflow look artifact SHA-256.")
        ] = None,
        editing_workflow_project_id: Annotated[
            str | None, Field(description="Original workflow project UUID when rendering a cleaned child project.")
        ] = None,
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Optional idempotency key.")
        ] = None,
    ) -> dict:
        """Render the project's current cut (a job). Its files: the video or audio, captions, the edited transcript,
        and the cut as edit.otio, edit.fcpxml and edit.edl for a desktop editor."""
        body: dict[str, Any] = {"aspect": aspect, "normalize": normalize}
        if caption_style:
            body["caption_style"] = caption_style
        if soundtrack is not None:
            body["soundtrack"] = soundtrack
        if broll is not None:
            body["broll"] = broll
        if editing_look_sha256 is not None:
            body["editing_look_sha256"] = editing_look_sha256
        if editing_workflow_project_id is not None:
            body["editing_workflow_project_id"] = editing_workflow_project_id
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return api("POST", project(project_id, "render"), body, headers=headers)

    @server.tool()
    def make_clips(
        project_id: str,
        count: int = 3,
        min_seconds: int = 20,
        max_seconds: int = 60,
        caption_style: str | None = "pop",
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Optional idempotency key.")
        ] = None,
    ) -> dict:
        """Pick the strongest 9:16 highlights from the current cut and render each with captions (a job)."""
        body = {"count": count, "min_seconds": min_seconds, "max_seconds": max_seconds, "caption_style": caption_style}
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return api("POST", project(project_id, "clips"), body, headers=headers)

    @server.tool()
    def clean_audio(project_id: str, denoise: bool = True, eq: bool = True, target_lufs: float = -16.0) -> dict:
        """Denoise, equalise and level the sound (a job). The result is a new project with the same words and cut."""
        return api("POST", project(project_id, "cleanup"), {"denoise": denoise, "eq": eq, "target_lufs": target_lufs})

    @server.tool()
    def revoice_phrase(project_id: str, from_word: int, to_word: int, text: str, voice: str | None = None) -> dict:
        """Say a phrase again: words from_word..to_word become `text`, spoken by a text-to-speech voice (list_voices)
        and spliced in (a job). Needs `voice` unless the project was made from a generated video. New project."""
        return api(
            "POST",
            project(project_id, "revoice"),
            {"from_word": from_word, "to_word": to_word, "text": text, **({"voice": voice} if voice else {})},
        )

    @server.tool()
    def export_timeline(
        project_id: str, format: Literal["otio", "fcpxml", "edl"] = "otio", save_to: str | None = None
    ) -> str:
        """The current cut as a timeline for a desktop editor. Returns the text, or saves it to `save_to`."""
        text = make_client().studio_text(project(project_id, "timeline"), {"format": format})
        if save_to:
            _safe_save_path(save_to).write_text(text, encoding="utf-8")
            return f"saved {len(text)} characters to {save_to}"
        return text

    @server.tool()
    def make_animated_video(
        topic: str,
        format: Literal["short_reflection", "short_reflection_vertical", "long_listicle"] = "short_reflection",
        aspect: Literal["16:9", "9:16"] = "16:9",
        name: str | None = None,
    ) -> dict:
        """Make a whole animated video from a topic (a job, slow and paid by the server's operator). The result has a
        project_id of a new project that is already transcribed. Needs the server to have animation switched on."""
        return api(
            "POST",
            "/v1/studio/animations",
            {"topic": topic, "format": format, "aspect": aspect, **({"name": name} if name else {})},
        )

    @server.tool()
    def start_editing_workflow(
        project_id: Annotated[str, Field(description="Studio project UUID.")],
        brief: Annotated[
            str, Field(min_length=3, max_length=4000, description="Editing brief for the six-stage workflow.")
        ],
        expected_revision: Annotated[
            int, Field(ge=0, description="0 when creating, or current revision when updating the brief.")
        ] = 0,
    ) -> dict:
        """Start or revise the six-stage recorded-editing workflow on a Studio project."""
        return api(
            "PUT",
            project(project_id, "editing-workflow"),
            {"brief": brief, "expected_revision": expected_revision},
        )

    @server.tool()
    def get_editing_workflow(project_id: Annotated[str, Field(description="Studio project UUID.")]) -> dict:
        """Read the six-stage editing workflow status, revisions, artifacts and preview URLs for a Studio project."""
        return api("GET", project(project_id, "editing-workflow"))

    @server.tool()
    def submit_editing_workflow_stage(
        project_id: Annotated[str, Field(description="Studio project UUID.")],
        stage_input: Annotated[
            dict,
            Field(
                description="StageInput object with `stage` ('cut'|'beat_plan'|'look'|'motion'|'media_sound'|'qa'), "
                "`expected_revision`, and stage-specific fields."
            ),
        ],
        idempotency_key: Annotated[
            str | None, Field(min_length=1, max_length=128, description="Optional idempotency key.")
        ] = None,
    ) -> dict:
        """Queue one stage of the six-stage editing workflow (returns a `studio_editing_stage` job)."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return api("POST", project(project_id, "editing-workflow", "stages"), stage_input, headers=headers)

    @server.tool()
    def approve_editing_workflow_stage(
        project_id: Annotated[str, Field(description="Studio project UUID.")],
        stage: Annotated[
            Literal["look", "motion", "qa"], Field(description="Reviewable stage: 'look', 'motion', or 'qa'.")
        ],
        expected_revision: Annotated[int, Field(ge=1, description="Current workflow revision.")],
        artifact_sha256: Annotated[
            str, Field(min_length=64, max_length=64, description="SHA-256 hash of the exact artifact being approved.")
        ],
        visual_reviewed: Annotated[bool, Field(description="Required true for 'qa' approval.")] = False,
        audio_listened: Annotated[bool, Field(description="Required true for 'qa' approval.")] = False,
        lip_sync_reviewed: Annotated[bool, Field(description="Optional lip-sync confirmation for 'qa'.")] = False,
    ) -> dict:
        """Approve a reviewed editing-workflow stage ('look', 'motion', or 'qa') bound to its exact artifact hash."""
        body: dict[str, Any] = {
            "expected_revision": expected_revision,
            "artifact_sha256": artifact_sha256,
            "visual_reviewed": visual_reviewed,
            "audio_listened": audio_listened,
            "lip_sync_reviewed": lip_sync_reviewed,
        }
        valid_stage = _validate_choice(stage, _WORKFLOW_STAGES, "stage")
        return api("POST", project(project_id, "editing-workflow", "stages", valid_stage, "approve"), body)

    @server.tool()
    def get_studio_usage(days: int = 30) -> dict:
        """Minutes processed, files rendered, images made and characters spoken over the last days."""
        return api("GET", "/v1/studio/usage", params={"days": days})

    @server.tool()
    def get_studio_capabilities() -> dict:
        """What this server offers: speech models, edit operations, caption styles, timeline formats, animation."""
        return api("GET", "/v1/studio/capabilities")

    # ---------- conversational agent: conversations, runs, memory, costs & schedules ----------

    @server.tool()
    def agent_status() -> dict:
        """Check whether the server's conversational agent is enabled, its model, and this account's monthly spend."""
        return make_client().agent_status()

    @server.tool()
    def create_agent_conversation(
        title: Annotated[str | None, Field(max_length=200, description="Optional conversation title.")] = None,
        project_id: Annotated[
            str | None, Field(description="Optional Studio project UUID to bind this conversation to.")
        ] = None,
    ) -> dict:
        """Start a new conversational agent session (optionally bound to a Studio project)."""
        return make_client().agent_create_conversation(title=title, project_id=project_id)

    @server.tool()
    def list_agent_conversations(
        limit: Annotated[int, Field(ge=1, le=100, description="Max conversations to return (1-100).")] = 50,
    ) -> list:
        """List this account's agent conversations, most recently updated first."""
        return make_client().agent_conversations(limit=limit)

    @server.tool()
    def get_agent_conversation(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
    ) -> dict:
        """Read one agent conversation with its grants, tool modes and full message history."""
        return make_client().agent_conversation(_validate_uuid(conversation_id, "conversation_id"))

    @server.tool()
    def send_agent_message(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        text: Annotated[str, Field(min_length=1, max_length=8000, description="User prompt to send to the agent.")],
        wait: Annotated[
            bool,
            Field(description="If false (default), returns 202 immediately with run id; poll list_agent_events."),
        ] = False,
    ) -> dict:
        """Send a message in an agent conversation, starting an agent run."""
        return make_client().agent_send_message(_validate_uuid(conversation_id, "conversation_id"), text, wait=wait)

    @server.tool()
    def list_agent_events(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        after: Annotated[int, Field(ge=0, description="Return events with seq > after (use last seen seq).")] = 0,
        limit: Annotated[int, Field(ge=1, le=500, description="Max events to return (1-500).")] = 200,
    ) -> list:
        """Poll ordered events (replies, tool calls, run status) in an agent conversation after `after`."""
        return make_client().agent_events_page(
            _validate_uuid(conversation_id, "conversation_id"), after=after, limit=limit
        )

    @server.tool()
    def list_agent_runs(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        limit: Annotated[int, Field(ge=1, le=100, description="Max runs to return (1-100).")] = 50,
    ) -> list:
        """List runs in an agent conversation with status, stop reason, token counts, and USD cost."""
        return make_client().agent_runs(_validate_uuid(conversation_id, "conversation_id"), limit=limit)

    @server.tool()
    def interrupt_agent_run(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        run_id: Annotated[str, Field(description="Active agent run UUID.")],
    ) -> dict:
        """Request that a running agent turn stop at its next step."""
        return make_client().agent_interrupt(
            _validate_uuid(conversation_id, "conversation_id"), _validate_uuid(run_id, "run_id")
        )

    @server.tool()
    def steer_agent_run(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        run_id: Annotated[str, Field(description="Active agent run UUID.")],
        text: Annotated[str, Field(min_length=1, max_length=8000, description="Guidance for the agent's next step.")],
    ) -> dict:
        """Queue a steering message for an active agent run to read on its next step."""
        return make_client().agent_steer(
            _validate_uuid(conversation_id, "conversation_id"), _validate_uuid(run_id, "run_id"), text
        )

    @server.tool()
    def answer_agent_run(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        run_id: Annotated[str, Field(description="Waiting agent run UUID.")],
        approve: Annotated[bool, Field(description="True to approve the pending tool calls, False to decline.")],
        wait: Annotated[
            bool, Field(description="If false (default), resumes in background (202); if true, waits for turn reply.")
        ] = False,
    ) -> dict:
        """Approve or decline a waiting agent run's confirmation request."""
        return make_client().agent_answer_run(
            _validate_uuid(conversation_id, "conversation_id"), _validate_uuid(run_id, "run_id"), approve, wait=wait
        )

    @server.tool()
    def list_agent_actions(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        run_id: Annotated[str | None, Field(description="Optional run UUID filter.")] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="Max actions to return (1-200).")] = 100,
    ) -> list:
        """List tool calls requested by the agent in a conversation and their outcomes."""
        cid = _validate_uuid(conversation_id, "conversation_id")
        rid = _validate_uuid(run_id, "run_id") if run_id is not None else None
        return make_client().agent_actions(cid, run_id=rid, limit=limit)

    @server.tool()
    def get_agent_trace(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        limit: Annotated[int, Field(ge=1, le=50, description="Max recent runs to trace (1-50).")] = 20,
    ) -> list:
        """Read full per-run traces (model calls, tool calls, token counts, costs, job IDs) for a conversation."""
        return make_client().agent_trace_page(_validate_uuid(conversation_id, "conversation_id"), limit=limit)

    @server.tool()
    def list_agent_outcomes(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        limit: Annotated[int, Field(ge=1, le=100, description="Max outcomes to return (1-100).")] = 50,
    ) -> list:
        """List video quality checks (outcomes) and their revision history in a conversation."""
        return make_client().agent_outcomes_page(_validate_uuid(conversation_id, "conversation_id"), limit=limit)

    @server.tool()
    def cancel_agent_outcome(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        outcome_id: Annotated[str, Field(description="Outcome UUID to cancel.")],
    ) -> dict:
        """Cancel further automated checks and revisions for an agent outcome."""
        return make_client().agent_cancel_outcome(
            _validate_uuid(conversation_id, "conversation_id"), _validate_uuid(outcome_id, "outcome_id")
        )

    @server.tool()
    def list_agent_tools(
        conversation_id: Annotated[
            str | None, Field(description="Optional conversation UUID to scope tools to its binding.")
        ] = None,
    ) -> list:
        """List tools available to the server's conversational agent, with paid/grant/always_ask flags."""
        cid = _validate_uuid(conversation_id, "conversation_id") if conversation_id is not None else None
        return make_client().agent_tools(conversation_id=cid)

    @server.tool()
    def set_agent_grants(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        tools: Annotated[
            list[str], Field(max_length=50, description="Full list of grantable tool names to permit (replaces old).")
        ],
    ) -> dict:
        """Replace the set of destructive/grantable tools permitted in an agent conversation."""
        return make_client().agent_set_grants(_validate_uuid(conversation_id, "conversation_id"), tools)

    @server.tool()
    def set_agent_tool_modes(
        conversation_id: Annotated[str, Field(description="Agent conversation UUID.")],
        modes: Annotated[
            dict[str, Literal["auto", "ask", "check_first"]],
            Field(description="Map of tool name -> 'auto', 'ask', or 'check_first' (omitted tools revert to 'auto')."),
        ],
    ) -> dict:
        """Configure per-tool confirmation modes for an agent conversation."""
        return make_client().agent_set_tool_modes(_validate_uuid(conversation_id, "conversation_id"), modes)

    @server.tool()
    def get_agent_costs(
        month: Annotated[
            str | None, Field(pattern=r"^\d{4}-\d{2}$", description="Month in YYYY-MM (UTC); omit for current month.")
        ] = None,
    ) -> dict:
        """Read this account's Claude and video-provider spend for a given month."""
        return make_client().agent_costs(month=month)

    @server.tool()
    def list_agent_memory() -> list:
        """List persistent cross-conversation memory notes stored for this account."""
        return make_client().agent_memory()

    @server.tool()
    def add_agent_memory(
        text: Annotated[str, Field(min_length=1, max_length=300, description="Short single-line preference note.")],
    ) -> dict:
        """Save a persistent memory note for the conversational agent (never store credentials)."""
        return make_client().agent_add_memory(text)

    @server.tool()
    def delete_agent_memory(note_id: Annotated[str, Field(description="Memory note UUID.")]) -> dict:
        """Delete one persistent memory note."""
        return make_client().agent_delete_memory(_validate_uuid(note_id, "note_id"))

    @server.tool()
    def create_agent_schedule(
        name: Annotated[str, Field(min_length=1, max_length=200, description="Schedule name.")],
        prompt: Annotated[str, Field(min_length=1, max_length=8000, description="Prompt executed on each run.")],
        mode: Annotated[Literal["cron", "continuous"], Field(description="'cron' or 'continuous'.")] = "cron",
        cron: Annotated[str | None, Field(max_length=100, description="5-field cron expression (mode='cron').")] = None,
        time_zone: Annotated[
            str | None, Field(max_length=64, description="IANA timezone e.g. 'America/Denver' (mode='cron').")
        ] = None,
        missed_policy: Annotated[Literal["skip", "run_once"], Field(description="Missed run policy.")] = "skip",
        delay_seconds: Annotated[
            int | None, Field(gt=0, description="Delay between runs in seconds (mode='continuous').")
        ] = None,
        max_runs: Annotated[
            int | None, Field(gt=0, description="Max runs before stopping (mode='continuous').")
        ] = None,
        granted_tools: Annotated[
            list[str] | None, Field(description="Grantable tools allowed for this schedule.")
        ] = None,
        max_usd_per_run: Annotated[float | None, Field(gt=0, description="Optional per-run USD spend cap.")] = None,
        max_paid_actions: Annotated[int | None, Field(ge=0, description="Optional max paid actions per run.")] = None,
    ) -> dict:
        """Create a recurring cron or continuous schedule for the conversational agent."""
        body: dict[str, Any] = {
            "name": name,
            "prompt": prompt,
            "mode": mode,
            "missed_policy": missed_policy,
            "granted_tools": granted_tools or [],
        }
        for key, val in (
            ("cron", cron),
            ("time_zone", time_zone),
            ("delay_seconds", delay_seconds),
            ("max_runs", max_runs),
            ("max_usd_per_run", max_usd_per_run),
            ("max_paid_actions", max_paid_actions),
        ):
            if val is not None:
                body[key] = val
        return make_client().agent_create_schedule(body)

    @server.tool()
    def list_agent_schedules(
        limit: Annotated[int, Field(ge=1, le=100, description="Max schedules to return (1-100).")] = 50,
    ) -> list:
        """List this account's agent schedules, newest first."""
        return make_client().agent_schedules(limit=limit)

    @server.tool()
    def get_agent_schedule(schedule_id: Annotated[str, Field(description="Agent schedule UUID.")]) -> dict:
        """Read one agent schedule's config, status, run count, and next run time."""
        return make_client().agent_schedule(_validate_uuid(schedule_id, "schedule_id"))

    @server.tool()
    def pause_agent_schedule(schedule_id: Annotated[str, Field(description="Agent schedule UUID.")]) -> dict:
        """Pause an active agent schedule so no further runs dispatch until resumed."""
        return make_client().agent_schedule_action(_validate_uuid(schedule_id, "schedule_id"), "pause")

    @server.tool()
    def resume_agent_schedule(schedule_id: Annotated[str, Field(description="Agent schedule UUID.")]) -> dict:
        """Resume a paused agent schedule from the next upcoming run time."""
        return make_client().agent_schedule_action(_validate_uuid(schedule_id, "schedule_id"), "resume")

    @server.tool()
    def cancel_agent_schedule(schedule_id: Annotated[str, Field(description="Agent schedule UUID.")]) -> dict:
        """Permanently cancel an agent schedule (history is preserved)."""
        return make_client().agent_schedule_action(_validate_uuid(schedule_id, "schedule_id"), "cancel")

    @server.tool()
    def list_agent_schedule_occurrences(
        schedule_id: Annotated[str, Field(description="Agent schedule UUID.")],
        limit: Annotated[int, Field(ge=1, le=200, description="Max occurrences to return (1-200).")] = 50,
    ) -> list:
        """List past and scheduled occurrences for an agent schedule."""
        return make_client().agent_schedule_occurrences(_validate_uuid(schedule_id, "schedule_id"), limit=limit)

    @server.tool()
    def list_agent_alerts(
        unread: Annotated[bool, Field(description="If true, return only unread alerts.")] = False,
        limit: Annotated[int, Field(ge=1, le=100, description="Max alerts to return (1-100).")] = 50,
    ) -> list:
        """List schedule alerts generated when the server pauses or stops a schedule."""
        return make_client().agent_alerts(unread=unread, limit=limit)

    @server.tool()
    def mark_agent_alert_read(alert_id: Annotated[str, Field(description="Agent alert UUID.")]) -> dict:
        """Mark one agent schedule alert as read."""
        return make_client().agent_read_alert(_validate_uuid(alert_id, "alert_id"))

    # ---------- channels, publications & commissioning ----------

    @server.tool()
    def list_channels() -> list:
        """List channel profiles (defaults for voice, template, captions, YouTube binding)."""
        return make_client().channels()

    @server.tool()
    def get_channel(profile_id: Annotated[str, Field(description="Channel profile UUID.")]) -> dict:
        """Read one channel profile and its current versioned config."""
        return make_client().channel(_validate_uuid(profile_id, "profile_id"))

    @server.tool()
    def create_channel(
        slug: Annotated[str, Field(description="Unique lowercase slug (e.g. 'daily-science').")],
        name: Annotated[str, Field(min_length=1, max_length=200, description="Channel display name.")],
        config: Annotated[dict | None, Field(description="Optional channel config object.")] = None,
        youtube_channel_id: Annotated[str | None, Field(description="Optional YouTube channel ID (UC...).")] = None,
    ) -> dict:
        """Create a versioned channel profile."""
        body: dict[str, Any] = {"slug": slug, "name": name}
        if config is not None:
            body["config"] = config
        if youtube_channel_id is not None:
            body["youtube_channel_id"] = youtube_channel_id
        return make_client().create_channel(body)

    @server.tool()
    def update_channel(
        profile_id: Annotated[str, Field(description="Channel profile UUID.")],
        name: Annotated[
            str | None, Field(min_length=1, max_length=200, description="New channel display name.")
        ] = None,
        config: Annotated[dict | None, Field(description="Replacement config (creates a new version).")] = None,
        youtube_channel_id: Annotated[str | None, Field(description="Updated YouTube channel ID.")] = None,
    ) -> dict:
        """Update a channel profile's name, config, or YouTube channel binding."""
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if config is not None:
            body["config"] = config
        if youtube_channel_id is not None:
            body["youtube_channel_id"] = youtube_channel_id
        return make_client().update_channel(_validate_uuid(profile_id, "profile_id"), body)

    @server.tool()
    def get_channel_version(
        profile_id: Annotated[str, Field(description="Channel profile UUID.")],
        version: Annotated[int, Field(ge=1, description="Historical version number.")],
    ) -> dict:
        """Read a historical version of a channel profile's config."""
        return make_client().channel_version(_validate_uuid(profile_id, "profile_id"), version)

    @server.tool()
    def list_publications(
        channel_id: Annotated[str | None, Field(description="Optional channel profile UUID filter.")] = None,
        state: Annotated[str | None, Field(description="Optional publication state filter.")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Max publications to return (1-500).")] = 100,
    ) -> list:
        """List publication records for this account, newest first."""
        return make_client().publications(channel_id=channel_id, state=state, limit=limit)

    @server.tool()
    def get_publication(pub_id: Annotated[str, Field(description="Publication UUID.")]) -> dict:
        """Read one publication record's state, metadata, version, and artifact SHA-256."""
        return make_client().publication(_validate_uuid(pub_id, "pub_id"))

    @server.tool()
    def create_publication(
        job_id: Annotated[str, Field(description="Succeeded video job UUID whose files are still kept.")],
        channel_id: Annotated[
            str | None, Field(description="Channel profile UUID (optional if job already belongs to a channel).")
        ] = None,
        title: Annotated[str | None, Field(max_length=100, description="Override video title.")] = None,
        description: Annotated[str | None, Field(description="Override video description.")] = None,
        tags: Annotated[list[str] | None, Field(description="Override YouTube tags.")] = None,
        privacy: Annotated[
            Literal["private", "unlisted", "public"], Field(description="Video privacy setting (default 'private').")
        ] = "private",
        publish_at: Annotated[str | None, Field(description="Optional ISO 8601 scheduled publish time.")] = None,
        next_slot: Annotated[bool, Field(description="Schedule at the channel's next configured slot.")] = False,
    ) -> dict:
        """Create a draft publication record for a finished video job (does not upload until approved)."""
        body: dict[str, Any] = {"job_id": job_id, "privacy": privacy, "next_slot": next_slot}
        for key, val in (
            ("channel_id", channel_id),
            ("title", title),
            ("description", description),
            ("tags", tags),
            ("publish_at", publish_at),
        ):
            if val is not None:
                body[key] = val
        return make_client().create_publication(body)

    @server.tool()
    def update_publication(
        pub_id: Annotated[str, Field(description="Publication UUID.")],
        title: Annotated[str | None, Field(max_length=100, description="New title.")] = None,
        description: Annotated[str | None, Field(description="New description.")] = None,
        tags: Annotated[list[str] | None, Field(description="New tags list.")] = None,
        privacy: Annotated[
            Literal["private", "unlisted", "public"] | None, Field(description="New privacy setting.")
        ] = None,
        publish_at: Annotated[str | None, Field(description="New ISO 8601 scheduled publish time.")] = None,
    ) -> dict:
        """Edit metadata or scheduled time on an unpublished publication record."""
        body = {
            k: v
            for k, v in (
                ("title", title),
                ("description", description),
                ("tags", tags),
                ("privacy", privacy),
                ("publish_at", publish_at),
            )
            if v is not None
        }
        return make_client().update_publication(_validate_uuid(pub_id, "pub_id"), body)

    @server.tool()
    def publication_action(
        pub_id: Annotated[str, Field(description="Publication UUID.")],
        action: Annotated[
            Literal["submit", "approve", "cancel", "reconcile", "resolve"],
            Field(description="State transition action: submit, approve, cancel, reconcile, or resolve."),
        ],
        metadata_version: Annotated[
            int | None, Field(ge=1, description="Required for 'approve': metadata_version from get_publication.")
        ] = None,
        artifact_sha256: Annotated[
            str | None, Field(description="Required for 'approve': artifact_sha256 from get_publication.")
        ] = None,
        video_id: Annotated[str | None, Field(description="For 'resolve': confirmed remote YouTube video id.")] = None,
        confirmed_absent: Annotated[
            bool | None, Field(description="For 'resolve': true if confirmed absent on remote platform.")
        ] = None,
    ) -> dict:
        """Advance a publication through submit, approve, cancel, reconcile, or resolve."""
        body: dict[str, Any] = {}
        if metadata_version is not None:
            body["metadata_version"] = metadata_version
        if artifact_sha256 is not None:
            body["artifact_sha256"] = artifact_sha256
        if video_id is not None:
            body["video_id"] = video_id
        if confirmed_absent is not None:
            body["confirmed_absent"] = confirmed_absent
        return make_client().publication_action(
            _validate_uuid(pub_id, "pub_id"),
            _validate_choice(action, _PUBLICATION_ACTIONS, "action"),
            body or None,
        )

    @server.tool()
    def get_scorecard(job_id: Annotated[str, Field(description="Finished job UUID.")]) -> dict:
        """Read a job's quality scorecard: pacing, rubric, claims, checks, defects and whether publishing is open."""
        return make_client().scorecard(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def run_scorecard(
        job_id: Annotated[str, Field(description="Succeeded job UUID.")],
        reference_profile_id: Annotated[
            str | None,
            Field(min_length=1, max_length=64, description="Reference profile id; defaults to the job's template."),
        ] = None,
    ) -> dict:
        """Score a finished video against its reference profile and save scorecard.json. Failing is needs_review."""
        return make_client().run_scorecard(_validate_uuid(job_id, "job_id"), reference_profile_id)

    @server.tool()
    def set_scorecard_verdict(
        job_id: Annotated[str, Field(description="Finished job UUID with a scorecard.")],
        verdict: Annotated[
            Literal["accepted", "rejected", "pending"],
            Field(description="A reviewer's verdict; rejected closes the publish gate."),
        ],
        note: Annotated[str, Field(max_length=500, description="Reason kept with the verdict.")] = "",
    ) -> dict:
        """Record a human verdict on a job's scorecard. Publication still needs its own approval."""
        return make_client().scorecard_verdict(_validate_uuid(job_id, "job_id"), verdict, note)

    @server.tool()
    def list_commissions(
        run_id: Annotated[str | None, Field(description="Optional commissioning run UUID filter.")] = None,
        status: Annotated[str | None, Field(description="Optional commission status filter.")] = None,
    ) -> list:
        """List commissioning items for this account."""
        return make_client().commissions(run_id=run_id, status=status)

    @server.tool()
    def get_commission(commission_id: Annotated[str, Field(description="Commission UUID.")]) -> dict:
        """Read one commission with its revisions, decisions, and approved brief."""
        return make_client().commission(_validate_uuid(commission_id, "commission_id"))

    # ---------- style bibles & no-voiceover film workflow ----------

    @server.tool()
    def list_style_bibles() -> list:
        """List this tenant's versioned style bibles (channel rules for format, look, characters, pacing, SFX)."""
        return make_client().style_bibles()

    @server.tool()
    def get_style_bible(bible_ref: str | None = None, version: int | None = None) -> dict:
        """Read one style bible by id or name (optionally a historical version), or the active bible when omitted."""
        client = make_client()
        return client.style_bible(bible_ref, version=version) if bible_ref else client.active_style_bible()

    @server.tool()
    def create_style_bible(
        name: str, style_id: str | None = None, config: dict | None = None, activate: bool = False
    ) -> dict:
        """Create a per-tenant versioned style bible, optionally seeded from a catalog animation style."""
        return make_client().create_style_bible(name, style_id=style_id, config=config, activate=activate)

    @server.tool()
    def edit_style_bible(
        bible_ref: str,
        name: str | None = None,
        config: dict | None = None,
        replace: bool = False,
        rewrite_for_style: str | None = None,
    ) -> dict:
        """Edit a style bible (bumps version and saves prior revision). Pass rewrite_for_style to adapt to a style."""
        return make_client().edit_style_bible(
            bible_ref, name=name, config=config, replace=replace, rewrite_for_style=rewrite_for_style
        )

    @server.tool()
    def use_style_bible(bible_ref: str) -> dict:
        """Set a style bible active for this tenant so the director and film workflow obey it."""
        return make_client().use_style_bible(bible_ref)

    @server.tool()
    def list_film_styles() -> list:
        """List the 23 built-in animation styles with render hints."""
        return make_client().film_styles()

    @server.tool()
    def run_film_style_test(
        styles: list[str], duration_s: float = 10.0, title: str = "STYLE TEST", style_bible_id: str | None = None
    ) -> dict:
        """Render the same short test sequence in N animation styles side by side (returns an async job)."""
        return make_client().film_style_test(styles, duration_s=duration_s, title=title, style_bible_id=style_bible_id)

    @server.tool()
    def generate_film_ideas(
        reference_image_path: str | None = None,
        topic_hint: str = "",
        style_bible_id: str | None = None,
        count: int = 10,
    ) -> dict:
        """Generate 10 no-voiceover film ideas (2-3 lines each, true-story flags) from a screenshot or topic."""
        import base64

        b64 = None
        if reference_image_path:
            path = Path(reference_image_path).expanduser()
            if not path.is_file():
                raise ValueError(f"no reference image at {reference_image_path}")
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return make_client().film_ideas(
            reference_image_b64=b64, topic_hint=topic_hint, style_bible_id=style_bible_id, count=count
        )

    @server.tool()
    def plan_film(
        idea: str,
        title: str | None = None,
        style_id: str | None = None,
        style_bible_id: str | None = None,
        duration_s: int | None = None,
        scenes: list[dict] | None = None,
    ) -> dict:
        """Plan a no-voiceover film into a scene list (status awaiting_approval until approved)."""
        return make_client().film_plan(
            idea, title=title, style_id=style_id, style_bible_id=style_bible_id, duration_s=duration_s, scenes=scenes
        )

    @server.tool()
    def get_film(film_id: str) -> dict:
        """Read a film's status, scene list, revision history, thumbnails, titles and shot gate."""
        return make_client().film(film_id)

    @server.tool()
    def approve_film(film_id: str) -> dict:
        """Approve a planned film's scene list so rendering can begin."""
        return make_client().film_approve(film_id)

    @server.tool()
    def revise_film(film_id: str, notes: str) -> dict:
        """Revise a planned film's scene list from plain-English notes (returns to awaiting_approval)."""
        return make_client().film_revise(film_id, notes)

    @server.tool()
    def render_film(film_id: str, skip_frame_gate: bool = False, shot_id: str | None = None) -> dict:
        """Render an approved film (with reference-frame gate by default unless skip_frame_gate=True)."""
        return make_client().film_render(film_id, skip_frame_gate=skip_frame_gate, shot_id=shot_id)

    @server.tool()
    def fix_film(film_id: str, notes: str, auto_render: bool = True, skip_frame_gate: bool = True) -> dict:
        """Iterate on a film from plain-English fix notes and optionally re-render it."""
        return make_client().film_fix(film_id, notes, auto_render=auto_render, skip_frame_gate=skip_frame_gate)

    @server.tool()
    def export_film(film_id: str, quality: Literal["high", "standard"] = "high") -> dict:
        """Export the final mastered MP4 and manifest for an approved/rendered film."""
        return make_client().film_export(film_id, quality=quality)

    @server.tool()
    def generate_film_thumbnails(film_id: str, offline: bool = False) -> dict:
        """Generate 3 thumbnails at 1280x720 matching the film's style with text <= 3 words."""
        return make_client().film_thumbnails(film_id, offline=offline)

    @server.tool()
    def generate_film_titles(film_id: str) -> dict:
        """Generate 5 title ideas for a film."""
        return make_client().film_titles(film_id)

    @server.tool()
    def preview_shot_frame(
        film_id: str | None = None,
        shot_id: str = "shot_1",
        style_id: str | None = None,
        scene_index: int = 0,
    ) -> dict:
        """Render (or reuse) one full-resolution reference test frame for a shot before full render."""
        return make_client().film_shot_preview(
            film_id=film_id, shot_id=shot_id, style_id=style_id, scene_index=scene_index
        )

    @server.tool()
    def approve_shot_frame(gate_id: str, notes: str = "") -> dict:
        """Approve a stored reference test frame gate so the full shot/film render may proceed."""
        return make_client().film_shot_approve(gate_id, notes=notes)

    @server.tool()
    def render_shot_from_gate(gate_id: str, skip_frame_gate: bool = False) -> dict:
        """Render the full shot MP4 after reference-frame approval (or with skip_frame_gate=True)."""
        return make_client().film_shot_render(gate_id, skip_frame_gate=skip_frame_gate)

    # ---------- single-purpose media tools (/v1/tools) ----------

    @server.tool()
    def tools_list(category: Literal["video", "audio", "image"] | None = None) -> list[dict]:
        """List registered single-purpose media tools (video-trim, clip-merge, speed-ramp, frame-extract,
        extract-audio, audio-separate, color-correct, video-diff, etc.) and their JSON Schemas."""
        return make_client().tools_list(category=category)

    @server.tool()
    def tools_run(
        name: Annotated[str, Field(min_length=1, max_length=64, description="Kebab-case media tool name.")],
        inputs: dict[str, str],
        params: dict | None = None,
        idempotency_key: str | None = None,
        consent_attestation: dict | None = None,
        rights_attestation: str | None = None,
    ) -> dict:
        """Queue an async media tool run on the server. `inputs` maps input names to upload UUIDs, asset names, or
        public https URLs. Poll with wait_for_job and fetch outputs with download_job_files."""
        return make_client().run_tool(
            _validate_slug_id(name, "name"),
            inputs,
            params=params,
            idempotency_key=idempotency_key,
            consent_attestation=consent_attestation,
            rights_attestation=rights_attestation,
        )

    # ---------- 3D Modeling (Sculta) ----------

    @server.tool()
    def model3d_status() -> dict:
        """Check server availability for the external Sculta 3D engine and Three.js shot renderer."""
        return make_client().model3d_status()

    @server.tool()
    def model3d_eval(
        pipe_source: Annotated[str, Field(min_length=1, description="Sculta-Pipe 3D modeling script text.")],
        outputs: Annotated[
            list[str] | None,
            Field(description="Outputs to generate, e.g. ['glb', 'png', 'svg']. Defaults to ['glb', 'png', 'svg']."),
        ] = None,
        strict: Annotated[bool, Field(description="Enforce watertight manifold geometry (default true).")] = True,
        critique: Annotated[bool, Field(description="Run craftsmanship lint and assembly contact checks.")] = False,
        scene: Annotated[bool, Field(description="Export/render/draw all named parts together.")] = False,
        view: Annotated[
            Literal["quad", "front", "back", "right", "left", "top", "iso"],
            Field(description="Studio PNG preview camera angle."),
        ] = "quad",
        size: Annotated[int, Field(ge=64, le=2048, description="Studio PNG preview resolution in pixels.")] = 512,
        unit: Annotated[Literal["m", "cm", "mm", "um", "in", "ft"], Field(description="Model length unit.")] = "m",
        timeout_s: Annotated[float, Field(gt=0, le=300.0, description="Evaluation timeout in seconds.")] = 30.0,
        out_dir: Annotated[
            str | None,
            Field(description="Optional local directory to save generated model.<ext> files."),
        ] = None,
    ) -> dict:
        """Evaluate Sculta-Pipe 3D source via the API and return inspect/lint JSON and generated artifacts."""
        import base64

        res = make_client().model3d_eval(
            pipe_source,
            outputs=outputs,
            strict=strict,
            critique=critique,
            scene=scene,
            view=view,
            size=size,
            unit=unit,
            timeout_s=timeout_s,
        )
        if out_dir is None:
            return res
        folder = Path(out_dir).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        saved: dict[str, str] = {}
        artifacts = res.get("artifacts", {})
        for key, encoded in artifacts.items():
            if key.endswith("_b64") and isinstance(encoded, str):
                ext = key[:-4]
                dest = _safe_download_target(folder, f"model.{ext}")
                dest.write_bytes(base64.b64decode(encoded))
                saved[ext] = str(dest)
        return {
            "ok": res.get("ok", True),
            "runner": res.get("runner"),
            "saved": saved,
            "sizes": res.get("sizes", {}),
            "sha256": res.get("sha256", {}),
            "inspect": res.get("inspect", {}),
            "lint": res.get("lint", {}),
        }

    @server.tool()
    def model3d_shot(
        glb_path: Annotated[str, Field(description="Local path to a binary glTF 2.0 (.glb) file.")],
        out_path: Annotated[str, Field(description="Local destination path ending in .mp4.")],
        move: Annotated[
            Literal["turntable", "dolly", "orbit", "reveal"],
            Field(description="Camera move preset."),
        ] = "turntable",
        lighting: Annotated[
            Literal["studio", "dramatic", "warm", "cool", "flat"],
            Field(description="Lighting preset."),
        ] = "studio",
        seconds: Annotated[float, Field(gt=0, le=60.0, description="Shot duration in seconds.")] = 6.0,
        width: Annotated[int, Field(ge=64, le=1920, description="Output video width (even integer).")] = 1080,
        height: Annotated[int, Field(ge=64, le=1920, description="Output video height (even integer).")] = 1080,
        fps: Annotated[int, Field(ge=1, le=60, description="Output frames per second.")] = 30,
        background: Annotated[str, Field(description="Hex background color, e.g. #0f141e.")] = "#0f141e",
        timeout_s: Annotated[float, Field(gt=0, le=300.0, description="Render timeout in seconds.")] = 180.0,
    ) -> dict:
        """Render a local GLB model to a deterministic MP4 camera shot via the API."""
        import base64

        src = _existing_file(glb_path)
        if Path(out_path).suffix.lower() != ".mp4":
            raise ValueError("out_path must end in .mp4")
        dest = _safe_save_path(out_path)
        res = make_client().model3d_shot(
            src.read_bytes(),
            move=move,
            lighting=lighting,
            seconds=seconds,
            width=width,
            height=height,
            fps=fps,
            background=background,
            timeout_s=timeout_s,
        )
        mp4_b64 = res.get("mp4_b64")
        if not isinstance(mp4_b64, str):
            raise ValueError("server response omitted mp4_b64")
        dest.write_bytes(base64.b64decode(mp4_b64))
        return {
            "ok": res.get("ok", True),
            "path": str(dest),
            "move": res.get("move", move),
            "lighting": res.get("lighting", lighting),
            "width": res.get("width", width),
            "height": res.get("height", height),
            "fps": res.get("fps", fps),
            "frames": res.get("frames"),
            "duration_s": res.get("duration_s", seconds),
            "size_bytes": res.get("size_bytes"),
            "sha256": res.get("sha256"),
        }

    # ---------- localization, subtitles, glossaries, dubbing ----------

    @server.tool()
    def list_localize_languages() -> dict:
        """List supported caption, translation, and dubbing languages (Latin, Cyrillic, Greek, CJK, RTL)."""
        return make_client().localize_languages()

    @server.tool()
    def translate_job_localized(
        job_id: Annotated[str, Field(description="Succeeded source job UUID.")],
        language: Annotated[str, Field(description="Target ISO 639-1 language code (e.g. es, ja, zh, ko, ar, he).")],
        two_pass: Annotated[bool, Field(description="Use faithful + expressive two-pass translation.")] = True,
        summarize: Annotated[bool, Field(description="Extract video summary + terminology glossary first.")] = True,
        length_fit: Annotated[bool, Field(description="Trim translated lines to fit source cue timing.")] = False,
        channel_id: Annotated[str | None, Field(description="Optional channel UUID whose glossary to include.")] = None,
        glossary: Annotated[
            list[dict[str, str]] | None, Field(description="Optional [{src, tgt, note}] terms.")
        ] = None,
        translation_style: Annotated[str | None, Field(description="Optional tone/style instruction.")] = None,
        captions: Annotated[list[str] | None, Field(description="Optional caller-supplied translated lines.")] = None,
        hook: Annotated[str | None, Field(description="Optional translated hook title.")] = None,
    ) -> dict:
        """Translate a finished job's captions with optional two-pass polish, summary glossary, and length fitting."""
        return make_client().translate_job_localized(
            _validate_uuid(job_id, "job_id"),
            language,
            captions=captions,
            hook=hook,
            two_pass=two_pass,
            summarize=summarize,
            glossary=glossary,
            channel_id=_validate_uuid(channel_id, "channel_id") if channel_id else None,
            translation_style=translation_style,
            length_fit=length_fit,
        )

    @server.tool()
    def dub_job(
        job_id: Annotated[str, Field(description="Succeeded source job UUID.")],
        language: Annotated[str, Field(description="Target ISO 639-1 language code.")],
        voice: Annotated[str | None, Field(description="Optional TTS voice id.")] = None,
        speed: Annotated[float, Field(ge=0.7, le=1.3, description="Base narration speed.")] = 1.0,
        preserve_background: Annotated[
            Literal["auto", "demucs", "duck", "off"],
            Field(description="Background audio preservation: auto (Demucs else ducking), demucs, duck, or off."),
        ] = "auto",
        include_original_audio: Annotated[bool, Field(description="Keep original audio as a second stream.")] = True,
        burn_subtitles: Annotated[bool, Field(description="Burn target-language subtitles into video.")] = False,
        two_pass: Annotated[bool, Field(description="Run faithful + expressive translation.")] = True,
        summarize: Annotated[bool, Field(description="Summarize video and extract glossary.")] = True,
        channel_id: Annotated[str | None, Field(description="Optional channel UUID for glossary.")] = None,
        glossary: Annotated[
            list[dict[str, str]] | None, Field(description="Optional [{src, tgt, note}] terms.")
        ] = None,
        captions: Annotated[list[str] | None, Field(description="Optional pre-translated lines.")] = None,
        voice_match: Annotated[
            bool, Field(description="Match source speaker voice (requires consent_attestation).")
        ] = False,
        consent_attestation: Annotated[
            dict[str, Any] | None,
            Field(
                description="Required when voice_match=True: {attested: true, speaker_name, rights_holder, statement}."
            ),
        ] = None,
    ) -> dict:
        """Queue a dubbed child job producing a target-language dubbed MP4 and isolated dub track."""
        body: dict[str, Any] = {
            "language": language,
            "speed": speed,
            "preserve_background": preserve_background,
            "include_original_audio": include_original_audio,
            "burn_subtitles": burn_subtitles,
            "two_pass": two_pass,
            "summarize": summarize,
            "voice_match": voice_match,
        }
        if voice is not None:
            body["voice"] = voice
        if channel_id is not None:
            body["channel_id"] = _validate_uuid(channel_id, "channel_id")
        if glossary is not None:
            body["glossary"] = glossary
        if captions is not None:
            body["captions"] = captions
        if consent_attestation is not None:
            body["consent_attestation"] = consent_attestation
        return make_client().dub_job(_validate_uuid(job_id, "job_id"), body)

    @server.tool()
    def validate_subtitles(
        job_id: Annotated[str | None, Field(description="Job UUID to validate (omit when passing content).")] = None,
        content: Annotated[str | None, Field(description="Raw SRT or VTT subtitle text.")] = None,
        format: Annotated[Literal["srt", "vtt"], Field(description="Format of raw content.")] = "srt",
        language: Annotated[str | None, Field(description="ISO 639-1 language code.")] = None,
        max_chars_per_line: Annotated[int | None, Field(ge=8, le=120)] = None,
        max_cps: Annotated[float | None, Field(ge=4.0, le=60.0)] = None,
    ) -> dict:
        """Validate subtitles against Netflix-style line length, duration, reading speed, and orphan-word rules."""
        body: dict[str, Any] = {
            k: v
            for k, v in (
                ("language", language),
                ("max_chars_per_line", max_chars_per_line),
                ("max_cps", max_cps),
            )
            if v is not None
        }
        if job_id:
            return make_client().validate_job_subtitles(_validate_uuid(job_id, "job_id"), body)
        if not content:
            raise ValueError("pass either job_id or content")
        body["content"] = content
        body["format"] = format
        return make_client().validate_subtitles(body)

    @server.tool()
    def export_subtitles(
        job_id: Annotated[str, Field(description="Succeeded job UUID.")],
        format: Annotated[Literal["srt", "vtt", "ass"], Field(description="Export format: srt, vtt, or ass.")] = "srt",
        reflow: Annotated[bool, Field(description="Reflow cues to Netflix limits before export.")] = False,
        max_chars_per_line: Annotated[int | None, Field(ge=8, le=120)] = None,
    ) -> dict:
        """Export a job's subtitles as SRT, VTT, or ASS with a Netflix quality validation report."""
        return make_client().export_job_subtitles(
            _validate_uuid(job_id, "job_id"),
            fmt=format,
            reflow=reflow,
            max_chars_per_line=max_chars_per_line,
        )

    @server.tool()
    def optimize_subtitles(
        job_id: Annotated[str, Field(description="Succeeded job UUID.")],
        llm_split: Annotated[bool, Field(description="Use LLM meaning-split for overly long lines.")] = False,
        format: Annotated[Literal["srt", "vtt", "ass"], Field(description="Export format.")] = "srt",
        language: Annotated[str | None, Field(description="ISO 639-1 language override.")] = None,
    ) -> dict:
        """Optimize a job's subtitles with sentence/meaning splitting, balanced 2-line reflow, and validation."""
        body: dict[str, Any] = {"llm_split": llm_split, "format": format}
        if language is not None:
            body["language"] = language
        return make_client().optimize_job_subtitles(_validate_uuid(job_id, "job_id"), body)

    @server.tool()
    def get_glossary(
        channel_id: Annotated[str | None, Field(description="Optional channel UUID.")] = None,
        include_default: Annotated[
            bool, Field(description="Merge tenant default terms when channel_id is set.")
        ] = True,
    ) -> dict:
        """Read the tenant or channel terminology glossary."""
        cid = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().get_glossary(channel_id=cid, include_default=include_default)

    @server.tool()
    def upsert_glossary_terms(
        terms: Annotated[list[dict[str, str]], Field(description="List of {src, tgt, note?} terms.")],
        channel_id: Annotated[str | None, Field(description="Optional channel UUID.")] = None,
    ) -> dict:
        """Add or update custom terminology glossary terms for the tenant or a channel."""
        cid = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().add_glossary_terms(terms, channel_id=cid)

    @server.tool()
    def delete_glossary_term(
        src: Annotated[str, Field(description="Source term to remove.")],
        channel_id: Annotated[str | None, Field(description="Optional channel UUID.")] = None,
    ) -> dict:
        """Delete one custom terminology glossary term."""
        cid = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().delete_glossary_term(src, channel_id=cid)

    @server.resource(
        "video-studio://cli/catalog",
        name="cli_catalog",
        description=(
            "Machine-readable JSON catalog of every video-studio CLI command, argument schema, "
            "global flag, exit code, and example."
        ),
        mime_type="application/json",
    )
    def cli_catalog() -> str:
        """JSON catalog of every video-studio CLI command."""
        from video_studio.cli_catalog import build_catalog

        return json.dumps(build_catalog(), ensure_ascii=False)

    @server.tool()
    def validate_render_spec(spec: dict) -> dict:
        """Validate a declarative RenderSpec v1 JSON document and return all errors with RFC 6901 JSON pointers."""
        return make_client().validate_render(spec)

    @server.tool()
    def estimate_render_spec(spec: dict) -> dict:
        """Estimate duration, frame count, quota impact, and provider cost for a RenderSpec v1 without queuing a job."""
        return make_client().estimate_render(spec)

    @server.tool()
    def create_render(
        spec: dict,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")] | None = None,
    ) -> dict:
        """Validate and enqueue a deterministic RenderSpec render job (POST /v1/renders). Uses workspace quota."""
        return make_client().submit_render(spec, idempotency_key=idempotency_key)

    @server.tool()
    def create_ingest_transform(
        transforms: list[dict],
        upload_id: Annotated[str | None, Field(description="Ready upload UUID owned by this tenant.")] = None,
        url: Annotated[str | None, Field(description="Public HTTPS URL to fetch and transform.")] = None,
        filename: Annotated[str | None, Field(description="Optional source filename override.")] = None,
        retention_ttl_s: Annotated[int | None, Field(ge=60, le=365 * 86400)] = None,
    ) -> dict:
        """Transcode an upload or HTTPS URL into CFR proxy, WAV audio, thumbnail, or sprite Serve assets."""
        uid = _validate_uuid(upload_id, "upload_id") if upload_id else None
        return make_client().ingest_transform(
            transforms=transforms,
            upload_id=uid,
            url=url,
            filename=filename,
            retention_ttl_s=retention_ttl_s,
        )

    @server.tool()
    def list_serve_assets(
        kind: str | None = None,
        job_id: str | None = None,
        include_expired: bool = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> list[dict]:
        """List durable Serve assets belonging to this tenant (GET /v1/serve/assets)."""
        jid = _validate_uuid(job_id, "job_id") if job_id else None
        return make_client().serve_assets(kind=kind, job_id=jid, include_expired=include_expired, limit=limit)

    @server.tool()
    def get_serve_asset(asset_id: str) -> dict:
        """Inspect one durable Serve asset with metadata and signed/CDN URLs (GET /v1/serve/assets/{id})."""
        return make_client().serve_asset(_validate_uuid(asset_id, "asset_id"))

    @server.tool()
    def get_serve_render_assets(render_id: str) -> dict:
        """List durable Serve assets and delivery receipts for one render job (GET /v1/serve/renders/{id})."""
        return make_client().serve_render(_validate_uuid(render_id, "render_id"))

    @server.tool()
    def delete_serve_asset(asset_id: str) -> dict:
        """Delete one durable Serve asset and its stored bytes (DELETE /v1/serve/assets/{id})."""
        aid = _validate_uuid(asset_id, "asset_id")
        make_client().delete_serve_asset(aid)
        return {"id": aid, "deleted": True}

    @server.tool()
    def list_destinations(
        kind: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> list[dict]:
        """List this tenant's encrypted delivery destinations (GET /v1/destinations)."""
        return make_client().destinations(kind=kind, limit=limit)

    @server.tool()
    def create_destination(
        name: str,
        kind: str,
        config: dict | None = None,
        credentials: dict | None = None,
        enabled: bool = True,
    ) -> dict:
        """Create an encrypted tenant delivery destination (S3, R2, GCS, Azure Blob, Mux, Vimeo, HTTP push)."""
        return make_client().create_destination(
            name,
            kind,
            config=config,
            credentials=credentials,
            enabled=enabled,
        )

    @server.tool()
    def get_destination(destination_id: str) -> dict:
        """Inspect one tenant delivery destination with redacted credentials (GET /v1/destinations/{id})."""
        return make_client().destination(_validate_uuid(destination_id, "destination_id"))

    @server.tool()
    def delete_destination(destination_id: str) -> dict:
        """Delete a tenant delivery destination (DELETE /v1/destinations/{id})."""
        did = _validate_uuid(destination_id, "destination_id")
        make_client().delete_destination(did)
        return {"id": did, "deleted": True}

    @server.tool()
    def list_destination_deliveries(
        destination_id: str,
        job_id: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> list[dict]:
        """List delivery receipts for a tenant destination (GET /v1/destinations/{id}/deliveries)."""
        did = _validate_uuid(destination_id, "destination_id")
        jid = _validate_uuid(job_id, "job_id") if job_id else None
        return make_client().destination_deliveries(did, job_id=jid, limit=limit)

    @server.tool()
    def retry_destination_delivery(delivery_id: str) -> dict:
        """Trigger an immediate retry for a pending or failed destination delivery receipt."""
        return make_client().retry_destination_delivery(_validate_uuid(delivery_id, "delivery_id"))

    @server.tool()
    def get_render(
        render_id: str,
        wait_s: Annotated[int, Field(ge=0, le=30)] = 0,
    ) -> dict:
        """Fetch status, output metadata, and signed download links for one RenderSpec job (GET /v1/renders/{id})."""
        return make_client().render_job(_validate_uuid(render_id, "render_id"), wait_s=wait_s)

    @server.tool()
    def list_render_templates(
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[dict]:
        """List this tenant's parameterized RenderSpec {{merge}} templates (GET /v1/render-templates)."""
        return make_client().list_render_templates(limit=limit, offset=offset)

    @server.tool()
    def create_render_template(
        name: Annotated[str, Field(min_length=1, max_length=128)],
        spec_template: dict,
        description: Annotated[str, Field(max_length=500)] | None = None,
        variables: list[dict] | None = None,
    ) -> dict:
        """Create a tenant-scoped parameterized RenderSpec {{merge}} template (POST /v1/render-templates)."""
        return make_client().create_render_template(
            name=name,
            spec_template=spec_template,
            description=description,
            variables=variables,
        )

    @server.tool()
    def get_render_template(template_id: str) -> dict:
        """Fetch one parameterized RenderSpec template (GET /v1/render-templates/{id})."""
        return make_client().get_render_template(_validate_uuid(template_id, "template_id"))

    @server.tool()
    def update_render_template(
        template_id: str,
        name: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
        description: Annotated[str, Field(max_length=500)] | None = None,
        spec_template: dict | None = None,
        variables: list[dict] | None = None,
    ) -> dict:
        """Update a parameterized RenderSpec template and bump its version (PATCH /v1/render-templates/{id})."""
        return make_client().update_render_template(
            _validate_uuid(template_id, "template_id"),
            name=name,
            description=description,
            spec_template=spec_template,
            variables=variables,
        )

    @server.tool()
    def delete_render_template(template_id: str) -> dict:
        """Delete one parameterized RenderSpec template (DELETE /v1/render-templates/{id})."""
        tid = _validate_uuid(template_id, "template_id")
        make_client().delete_render_template(tid)
        return {"deleted": True, "id": tid}

    @server.tool()
    def preview_render_template(template_id: str, variables: dict | None = None) -> dict:
        """Dry-run {{merge}} substitution and validate a render template without queuing a job."""
        return make_client().preview_render_template(_validate_uuid(template_id, "template_id"), variables=variables)

    @server.tool()
    def render_from_template(
        template_id: str,
        variables: dict | None = None,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")] | None = None,
    ) -> dict:
        """Merge variables into a render template and enqueue one render job (POST /v1/render-templates/{id}/render)."""
        return make_client().render_from_template(
            _validate_uuid(template_id, "template_id"),
            variables=variables,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def batch_render_from_template(
        template_id: str,
        rows: list[dict] | None = None,
        csv_data: str | None = None,
        name: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
        strict: bool = False,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")] | None = None,
    ) -> dict:
        """Stamp JSON rows or CSV through a render template to enqueue batch renders."""
        return make_client().batch_render_from_template(
            _validate_uuid(template_id, "template_id"),
            rows=rows,
            csv_data=csv_data,
            name=name,
            strict=strict,
            idempotency_key=idempotency_key,
        )

    from video_studio import mcp_post_analytics, mcp_retention_timeline, mcp_social, mcp_youtube_analytics

    mcp_social.register(server, make_client, _validate_uuid)
    mcp_post_analytics.register(server, make_client, _validate_uuid)
    mcp_youtube_analytics.register(server, make_client, _validate_uuid)
    mcp_retention_timeline.register(server, make_client, _validate_uuid)

    # ---------- Audio polish (VS-08-010) ----------

    @server.tool()
    def audio_polish_capabilities() -> dict:
        """Report available audio polish backends (loudnorm, RNNoise, DeepFilterNet, waveform overlay)."""
        return make_client().audio_polish_capabilities()

    @server.tool()
    def audio_polish_measure(
        upload_id: str | None = None,
        job_id: str | None = None,
        target_lufs: float = -14.0,
        true_peak_db: float = -1.5,
        tolerance_lu: float = 1.0,
    ) -> dict:
        """Measure EBU R128 loudness on a tenant-owned upload or finished job (POST /v1/audio-polish/measure)."""
        uid = _validate_uuid(upload_id, "upload_id") if upload_id else None
        jid = _validate_uuid(job_id, "job_id") if job_id else None
        return make_client().audio_polish_measure(
            upload_id=uid,
            job_id=jid,
            target_lufs=target_lufs,
            true_peak_db=true_peak_db,
            tolerance_lu=tolerance_lu,
        )

    @server.tool()
    def audio_polish_normalize(
        upload_id: str | None = None,
        job_id: str | None = None,
        target_lufs: float = -14.0,
        true_peak_db: float = -1.5,
        tolerance_lu: float = 1.0,
        output_format: Literal["auto", "wav", "mp4", "m4a"] = "auto",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue two-pass EBU R128 loudness normalization (-14 LUFS +/- 1.0) on an owned upload or job."""
        uid = _validate_uuid(upload_id, "upload_id") if upload_id else None
        jid = _validate_uuid(job_id, "job_id") if job_id else None
        return make_client().audio_polish_normalize(
            upload_id=uid,
            job_id=jid,
            target_lufs=target_lufs,
            true_peak_db=true_peak_db,
            tolerance_lu=tolerance_lu,
            output_format=output_format,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def audio_polish_denoise(
        upload_id: str | None = None,
        job_id: str | None = None,
        backend: Literal["auto", "rnnoise", "deepfilternet", "fft", "nlmeans"] = "auto",
        noise_floor_db: float = -25.0,
        mix: float = 1.0,
        highpass_hz: int = 80,
        normalize: bool = True,
        target_lufs: float = -14.0,
        output_format: Literal["auto", "wav", "mp4", "m4a"] = "auto",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue process-isolated speech noise removal (RNNoise / DeepFilterNet / FFT) on an owned upload or job."""
        uid = _validate_uuid(upload_id, "upload_id") if upload_id else None
        jid = _validate_uuid(job_id, "job_id") if job_id else None
        return make_client().audio_polish_denoise(
            upload_id=uid,
            job_id=jid,
            backend=backend,
            noise_floor_db=noise_floor_db,
            mix=mix,
            highpass_hz=highpass_hz,
            normalize=normalize,
            target_lufs=target_lufs,
            output_format=output_format,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def audio_polish_waveform(
        upload_id: str,
        background_upload_id: str | None = None,
        background_hex: str = "#0B1020",
        video_width: int = 1080,
        video_height: int = 1920,
        waveform_enabled: bool = True,
        waveform: dict | None = None,
        fps: Literal[24, 25, 30, 60] = 30,
        normalize: bool = True,
        denoise: bool = False,
        denoise_backend: Literal["auto", "rnnoise", "deepfilternet", "fft", "nlmeans"] = "auto",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue an audio-led 9:16 H.264/AAC MP4 render with optional waveform overlay and -14 LUFS norm."""
        uid = _validate_uuid(upload_id, "upload_id")
        bg_uid = _validate_uuid(background_upload_id, "background_upload_id") if background_upload_id else None
        return make_client().audio_polish_waveform(
            uid,
            background_upload_id=bg_uid,
            background_hex=background_hex,
            video_width=video_width,
            video_height=video_height,
            waveform_enabled=waveform_enabled,
            waveform=waveform,
            fps=fps,
            normalize=normalize,
            denoise=denoise,
            denoise_backend=denoise_backend,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def audio_polish_verify(job_id: str) -> dict:
        """Read verify.json (including loudnorm telemetry) for a tenant-owned finished job."""
        return make_client().audio_polish_verify(_validate_uuid(job_id, "job_id"))

    # ---------- Tenant media library (VS-08-006) ----------

    @server.tool()
    def list_library_media(
        category: Literal["image", "clip", "logo", "music"] | None = None,
        tag: Annotated[str, Field(max_length=64)] | None = None,
        q: Annotated[str, Field(max_length=200)] | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[dict]:
        """List reusable images, clips, RGBA logos, and music in this tenant's media library (GET /v1/media)."""
        return make_client().media_items(category=category, tag=tag, q=q, limit=limit, offset=offset)

    @server.tool()
    def upload_library_media(
        file_path: str,
        category: Literal["image", "clip", "logo", "music"],
        rights_attested: bool = True,
        license_basis: Literal["customer-owned", "cleared-commercial-license", "public-domain"] = "customer-owned",
        attested_by: Annotated[str, Field(max_length=160)] | None = None,
        attribution: Annotated[str, Field(max_length=160)] | None = None,
        tags: list[str] | None = None,
        filename: Annotated[str, Field(max_length=200)] | None = None,
    ) -> dict:
        """Upload an image, clip, logo, or music file to the media library with rights attestation (POST /v1/media)."""
        src = _existing_file(file_path)
        return make_client().upload_media_item(
            src,
            category=category,
            rights_attested=rights_attested,
            license_basis=license_basis,
            attested_by=attested_by,
            attribution=attribution,
            tags=tags,
            filename=filename,
        )

    @server.tool()
    def get_library_media(media_id: str) -> dict:
        """Inspect one tenant media library asset, including attestation and provenance (GET /v1/media/items/{id})."""
        return make_client().media_item(_validate_uuid(media_id, "media_id"))

    @server.tool()
    def download_library_media(media_id: str, save_to: str) -> dict:
        """Download verified bytes of a tenant media library asset to disk (GET /v1/media/items/{id}/content)."""
        mid = _validate_uuid(media_id, "media_id")
        dest = _safe_save_path(save_to)
        saved = make_client().download_media_item(mid, dest)
        return {"media_id": mid, "path": str(saved), "size_bytes": saved.stat().st_size}

    @server.tool()
    def delete_library_media(media_id: str) -> dict:
        """Delete a tenant media library asset from local cache and object storage (DELETE /v1/media/items/{id})."""
        return make_client().delete_media_item(_validate_uuid(media_id, "media_id"))

    @server.tool()
    def create_job_with_library_media(
        topic: Annotated[str, Field(min_length=3, max_length=500)],
        template: str = "bold",
        script: Annotated[str, Field(max_length=5000)] | None = None,
        scene_media_ids: list[str] | None = None,
        music_media_id: str | None = None,
        logo_media_id: str | None = None,
        logo_corner: Literal["top-left", "top-right", "bottom-left", "bottom-right"] | None = None,
        music_gain_db: Annotated[float, Field(ge=-48.0, le=0.0)] | None = None,
        music_duck: bool | None = None,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")] | None = None,
    ) -> dict:
        """Queue a video job using tenant media library scenes, logo, and/or background music (POST /v1/jobs)."""
        validated_scenes = (
            [_validate_uuid(mid, "scene_media_ids") for mid in scene_media_ids] if scene_media_ids else None
        )
        validated_music = _validate_uuid(music_media_id, "music_media_id") if music_media_id else None
        validated_logo = _validate_uuid(logo_media_id, "logo_media_id") if logo_media_id else None
        return make_client().create_job_with_media(
            topic,
            template=template,
            script=script,
            scene_media_ids=validated_scenes,
            music_media_id=validated_music,
            logo_media_id=validated_logo,
            logo_corner=logo_corner,
            music_gain_db=music_gain_db,
            music_duck=music_duck,
            idempotency_key=idempotency_key,
        )

    # ---------- Auto-reframe (VS-07-004) ----------

    @server.tool()
    def reframe_status() -> dict:
        """Check availability of MediaPipe, the built-in speaker detector, and FFmpeg (GET /v1/reframe/status)."""
        return make_client().reframe_status()

    @server.tool()
    def create_reframe(
        source_upload_id: str | None = None,
        source_job_id: str | None = None,
        detector: Literal["auto", "mediapipe", "builtin"] = "auto",
        output_width: Annotated[int, Field(ge=360, le=2160)] = 1080,
        output_height: Annotated[int, Field(ge=640, le=3840)] = 1920,
        fps: Annotated[int, Field(ge=15, le=60)] = 30,
        sample_fps: Annotated[float, Field(ge=1.0, le=30.0)] = 12.0,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")] | None = None,
    ) -> dict:
        """Queue a face-tracking 9:16 auto-reframe job for a landscape upload or job output (POST /v1/reframe)."""
        uid = _validate_uuid(source_upload_id, "source_upload_id") if source_upload_id is not None else None
        jid = _validate_uuid(source_job_id, "source_job_id") if source_job_id is not None else None
        return make_client().create_reframe(
            source_upload_id=uid,
            source_job_id=jid,
            detector=detector,
            output_width=output_width,
            output_height=output_height,
            fps=fps,
            sample_fps=sample_fps,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def list_reframes(
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        before: str | None = None,
    ) -> list[dict]:
        """List this tenant's face-tracking auto-reframe jobs, newest first (GET /v1/reframe)."""
        return make_client().list_reframes(limit=limit, before=before)

    @server.tool()
    def get_reframe(
        job_id: str,
        wait_s: Annotated[int, Field(ge=0, le=30)] | None = None,
    ) -> dict:
        """Inspect one auto-reframe job with telemetry, verify.json, and download links (GET /v1/reframe/{id})."""
        return make_client().get_reframe(_validate_uuid(job_id, "job_id"), wait_s=wait_s)

    @server.tool()
    def get_reframe_verify(job_id: str) -> dict:
        """Fetch verify.json telemetry for a succeeded auto-reframe job (GET /v1/reframe/{id}/verify)."""
        return make_client().get_reframe_verify(_validate_uuid(job_id, "job_id"))

    # ---------- transcript cuts & configurable per-language filler removal (VS-08-001, VS-08-002) ----------

    @server.tool()
    def list_filler_words(
        language: Annotated[str, Field(min_length=2, max_length=24)] | None = None,
    ) -> dict:
        """List built-in per-language single-word and multi-word filler lexicons (GET /v1/transcript-cuts/fillers)."""
        return make_client().filler_words(language=language)

    @server.tool()
    def get_job_transcript(job_id: str) -> dict:
        """Fetch a finished upload job's indexed source words, cut status, before/after durations, EDL, and captions."""
        return make_client().job_transcript(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def preview_transcript_cuts(
        job_id: str,
        deleted_word_indices: list[int] | None = None,
        deleted_time_ranges_ms: list[list[int]] | None = None,
        remove_fillers: bool = False,
        filler_words: list[str] | None = None,
        replace_default_fillers: bool = False,
        filler_language: str | None = None,
        max_phrase_gap_ms: int = 300,
        remove_retakes: bool = False,
        remove_silences: bool = False,
        min_silence_ms: int = 400,
        keep_pad_ms: int = 80,
        fps: int | None = None,
    ) -> dict:
        """Dry-run filler/retake/word-deletion cuts on a job transcript without queueing a job or charging quota."""
        body: dict = {
            "deleted_word_indices": deleted_word_indices or [],
            "deleted_time_ranges_ms": deleted_time_ranges_ms or [],
            "remove_fillers": remove_fillers,
            "filler_words": filler_words or [],
            "replace_default_fillers": replace_default_fillers,
            "max_phrase_gap_ms": max_phrase_gap_ms,
            "remove_retakes": remove_retakes,
            "remove_silences": remove_silences,
            "min_silence_ms": min_silence_ms,
            "keep_pad_ms": keep_pad_ms,
        }
        if filler_language is not None:
            body["filler_language"] = filler_language
        if fps is not None:
            body["fps"] = fps
        return make_client().preview_transcript_cuts(_validate_uuid(job_id, "job_id"), body)

    @server.tool()
    def create_transcript_cut_job(
        job_id: str,
        deleted_word_indices: list[int] | None = None,
        deleted_time_ranges_ms: list[list[int]] | None = None,
        remove_fillers: bool = False,
        filler_words: list[str] | None = None,
        replace_default_fillers: bool = False,
        filler_language: str | None = None,
        max_phrase_gap_ms: int = 300,
        remove_retakes: bool = False,
        remove_silences: bool = False,
        min_silence_ms: int = 400,
        keep_pad_ms: int = 80,
        burn_captions: bool = True,
        style: str | None = None,
        fps: int | None = None,
    ) -> dict:
        """Delete transcript words or fillers/retakes and queue a frame-synced cut child job."""
        body: dict = {
            "deleted_word_indices": deleted_word_indices or [],
            "deleted_time_ranges_ms": deleted_time_ranges_ms or [],
            "remove_fillers": remove_fillers,
            "filler_words": filler_words or [],
            "replace_default_fillers": replace_default_fillers,
            "max_phrase_gap_ms": max_phrase_gap_ms,
            "remove_retakes": remove_retakes,
            "remove_silences": remove_silences,
            "min_silence_ms": min_silence_ms,
            "keep_pad_ms": keep_pad_ms,
            "burn_captions": burn_captions,
        }
        if filler_language is not None:
            body["filler_language"] = filler_language
        if style is not None:
            body["style"] = style
        if fps is not None:
            body["fps"] = fps
        return make_client().create_transcript_cut(_validate_uuid(job_id, "job_id"), body)

    # ---------- brand kits (VS-08-007) ----------

    @server.tool()
    def list_brand_kits() -> list:
        """List this tenant's active brand kits (default kit first; GET /v1/brand-kits)."""
        return make_client().brand_kits()

    @server.tool()
    def get_brand_kit(kit_id: Annotated[str, Field(description="Brand kit UUID.")]) -> dict:
        """Get one tenant-owned brand kit by UUID (GET /v1/brand-kits/{kit_id})."""
        return make_client().brand_kit(_validate_uuid(kit_id, "kit_id"))

    @server.tool()
    def get_default_brand_kit() -> dict:
        """Get this tenant's default brand kit (GET /v1/brand-kits/default)."""
        return make_client().default_brand_kit()

    @server.tool()
    def create_brand_kit(
        name: Annotated[str, Field(min_length=1, max_length=120, description="Brand kit display name.")],
        slug: Annotated[str | None, Field(max_length=80, description="Optional URL-safe slug.")] = None,
        is_default: Annotated[bool, Field(description="Mark as this tenant's default brand kit.")] = False,
        colors: Annotated[
            dict | None,
            Field(
                description=(
                    "Optional caption colors/typography object: primary_text_color, stroke_color, box_color, "
                    "highlight_color, font_size, stroke_width, y_ratio."
                )
            ),
        ] = None,
    ) -> dict:
        """Create a tenant brand kit (POST /v1/brand-kits). Upload logo/font/intro/outro with upload_brand_kit_*."""
        return make_client().create_brand_kit(name, slug=slug, is_default=is_default, colors=colors)

    @server.tool()
    def update_brand_kit(
        kit_id: Annotated[str, Field(description="Brand kit UUID.")],
        name: Annotated[str | None, Field(min_length=1, max_length=120)] = None,
        slug: Annotated[str | None, Field(max_length=80)] = None,
        is_default: bool | None = None,
        colors: dict | None = None,
        logo_position: Literal["top-left", "top-right", "bottom-left", "bottom-right", "top-center"] | None = None,
        logo_opacity: Annotated[float | None, Field(ge=0.05, le=1.0)] = None,
        logo_scale_width_ratio: Annotated[float | None, Field(ge=0.05, le=0.40)] = None,
        logo_margin_px: Annotated[int | None, Field(ge=0, le=240)] = None,
        clear_logo: bool = False,
        clear_font: bool = False,
        clear_intro: bool = False,
        clear_outro: bool = False,
    ) -> dict:
        """Update brand kit metadata, caption colors, logo placement, or clear stored assets."""
        return make_client().update_brand_kit(
            _validate_uuid(kit_id, "kit_id"),
            name=name,
            slug=slug,
            is_default=is_default,
            colors=colors,
            logo_position=logo_position,
            logo_opacity=logo_opacity,
            logo_scale_width_ratio=logo_scale_width_ratio,
            logo_margin_px=logo_margin_px,
            clear_logo=clear_logo,
            clear_font=clear_font,
            clear_intro=clear_intro,
            clear_outro=clear_outro,
        )

    @server.tool()
    def delete_brand_kit(kit_id: Annotated[str, Field(description="Brand kit UUID.")]) -> dict:
        """Soft-delete a tenant-owned brand kit and unlink its stored assets (DELETE /v1/brand-kits/{id})."""
        return make_client().delete_brand_kit(_validate_uuid(kit_id, "kit_id"))

    @server.tool()
    def upload_brand_kit_logo(
        kit_id: Annotated[str, Field(description="Brand kit UUID.")],
        file_path: Annotated[str, Field(description="Local path to a PNG, WebP, or JPEG logo image.")],
        position: Literal["top-left", "top-right", "bottom-left", "bottom-right", "top-center"] = "top-right",
        opacity: Annotated[float, Field(ge=0.05, le=1.0)] = 0.85,
        scale_width_ratio: Annotated[float, Field(ge=0.05, le=0.40)] = 0.18,
        margin_px: Annotated[int, Field(ge=0, le=240)] = 48,
    ) -> dict:
        """Upload or replace a brand kit's RGBA logo watermark (PUT /v1/brand-kits/{id}/logo)."""
        return make_client().upload_brand_kit_logo(
            _validate_uuid(kit_id, "kit_id"),
            _existing_file(file_path),
            position=position,
            opacity=opacity,
            scale_width_ratio=scale_width_ratio,
            margin_px=margin_px,
        )

    @server.tool()
    def upload_brand_kit_font(
        kit_id: Annotated[str, Field(description="Brand kit UUID.")],
        file_path: Annotated[str, Field(description="Local path to a .ttf or .otf caption font file.")],
    ) -> dict:
        """Upload or replace a brand kit's custom caption font (PUT /v1/brand-kits/{id}/font)."""
        return make_client().upload_brand_kit_font(
            _validate_uuid(kit_id, "kit_id"),
            _existing_file(file_path),
        )

    @server.tool()
    def upload_brand_kit_intro(
        kit_id: Annotated[str, Field(description="Brand kit UUID.")],
        file_path: Annotated[str, Field(description="Local path to a 0.5s..15s MP4/MOV/WebM/MKV intro clip.")],
    ) -> dict:
        """Upload or replace a brand kit's intro bumper clip (PUT /v1/brand-kits/{id}/intro)."""
        return make_client().upload_brand_kit_intro(
            _validate_uuid(kit_id, "kit_id"),
            _existing_file(file_path),
        )

    @server.tool()
    def upload_brand_kit_outro(
        kit_id: Annotated[str, Field(description="Brand kit UUID.")],
        file_path: Annotated[str, Field(description="Local path to a 0.5s..15s MP4/MOV/WebM/MKV outro clip.")],
    ) -> dict:
        """Upload or replace a brand kit's outro bumper clip (PUT /v1/brand-kits/{id}/outro)."""
        return make_client().upload_brand_kit_outro(
            _validate_uuid(kit_id, "kit_id"),
            _existing_file(file_path),
        )

    # ---------- Auto B-roll compositor (VS-08-003) ----------

    @server.tool()
    def list_broll_layouts() -> list[dict]:
        """List supported B-roll layouts and user-facing aliases (cover, split 50/50, PiP, rounded)."""
        return make_client().broll_layouts()

    @server.tool()
    def plan_broll_inserts(
        upload_id: Annotated[str, Field(description="Ready uploaded talking-head video UUID.")],
        frequency: Annotated[int, Field(ge=0, le=100, description="Target B-roll coverage percentage (0-100).")] = 40,
        default_layout: Annotated[
            str,
            Field(
                description=(
                    "Default layout: cover/full, split/split_50_50/split-50, split-35, pip/pip-br, pip-tr, rounded."
                )
            ),
        ] = "cover",
        layout_cycle: Annotated[
            list[str] | None, Field(max_length=20, description="Optional per-insert layout cycle across auto slots.")
        ] = None,
        slot_ms: Annotated[int, Field(ge=1000, le=4000, description="Target slot duration in milliseconds.")] = 2400,
        manual_inserts: Annotated[
            list[dict] | None,
            Field(
                max_length=50,
                description="Optional manual insert specs ({start_ms, end_ms, query, layout, asset_upload_id}).",
            ),
        ] = None,
        words: Annotated[
            list[dict] | None,
            Field(max_length=10000, description="Optional transcript word timings ({text, start_ms, end_ms})."),
        ] = None,
    ) -> dict:
        """Dry-run B-roll planning over an uploaded video without queuing a render job."""
        return make_client().plan_broll(
            _validate_uuid(upload_id, "upload_id"),
            frequency=frequency,
            default_layout=default_layout,
            layout_cycle=layout_cycle,
            slot_ms=slot_ms,
            manual_inserts=manual_inserts,
            words=words,
        )

    @server.tool()
    def create_broll_job(
        upload_id: Annotated[str, Field(description="Ready uploaded talking-head video UUID.")],
        frequency: Annotated[int, Field(ge=0, le=100, description="Target B-roll coverage percentage (0-100).")] = 40,
        default_layout: Annotated[
            str,
            Field(
                description=(
                    "Default layout: cover/full, split/split_50_50/split-50, split-35, pip/pip-br, pip-tr, rounded."
                )
            ),
        ] = "cover",
        layout_cycle: Annotated[
            list[str] | None, Field(max_length=20, description="Optional per-insert layout cycle across auto slots.")
        ] = None,
        slot_ms: Annotated[int, Field(ge=1000, le=4000, description="Target slot duration in milliseconds.")] = 2400,
        manual_inserts: Annotated[
            list[dict] | None,
            Field(
                max_length=50,
                description="Optional manual insert specs ({start_ms, end_ms, query, layout, asset_upload_id}).",
            ),
        ] = None,
        words: Annotated[
            list[dict] | None,
            Field(max_length=10000, description="Optional transcript word timings ({text, start_ms, end_ms})."),
        ] = None,
        captions: Annotated[
            list[dict] | None,
            Field(max_length=2000, description="Optional canonical Caption cues to burn over the composite."),
        ] = None,
        burn_captions: Annotated[
            bool, Field(description="Burn word-timed captions when words or captions are supplied.")
        ] = True,
        enable_procedural_fallback: Annotated[
            bool, Field(description="Synthesize offline procedural B-roll when library and stock have no match.")
        ] = True,
        width: Annotated[int, Field(ge=240, le=4096, description="Output width (even pixels, default 1080).")] = 1080,
        height: Annotated[int, Field(ge=240, le=4096, description="Output height (even pixels, default 1920).")] = 1920,
        fps: Annotated[int, Field(ge=12, le=60, description="Output FPS (default 30).")] = 30,
        idempotency_key: Annotated[str | None, Field(max_length=128)] = None,
    ) -> dict:
        """Queue an uploaded-footage auto/manual B-roll compositing job with full timeline provenance."""
        return make_client().create_broll_job(
            _validate_uuid(upload_id, "upload_id"),
            frequency=frequency,
            default_layout=default_layout,
            layout_cycle=layout_cycle,
            slot_ms=slot_ms,
            manual_inserts=manual_inserts,
            words=words,
            captions=captions,
            burn_captions=burn_captions,
            enable_procedural_fallback=enable_procedural_fallback,
            width=width,
            height=height,
            fps=fps,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def get_broll_manifest(
        job_id: Annotated[str, Field(description="Succeeded B-roll or captioning job UUID.")],
    ) -> dict:
        """Read every B-roll asset inserted into a finished job, including layout, SHA-256, and provenance."""
        return make_client().broll_manifest(_validate_uuid(job_id, "job_id"))

    # ---------- team workspaces, members, invites, sessions, OIDC SSO ----------

    @server.tool()
    def get_team_workspace() -> dict:
        """Get current workspace summary: role, member/invite/session counts, and OIDC status."""
        return make_client().team_workspace()

    @server.tool()
    def list_team_members() -> list[dict]:
        """List all members and roles in the current workspace (GET /v1/team/members)."""
        return make_client().team_members()

    @server.tool()
    def get_team_member(user_id: str) -> dict:
        """Get one member of the current workspace by user UUID (GET /v1/team/members/{user_id})."""
        return make_client().team_member(_validate_uuid(user_id, "user_id"))

    @server.tool()
    def update_team_member_role(
        user_id: str,
        role: Literal["owner", "editor", "viewer"] | None = None,
        display_name: Annotated[str, Field(max_length=200)] | None = None,
    ) -> dict:
        """Update a workspace member's role or display name (owner only; PATCH /v1/team/members/{user_id})."""
        return make_client().update_team_member(
            _validate_uuid(user_id, "user_id"),
            role=role,
            display_name=display_name,
        )

    @server.tool()
    def remove_team_member(user_id: str) -> dict:
        """Remove a workspace member and revoke their sessions (owner only)."""
        return make_client().remove_team_member(_validate_uuid(user_id, "user_id"))

    @server.tool()
    def list_team_invites(
        status: Literal["pending", "accepted", "revoked", "expired"] | None = None,
    ) -> list[dict]:
        """List workspace email invites (owner only; GET /v1/team/invites)."""
        return make_client().team_invites(status=status)

    @server.tool()
    def get_team_invite(invite_id: str) -> dict:
        """Get one workspace email invite by UUID (owner only; GET /v1/team/invites/{invite_id})."""
        return make_client().team_invite(_validate_uuid(invite_id, "invite_id"))

    @server.tool()
    def revoke_team_invite(invite_id: str) -> dict:
        """Revoke a pending workspace invite (owner only; DELETE /v1/team/invites/{invite_id})."""
        return make_client().revoke_team_invite(_validate_uuid(invite_id, "invite_id"))

    @server.tool()
    def list_auth_sessions(
        user_id: str | None = None,
        include_revoked: bool = False,
    ) -> list[dict]:
        """List active server-side sessions in the current workspace (GET /v1/auth/sessions)."""
        uid = _validate_uuid(user_id, "user_id") if user_id is not None else None
        return make_client().auth_sessions(user_id=uid, include_revoked=include_revoked)

    @server.tool()
    def revoke_auth_session(session_id: str) -> dict:
        """Revoke a server-side session by UUID (DELETE /v1/auth/sessions/{session_id})."""
        return make_client().revoke_auth_session(_validate_uuid(session_id, "session_id"))

    @server.tool()
    def get_team_oidc_config() -> dict:
        """Read this workspace's OIDC SSO configuration without secrets (owner only; GET /v1/team/sso/oidc)."""
        return make_client().team_oidc_config()

    # ---------- Repeatable Playwright demo capture (VS-12-006) ----------

    @server.tool()
    def demo_capture_fixture(
        seed: Annotated[int, Field(ge=0, le=2**31 - 1)] = 42,
    ) -> dict:
        """Build a deterministic synthetic demo capture fixture (POST /v1/demo-captures/fixture)."""
        return make_client().demo_capture_fixture(seed=seed)

    @server.tool()
    def demo_capture_script(
        seed: Annotated[int, Field(ge=0, le=2**31 - 1)] = 42,
        plan: dict | None = None,
        step_duration_ms: Annotated[int, Field(ge=500, le=15_000)] = 2000,
    ) -> dict:
        """Generate a Playwright .mjs runner from a synthetic demo plan (POST /v1/demo-captures/script)."""
        return make_client().demo_capture_script(seed=seed, plan=plan, step_duration_ms=step_duration_ms)

    @server.tool()
    def demo_capture_run(
        seed: Annotated[int, Field(ge=0, le=2**31 - 1)] = 42,
        plan: dict | None = None,
        run_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
        | None = None,
        step_duration_ms: Annotated[int, Field(ge=500, le=15_000)] = 2000,
        render_landscape: bool = True,
        safe_margin_px: Annotated[int, Field(ge=0, le=240)] = 48,
    ) -> dict:
        """Run a synthetic demo capture, provenance timeline, and 9:16 render (POST /v1/demo-captures/runs)."""
        return make_client().demo_capture_run(
            seed=seed,
            plan=plan,
            run_id=run_id,
            step_duration_ms=step_duration_ms,
            render_landscape=render_landscape,
            safe_margin_px=safe_margin_px,
        )

    @server.tool()
    def list_demo_capture_runs(
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[dict]:
        """List demo capture runs for the authenticated tenant (GET /v1/demo-captures/runs)."""
        return make_client().demo_capture_runs(limit=limit, offset=offset)

    @server.tool()
    def get_demo_capture_run(
        run_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")],
    ) -> dict:
        """Inspect one owned demo capture run and its artifacts (GET /v1/demo-captures/runs/{run_id})."""
        return make_client().demo_capture_get_run(run_id)

    @server.tool()
    def get_demo_capture_timeline(
        run_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")],
        variant: Literal["vertical", "landscape"] = "vertical",
    ) -> dict:
        """Read canonical Timeline JSON with provenance (GET /v1/demo-captures/runs/{run_id}/timeline)."""
        return make_client().demo_capture_timeline(run_id, variant=variant)

    @server.tool()
    def get_demo_capture_verify(
        run_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")],
    ) -> dict:
        """Read ffprobe/audio/caption/framing verification report (GET /v1/demo-captures/runs/{run_id}/verify)."""
        return make_client().demo_capture_verify(run_id)

    # ---------- General research sources & originality checks (VS-12-005) ----------

    @server.tool()
    def fetch_research_sources(
        url: Annotated[str, Field(min_length=8, max_length=2048)],
        kind: Literal["web_page", "feed"] = "web_page",
        allowed_domains: list[str] | None = None,
        channel_id: str | None = None,
        source_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
        max_bytes: Annotated[int, Field(ge=1024, le=10_000_000)] | None = None,
        max_redirects: Annotated[int, Field(ge=0, le=5)] | None = None,
        timeout_s: Annotated[float, Field(gt=0.0, le=60.0)] | None = None,
        max_entries: Annotated[int, Field(ge=1, le=100)] | None = None,
    ) -> dict:
        """Fetch an approved web page or RSS/Atom feed with SSRF/limit guards (POST /v1/research/sources/fetch)."""
        validated_channel = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().fetch_research_sources(
            url,
            kind=kind,
            allowed_domains=allowed_domains,
            channel_id=validated_channel,
            source_id=source_id,
            max_bytes=max_bytes,
            max_redirects=max_redirects,
            timeout_s=timeout_s,
            max_entries=max_entries,
        )

    @server.tool()
    def list_research_sources(
        channel_id: str | None = None,
        kind: Literal["web_page", "feed_entry"] | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[dict]:
        """List stored tenant research sources (GET /v1/research/sources)."""
        validated_channel = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().list_research_sources(
            channel_id=validated_channel,
            kind=kind,
            limit=limit,
            offset=offset,
        )

    @server.tool()
    def get_research_source(
        source_ref: Annotated[str, Field(min_length=1, max_length=128)],
    ) -> dict:
        """Show one stored research source with body, checksum, and retrieval time (GET /v1/research/sources/{ref})."""
        return make_client().get_research_source(source_ref)

    @server.tool()
    def delete_research_source(
        source_ref: Annotated[str, Field(min_length=1, max_length=128)],
    ) -> dict:
        """Delete a stored research source (DELETE /v1/research/sources/{ref})."""
        return make_client().delete_research_source(source_ref)

    @server.tool()
    def verify_research_claims(
        claims: list[dict],
        source_ids: list[str] | None = None,
        sources: list[dict] | None = None,
        strict: bool = False,
    ) -> dict:
        """Verify claim-to-source links with excerpts, checksums, and fetched time (POST /v1/research/claims/verify)."""
        return make_client().verify_research_claims(
            claims,
            source_ids=source_ids,
            sources=sources,
            strict=strict,
        )

    @server.tool()
    def check_research_originality(
        title: Annotated[str, Field(min_length=1, max_length=500)],
        script_body: Annotated[str, Field(min_length=1, max_length=50_000)],
        hook: Annotated[str, Field(max_length=1000)] = "",
        claims: list[str] | None = None,
        channel_id: str | None = None,
        history_limit: Annotated[int, Field(ge=1, le=500)] | None = None,
        history: list[dict] | None = None,
        source_ids: list[str] | None = None,
        sources: list[dict] | None = None,
        thresholds: dict | None = None,
        strict: bool = False,
    ) -> dict:
        """Check script originality vs channel history and source bodies (POST /v1/research/originality/check)."""
        validated_channel = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().check_research_originality(
            title=title,
            script_body=script_body,
            hook=hook,
            claims=claims,
            channel_id=validated_channel,
            history_limit=history_limit,
            history=history,
            source_ids=source_ids,
            sources=sources,
            thresholds=thresholds,
            strict=strict,
        )

    # ---------- Multi-speaker podcast/dialogue & AI news scripts (VS-10-011) ----------

    @server.tool()
    def list_dialogue_voices() -> dict:
        """List valid speaker voices and default speaker presets for multi-speaker dialogue and news scripts."""
        return make_client().dialogue_voices()

    @server.tool()
    def create_dialogue(
        topic: Annotated[str, Field(min_length=3, max_length=500, description="Topic or headline (3-500 chars).")],
        mode: Annotated[
            Literal["dialogue", "news"],
            Field(description="'dialogue' for multi-speaker podcast/dialogue or 'news' for source-cited AI news."),
        ] = "dialogue",
        title: Annotated[
            str | None, Field(min_length=3, max_length=500, description="Optional title override.")
        ] = None,
        speakers: Annotated[
            list[dict] | None,
            Field(description="Speaker specs: [{id, name, voice, speed?, role?, consent_attestation?}]."),
        ] = None,
        turns: Annotated[
            list[dict] | None,
            Field(description="Ordered turns: [{speaker, text, visual_note?, pause_ms?, source_ids?}]."),
        ] = None,
        markup: Annotated[
            str | None,
            Field(
                max_length=6000, description="Optional 'Speaker: line' dialogue markup (mutually exclusive with turns)."
            ),
        ] = None,
        sources: Annotated[
            list[dict] | None,
            Field(description="Public https news sources: [{title, url, publisher, published_at?, summary?}]."),
        ] = None,
        feed_urls: Annotated[
            list[str] | None,
            Field(description="1-5 public https RSS/Atom feed URLs to fetch news sources from."),
        ] = None,
        turn_count: Annotated[
            int | None,
            Field(ge=2, le=12, description="Target turn count when server generates the script (2-12)."),
        ] = None,
    ) -> dict:
        """Create a multi-speaker podcast/dialogue script or source-cited AI news script without charging quota."""
        return make_client().create_dialogue(
            topic,
            mode=mode,
            title=title,
            speakers=speakers,
            turns=turns,
            markup=markup,
            sources=sources,
            feed_urls=feed_urls,
            turn_count=turn_count,
        )

    @server.tool()
    def list_dialogues(
        mode: Annotated[
            Literal["dialogue", "news"] | None, Field(description="Optional filter: dialogue or news.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Max dialogue scripts to return (1-100).")] = 50,
    ) -> list:
        """List saved dialogue and AI news scripts for this tenant, newest first."""
        return make_client().dialogues(mode=mode, limit=limit)

    @server.tool()
    def get_dialogue(dialogue_id: Annotated[str, Field(description="Dialogue script UUID.")]) -> dict:
        """Read one dialogue/news script with its speakers, turns, sources, and cited description."""
        return make_client().dialogue(_validate_uuid(dialogue_id, "dialogue_id"))

    @server.tool()
    def update_dialogue(
        dialogue_id: Annotated[str, Field(description="Dialogue script UUID.")],
        title: Annotated[str | None, Field(min_length=3, max_length=500, description="Updated title.")] = None,
        speakers: Annotated[list[dict] | None, Field(description="Updated speaker specs.")] = None,
        turns: Annotated[list[dict] | None, Field(description="Updated dialogue turns.")] = None,
        markup: Annotated[str | None, Field(max_length=6000, description="Updated 'Speaker: line' markup.")] = None,
        sources: Annotated[list[dict] | None, Field(description="Updated public https sources.")] = None,
    ) -> dict:
        """Edit a dialogue/news script before rendering (recomputes source-citing description)."""
        return make_client().update_dialogue(
            _validate_uuid(dialogue_id, "dialogue_id"),
            title=title,
            speakers=speakers,
            turns=turns,
            markup=markup,
            sources=sources,
        )

    @server.tool()
    def delete_dialogue(dialogue_id: Annotated[str, Field(description="Dialogue script UUID to delete.")]) -> dict:
        """Delete a dialogue/news script. Any rendered video job is kept."""
        did = _validate_uuid(dialogue_id, "dialogue_id")
        make_client().delete_dialogue(did)
        return {"deleted": True, "dialogue_id": did}

    @server.tool()
    def render_dialogue(
        dialogue_id: Annotated[str, Field(description="Dialogue script UUID to render.")],
        template: Annotated[str | None, Field(description="Template id from list_templates.")] = None,
        transition: Annotated[str | None, Field(description="Transition id from list_transitions.")] = None,
        effects: Annotated[bool | None, Field(description="Enable template effects pack.")] = None,
        visuals: Annotated[Literal["ai", "stock"] | None, Field(description="Visual source: 'ai' or 'stock'.")] = None,
        caption_style: Annotated[str | None, Field(description="Caption style id from list_caption_styles.")] = None,
        caption_font: Annotated[str | None, Field(description="Caption font UUID from list_caption_fonts.")] = None,
        caption_emoji: Annotated[bool | None, Field(description="Show keyword emojis.")] = None,
        show_speaker_labels: Annotated[
            bool | None, Field(description="Prefix captions with the active speaker's name (default true).")
        ] = None,
    ) -> dict:
        """Render a dialogue or AI news script into a multi-speaker MP4 video job (202). Charges render quota."""
        return make_client().render_dialogue(
            _validate_uuid(dialogue_id, "dialogue_id"),
            template=template,
            transition=transition,
            effects=effects,
            visuals=visuals,
            caption_style=caption_style,
            caption_font=_validate_uuid(caption_font, "caption_font") if caption_font is not None else None,
            caption_emoji=caption_emoji,
            show_speaker_labels=show_speaker_labels,
        )

    # ---------- Motion-graphics scenes (VS-10-009) ----------

    @server.tool()
    def list_motion_graphics_templates() -> dict:
        """List bundled motion-graphics templates (kinetic_text, diagram, charts, filmstyles, pixelfx)."""
        return make_client().list_motion_graphics_templates()

    @server.tool()
    def get_motion_graphics_template(template_id: str) -> dict:
        """Show schema, variants, and example spec for one motion-graphics template."""
        return make_client().get_motion_graphics_template(template_id)

    @server.tool()
    def validate_motion_graphics_spec(spec: dict) -> dict:
        """Validate a motion-graphics scene spec without saving it (POST /v1/motion-graphics/validate)."""
        return make_client().validate_motion_graphics_spec(spec)

    @server.tool()
    def create_motion_graphics_scene(
        name: Annotated[str, Field(min_length=1, max_length=128)],
        spec: dict,
        description: Annotated[str | None, Field(max_length=500)] = None,
    ) -> dict:
        """Create a tenant-scoped motion-graphics scene (POST /v1/motion-graphics/scenes)."""
        return make_client().create_motion_graphics_scene(name, spec, description=description)

    @server.tool()
    def list_motion_graphics_scenes(
        template: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[dict]:
        """List saved motion-graphics scenes owned by this tenant (GET /v1/motion-graphics/scenes)."""
        return make_client().list_motion_graphics_scenes(template=template, limit=limit)

    @server.tool()
    def get_motion_graphics_scene(scene_id: str) -> dict:
        """Get one tenant-owned motion-graphics scene (GET /v1/motion-graphics/scenes/{id})."""
        return make_client().get_motion_graphics_scene(_validate_uuid(scene_id, "scene_id"))

    @server.tool()
    def update_motion_graphics_scene(
        scene_id: str,
        name: Annotated[str | None, Field(min_length=1, max_length=128)] = None,
        description: Annotated[str | None, Field(max_length=500)] = None,
        spec: dict | None = None,
    ) -> dict:
        """Update a saved motion-graphics scene (PATCH /v1/motion-graphics/scenes/{id})."""
        return make_client().update_motion_graphics_scene(
            _validate_uuid(scene_id, "scene_id"),
            name=name,
            description=description,
            spec=spec,
        )

    @server.tool()
    def delete_motion_graphics_scene(scene_id: str) -> dict:
        """Delete a tenant-owned motion-graphics scene and its rendered artifacts."""
        sid = _validate_uuid(scene_id, "scene_id")
        make_client().delete_motion_graphics_scene(sid)
        return {"id": sid, "deleted": True}

    @server.tool()
    def preview_motion_graphics_scene(
        scene_id: str,
        t_s: Annotated[float | None, Field(ge=0.0, le=60.0)] = None,
        include_png_b64: bool = False,
    ) -> dict:
        """Render a single PNG preview frame of a saved motion-graphics scene."""
        return make_client().preview_motion_graphics_scene(
            _validate_uuid(scene_id, "scene_id"),
            t_s=t_s,
            include_png_b64=include_png_b64,
        )

    @server.tool()
    def render_motion_graphics_scene(
        scene_id: str,
        renderer: Literal["auto", "pillow", "chromium"] | None = None,
        audio_cue: Literal["auto", "whoosh", "pop", "hit", "typewriter", "ui_click", "riser", "silent"] | None = None,
    ) -> dict:
        """Render a saved motion-graphics scene to an H.264+AAC MP4 verified by ffprobe."""
        return make_client().render_motion_graphics_scene(
            _validate_uuid(scene_id, "scene_id"),
            renderer=renderer,
            audio_cue=audio_cue,
        )

    # ---------- Example gallery & remixable sample projects (VS-09-006) ----------

    @server.tool()
    def list_gallery_samples(
        category: str | None = None,
        template_id: str | None = None,
    ) -> list[dict]:
        """List curated first-party Video Studio gallery samples with provenance (GET /v1/gallery/samples)."""
        return make_client().gallery_samples(category=category, template_id=template_id)

    @server.tool()
    def get_gallery_sample(sample_id: str) -> dict:
        """Inspect one curated first-party gallery sample with scenes, script, and provenance."""
        return make_client().gallery_sample(_validate_slug_id(sample_id, "sample_id"))

    @server.tool()
    def prefill_gallery_sample(
        sample_id: str,
        topic: Annotated[str, Field(min_length=3, max_length=240)] | None = None,
        template: str | None = None,
        voice: str | None = None,
    ) -> dict:
        """Build a 'Use this' prefill payload (topic, template, voice, script, scenes, provenance) from a sample."""
        return make_client().gallery_prefill(
            _validate_slug_id(sample_id, "sample_id"),
            topic=topic,
            template=template,
            voice=voice,
        )

    @server.tool()
    def create_gallery_remix(
        sample_id: str,
        title: Annotated[str, Field(min_length=1, max_length=140)] | None = None,
        topic: Annotated[str, Field(min_length=3, max_length=240)] | None = None,
        template: str | None = None,
        voice: str | None = None,
        script: Annotated[str, Field(min_length=1, max_length=10000)] | None = None,
    ) -> dict:
        """Create a tenant-isolated remix draft prefilled from a gallery sample (POST /v1/gallery/remixes)."""
        return make_client().create_gallery_remix(
            _validate_slug_id(sample_id, "sample_id"),
            title=title,
            topic=topic,
            template=template,
            voice=voice,
            script=script,
        )

    @server.tool()
    def list_gallery_remixes() -> list[dict]:
        """List remix drafts owned by the authenticated tenant (GET /v1/gallery/remixes)."""
        return make_client().gallery_remixes()

    @server.tool()
    def get_gallery_remix(remix_id: str) -> dict:
        """Inspect one owned remix draft; another tenant's remix returns 404 (GET /v1/gallery/remixes/{id})."""
        return make_client().gallery_remix(_validate_identifier(remix_id, "remix_id"))

    @server.tool()
    def update_gallery_remix(
        remix_id: str,
        title: Annotated[str, Field(min_length=1, max_length=140)] | None = None,
        topic: Annotated[str, Field(min_length=3, max_length=240)] | None = None,
        template: str | None = None,
        voice: str | None = None,
        script: Annotated[str, Field(min_length=1, max_length=10000)] | None = None,
    ) -> dict:
        """Update an owned remix draft (PATCH /v1/gallery/remixes/{id})."""
        return make_client().update_gallery_remix(
            _validate_identifier(remix_id, "remix_id"),
            title=title,
            topic=topic,
            template=template,
            voice=voice,
            script=script,
        )

    @server.tool()
    def delete_gallery_remix(remix_id: str) -> dict:
        """Delete an owned remix draft and its artifacts (DELETE /v1/gallery/remixes/{id})."""
        return make_client().delete_gallery_remix(_validate_identifier(remix_id, "remix_id"))

    @server.tool()
    def render_gallery_remix(remix_id: str) -> dict:
        """Render an owned remix draft to a verified 1080x1920 H.264+AAC MP4 (POST /v1/gallery/remixes/{id}/render)."""
        return make_client().render_gallery_remix(_validate_identifier(remix_id, "remix_id"))

    @server.tool()
    def get_gallery_remix_verify(remix_id: str) -> dict:
        """Return verification & provenance report for an owned rendered remix (GET /v1/gallery/remixes/{id}/verify)."""
        return make_client().gallery_remix_verify(_validate_identifier(remix_id, "remix_id"))

    from video_studio import mcp_clip_sourcing, mcp_integrations

    mcp_integrations.register(server, make_client)
    mcp_clip_sourcing.register(server, make_client, _validate_uuid)
    # ---------- Trend & idea research / Intel (VS-09-008) ----------

    @server.tool()
    def research_trends(
        queries: Annotated[list[str], Field(min_length=1, max_length=5)],
        per_query: Annotated[int, Field(ge=1, le=50)] = 25,
        min_views: Annotated[int, Field(ge=0)] = 10_000,
        shorts: Literal["include", "exclude", "only"] = "include",
        max_topics: Annotated[int, Field(ge=1, le=50)] = 10,
        channel_id: str | None = None,
    ) -> dict:
        """Suggest topics from official YouTube Data API v3 search with source attribution (POST /v1/intel/trends)."""
        cid = _validate_uuid(channel_id, "channel_id") if channel_id is not None else None
        return make_client().intel_trends_create(
            queries,
            per_query=per_query,
            min_views=min_views,
            shorts=shorts,
            max_topics=max_topics,
            channel_id=cid,
        )

    @server.tool()
    def list_trend_reports() -> list[dict]:
        """List saved trend and topic suggestion reports for this tenant (GET /v1/intel/trends)."""
        return make_client().intel_trends_list()

    @server.tool()
    def get_trend_report(report_id: str) -> dict:
        """Inspect one saved trend report with source-attributed topic suggestions (GET /v1/intel/trends/{id})."""
        return make_client().intel_trends_get(_validate_uuid(report_id, "report_id"))

    @server.tool()
    def delete_trend_report(report_id: str) -> dict:
        """Delete one saved trend research report (DELETE /v1/intel/trends/{id})."""
        rid = _validate_uuid(report_id, "report_id")
        make_client().intel_trends_delete(rid)
        return {"deleted": True, "report_id": rid}

    @server.tool()
    def discover_outliers(
        queries: Annotated[list[str], Field(min_length=1, max_length=5)],
        per_query: Annotated[int, Field(ge=1, le=50)] = 25,
        min_views: Annotated[int, Field(ge=0)] = 100_000,
        shorts: Literal["include", "exclude", "only"] = "include",
    ) -> dict:
        """Discover YouTube videos outperforming channel median via YouTube Data API v3 (POST /v1/intel/outliers)."""
        return make_client().intel_outliers_create(
            queries,
            per_query=per_query,
            min_views=min_views,
            shorts=shorts,
        )

    @server.tool()
    def list_outlier_reports() -> list[dict]:
        """List saved YouTube outlier discovery reports for this tenant (GET /v1/intel/outliers)."""
        return make_client().intel_outliers_list()

    @server.tool()
    def get_outlier_report(report_id: str) -> dict:
        """Inspect one saved YouTube outlier discovery report (GET /v1/intel/outliers/{id})."""
        return make_client().intel_outliers_get(_validate_uuid(report_id, "report_id"))

    @server.tool()
    def delete_outlier_report(report_id: str) -> dict:
        """Delete one saved YouTube outlier discovery report (DELETE /v1/intel/outliers/{id})."""
        rid = _validate_uuid(report_id, "report_id")
        make_client().intel_outliers_delete(rid)
        return {"deleted": True, "report_id": rid}

    @server.tool()
    def inspect_reference_video(url: Annotated[str, Field(min_length=1, max_length=2048)]) -> dict:
        """Inspect a YouTube reference video's metadata, stats, and parsed chapters (GET /v1/intel/reference)."""
        return make_client().intel_reference(url)

    @server.tool()
    def get_research_quota() -> dict:
        """Inspect this tenant's daily YouTube Data API quota usage and key source (GET /v1/intel/quota)."""
        return make_client().intel_quota()

    # ---------- free public tools & workspace promotion (VS-09-005) ----------

    @server.tool()
    def list_public_tools() -> dict:
        """List free public creator tools, rate limits, and media-rights policy (GET /v1/public-tools)."""
        return make_client().public_tools_catalog()

    @server.tool()
    def generate_public_script(
        topic: Annotated[str, Field(description="Video topic (3-300 characters; no third-party platform URLs).")],
        target_duration_s: Annotated[int, Field(description="Target duration in seconds (15-180).")] = 45,
        tone: Annotated[str, Field(description="Tone preset (bold, cinematic, minimal, calm, ...).")] = "bold",
        template_id: Annotated[str | None, Field(description="Optional explicit template id.")] = None,
        audience: Annotated[str, Field(description="Target audience description.")] = "general creators",
    ) -> dict:
        """Generate a structured 9:16 script with offline fallback (POST /v1/public-tools/script)."""
        return make_client().public_tool_script(
            topic,
            target_duration_s=target_duration_s,
            tone=tone,
            template_id=template_id,
            audience=audience,
        )

    @server.tool()
    def generate_public_hooks(
        topic: Annotated[str, Field(description="Video topic (3-300 characters; no third-party platform URLs).")],
        count: Annotated[int, Field(description="Number of <=3s hooks to generate (1-10).")] = 5,
        angles: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional subset of angles: curiosity_gap, contrarian, quantified_proof, "
                    "mistake_warning, story_open."
                )
            ),
        ] = None,
    ) -> dict:
        """Generate 1-10 multi-angle 3-second viral hooks with offline fallback (POST /v1/public-tools/hooks)."""
        return make_client().public_tool_hooks(topic, count=count, angles=angles)

    @server.tool()
    def check_public_safe_zones(
        overlay_boxes: Annotated[
            list[dict] | None,
            Field(description="Candidate overlay boxes [{label, x, y, width, height}] on a 1080x1920 9:16 canvas."),
        ] = None,
        image_path: Annotated[
            str | None,
            Field(description="Optional local PNG/JPEG frame path to scan for UI-chrome edge energy."),
        ] = None,
        platforms: Annotated[
            list[str] | None,
            Field(description="Platforms to check (tiktok, youtube_shorts, instagram_reels)."),
        ] = None,
        pixel_danger_threshold: Annotated[
            float,
            Field(description="Pixel edge-energy danger threshold (0..1, default 0.025)."),
        ] = 0.025,
    ) -> dict:
        """Check 9:16 overlays or frame pixels against platform chrome (POST /v1/public-tools/safe-zone/check)."""
        path = _existing_file(image_path) if image_path is not None else None
        return make_client().public_tool_safe_zone_check(
            overlay_boxes=overlay_boxes,
            image_path=path,
            platforms=platforms,
            pixel_danger_threshold=pixel_danger_threshold,
        )

    @server.tool()
    def convert_public_subtitles(
        payload: Annotated[str, Field(description="Raw SRT or WebVTT subtitle text.")],
        target_format: Annotated[str, Field(description="Target format: 'srt' or 'vtt'.")],
        source_format: Annotated[str, Field(description="Source format: 'auto', 'srt', or 'vtt'.")] = "auto",
    ) -> dict:
        """Validate and losslessly convert SRT <-> WebVTT subtitles (POST /v1/public-tools/subtitles/convert)."""
        return make_client().public_tool_convert_subtitles(
            payload,
            target_format=target_format,
            source_format=source_format,
        )

    @server.tool()
    def save_public_tool_artifact(
        tool_kind: Annotated[str, Field(description="Tool kind: script, hooks, safe_zone, or subtitles.")],
        title: Annotated[str, Field(description="Artifact title (1-160 characters).")],
        payload: Annotated[dict, Field(description="Tool output JSON object to save to this tenant's workspace.")],
        artifact_id: Annotated[str | None, Field(description="Optional safe artifact identifier.")] = None,
    ) -> dict:
        """Promote a public-tool output into the authenticated tenant workspace (POST /v1/public-tools/artifacts)."""
        aid = _validate_artifact_id(artifact_id, "artifact_id") if artifact_id is not None else None
        return make_client().save_public_tool_artifact(
            tool_kind=tool_kind,
            title=title,
            payload=payload,
            artifact_id=aid,
        )

    @server.tool()
    def list_public_tool_artifacts(
        tool_kind: Annotated[str | None, Field(description="Optional tool kind filter.")] = None,
    ) -> list[dict]:
        """List this tenant's saved public-tool artifacts (GET /v1/public-tools/artifacts)."""
        return make_client().list_public_tool_artifacts(tool_kind=tool_kind)

    @server.tool()
    def get_public_tool_artifact(
        artifact_id: Annotated[str, Field(description="Artifact identifier (e.g. pta_...).")],
    ) -> dict:
        """Fetch one tenant-owned public-tool artifact (GET /v1/public-tools/artifacts/{id}; 404 cross-tenant)."""
        return make_client().get_public_tool_artifact(_validate_artifact_id(artifact_id, "artifact_id"))

    @server.tool()
    def delete_public_tool_artifact(
        artifact_id: Annotated[str, Field(description="Artifact identifier (e.g. pta_...).")],
    ) -> dict:
        """Delete one tenant-owned public-tool artifact (DELETE /v1/public-tools/artifacts/{id}; 404 cross-tenant)."""
        return make_client().delete_public_tool_artifact(_validate_artifact_id(artifact_id, "artifact_id"))

    # ---------- Music videos with beat & lyric sync (VS-10-010) ----------

    @server.tool()
    def music_video_capabilities() -> dict:
        """Check librosa beat detection, ASR lyric sync, and licensed tracks (GET /v1/music-videos/capabilities)."""
        return make_client().music_video_capabilities()

    @server.tool()
    def list_music_videos(
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum items to return.")] = 50,
    ) -> list[dict]:
        """List this tenant's music video projects, newest first (GET /v1/music-videos)."""
        return make_client().list_music_videos(limit=limit)

    @server.tool()
    def create_music_video(
        title: Annotated[str, Field(min_length=2, max_length=500, description="Music video title.")],
        audio_media_id: Annotated[
            str | None, Field(description="Rights-attested music item UUID from POST /v1/media.")
        ] = None,
        licensed_track_id: Annotated[
            str | None, Field(description="Licensed track ID from the effects library.")
        ] = None,
        scene_media_ids: Annotated[
            list[str] | None, Field(description="Optional tenant media library image/clip UUIDs.")
        ] = None,
        fps: Annotated[int, Field(ge=12, le=60)] = 30,
        width: Annotated[int, Field(ge=240, le=4096)] = 1080,
        height: Annotated[int, Field(ge=240, le=4096)] = 1920,
        cut_every_n_beats: Annotated[int, Field(ge=1, le=32)] = 1,
        start_beat: Annotated[int, Field(ge=0, le=1000)] = 0,
        transition: str = "none",
        caption_style: str = "sweep",
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visuals: Literal["stock", "ai", "procedural"] = "stock",
        lyrics_language: str | None = None,
        max_duration_s: Annotated[float | None, Field(ge=1.0, le=600.0)] = None,
        sync_lyrics: bool = False,
    ) -> dict:
        """Create a beat-synced music video project using librosa beat cuts (POST /v1/music-videos)."""
        return make_client().create_music_video(
            title,
            audio_media_id=_validate_uuid(audio_media_id, "audio_media_id") if audio_media_id else None,
            licensed_track_id=licensed_track_id,
            scene_media_ids=[_validate_uuid(x, "scene_media_id") for x in scene_media_ids] if scene_media_ids else None,
            fps=fps,
            width=width,
            height=height,
            cut_every_n_beats=cut_every_n_beats,
            start_beat=start_beat,
            transition=transition,
            caption_style=caption_style,
            caption_font=_validate_uuid(caption_font, "caption_font") if caption_font else None,
            caption_emoji=caption_emoji,
            visuals=visuals,
            lyrics_language=lyrics_language,
            max_duration_s=max_duration_s,
            sync_lyrics=sync_lyrics,
        )

    @server.tool()
    def get_music_video(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
    ) -> dict:
        """Fetch one music video project with beat analysis, beat cuts, and lyrics (GET /v1/music-videos/{id})."""
        return make_client().get_music_video(_validate_uuid(music_video_id, "music_video_id"))

    @server.tool()
    def update_music_video(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
        title: str | None = None,
        scene_media_ids: list[str] | None = None,
        fps: Annotated[int | None, Field(ge=12, le=60)] = None,
        cut_every_n_beats: Annotated[int | None, Field(ge=1, le=32)] = None,
        start_beat: Annotated[int | None, Field(ge=0, le=1000)] = None,
        transition: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        visuals: Literal["stock", "ai", "procedural"] | None = None,
        lyrics_language: str | None = None,
        max_duration_s: Annotated[float | None, Field(ge=1.0, le=600.0)] = None,
    ) -> dict:
        """Update music video beat cadence, caption options, or scene visuals (PATCH /v1/music-videos/{id})."""
        return make_client().update_music_video(
            _validate_uuid(music_video_id, "music_video_id"),
            title=title,
            scene_media_ids=[_validate_uuid(x, "scene_media_id") for x in scene_media_ids]
            if scene_media_ids is not None
            else None,
            fps=fps,
            cut_every_n_beats=cut_every_n_beats,
            start_beat=start_beat,
            transition=transition,
            caption_style=caption_style,
            caption_font=_validate_uuid(caption_font, "caption_font") if caption_font else None,
            caption_emoji=caption_emoji,
            visuals=visuals,
            lyrics_language=lyrics_language,
            max_duration_s=max_duration_s,
        )

    @server.tool()
    def delete_music_video(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
    ) -> dict:
        """Delete a music video project (DELETE /v1/music-videos/{id})."""
        uid = _validate_uuid(music_video_id, "music_video_id")
        make_client().delete_music_video(uid)
        return {"deleted": True, "id": uid}

    @server.tool()
    def analyze_music_video(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
        fps: Annotated[int | None, Field(ge=12, le=60)] = None,
        cut_every_n_beats: Annotated[int | None, Field(ge=1, le=32)] = None,
        start_beat: Annotated[int | None, Field(ge=0, le=1000)] = None,
        sr: Annotated[int, Field(ge=8000, le=48000)] = 22050,
        hop_length: Annotated[int, Field(ge=64, le=4096)] = 512,
    ) -> dict:
        """Re-run librosa beat detection and rebuild frame-exact beat cuts (POST /v1/music-videos/{id}/analyze)."""
        return make_client().analyze_music_video(
            _validate_uuid(music_video_id, "music_video_id"),
            fps=fps,
            cut_every_n_beats=cut_every_n_beats,
            start_beat=start_beat,
            sr=sr,
            hop_length=hop_length,
        )

    @server.tool()
    def sync_music_video_lyrics(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
        language: str | None = None,
    ) -> dict:
        """Run ASR word-level lyric transcription on a music video (POST /v1/music-videos/{id}/sync-lyrics)."""
        return make_client().sync_music_video_lyrics(
            _validate_uuid(music_video_id, "music_video_id"),
            language=language,
        )

    @server.tool()
    def get_music_video_beats(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
    ) -> dict:
        """Fetch librosa beat analysis, beat cuts, and frame-alignment metrics (GET /v1/music-videos/{id}/beats)."""
        return make_client().music_video_beats(_validate_uuid(music_video_id, "music_video_id"))

    @server.tool()
    def get_music_video_lyrics(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
        export_format: Literal["json", "srt", "vtt"] = "json",
    ) -> dict:
        """Fetch ASR-timed lyric captions as JSON, SRT, or VTT (GET /v1/music-videos/{id}/lyrics)."""
        uid = _validate_uuid(music_video_id, "music_video_id")
        res = make_client().music_video_lyrics(uid, export_format=export_format)
        if isinstance(res, dict):
            return res
        return {"music_video_id": uid, "format": export_format, "content": res}

    @server.tool()
    def render_music_video(
        music_video_id: Annotated[str, Field(description="Music video UUID.")],
        fps: Annotated[int | None, Field(ge=12, le=60)] = None,
        cut_every_n_beats: Annotated[int | None, Field(ge=1, le=32)] = None,
        start_beat: Annotated[int | None, Field(ge=0, le=1000)] = None,
        transition: str | None = None,
        caption_style: str | None = None,
        caption_font: str | None = None,
        caption_emoji: bool | None = None,
        resync_lyrics: bool = False,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a beat-synced, ASR-captioned music video render job (POST /v1/music-videos/{id}/render)."""
        return make_client().render_music_video(
            _validate_uuid(music_video_id, "music_video_id"),
            fps=fps,
            cut_every_n_beats=cut_every_n_beats,
            start_beat=start_beat,
            transition=transition,
            caption_style=caption_style,
            caption_font=_validate_uuid(caption_font, "caption_font") if caption_font else None,
            caption_emoji=caption_emoji,
            resync_lyrics=resync_lyrics,
            idempotency_key=idempotency_key,
        )

    # ---------- Google Drive folder automation (VS-09-004) ----------

    @server.tool()
    def list_gdrive_connections() -> list[dict]:
        """List this tenant's Google Drive OAuth connections (metadata only, no tokens; GET /v1/gdrive/connections)."""
        return make_client().gdrive_connections()

    @server.tool()
    def get_gdrive_connection(
        connection_id: Annotated[str, Field(description="Google Drive connection ID.")],
    ) -> dict:
        """Fetch one tenant-owned Google Drive OAuth connection (GET /v1/gdrive/connections/{id})."""
        return make_client().gdrive_connection(_validate_identifier(connection_id, "connection_id"))

    @server.tool()
    def list_gdrive_watches() -> list[dict]:
        """List this tenant's watched Google Drive folder pairs (GET /v1/gdrive/watches)."""
        return make_client().gdrive_watches()

    @server.tool()
    def get_gdrive_watch(
        watch_id: Annotated[str, Field(description="Google Drive folder watch ID.")],
    ) -> dict:
        """Fetch one watched Google Drive folder pair (GET /v1/gdrive/watches/{id})."""
        return make_client().gdrive_watch(_validate_identifier(watch_id, "watch_id"))

    @server.tool()
    def create_gdrive_watch(
        connection_id: Annotated[str, Field(description="Owned Google Drive connection ID (drive.file scope).")],
        input_folder_id: Annotated[str, Field(description="Google Drive input folder ID.")],
        output_folder_id: Annotated[str, Field(description="Google Drive output folder ID (must differ from input).")],
        name: Annotated[str, Field(min_length=1, max_length=120)] = "Drive Watch",
        template: Annotated[str, Field(min_length=1, max_length=64)] = "bold",
        voice: Annotated[str | None, Field(description="Optional voice ID.")] = None,
        clips_count: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> dict:
        """Create a watched Google Drive input/output folder pair (POST /v1/gdrive/watches)."""
        return make_client().create_gdrive_watch(
            connection_id=_validate_identifier(connection_id, "connection_id"),
            input_folder_id=_validate_identifier(input_folder_id, "input_folder_id"),
            output_folder_id=_validate_identifier(output_folder_id, "output_folder_id"),
            name=name,
            template=template,
            voice=voice,
            clips_count=clips_count,
        )

    @server.tool()
    def update_gdrive_watch(
        watch_id: Annotated[str, Field(description="Google Drive folder watch ID.")],
        name: Annotated[str | None, Field(min_length=1, max_length=120)] = None,
        template: Annotated[str | None, Field(min_length=1, max_length=64)] = None,
        voice: Annotated[str | None, Field(description="Optional new voice ID.")] = None,
        clear_voice: bool = False,
        clips_count: Annotated[int | None, Field(ge=1, le=10)] = None,
        paused: bool | None = None,
    ) -> dict:
        """Update settings or paused state on a Google Drive folder watch (PATCH /v1/gdrive/watches/{id})."""
        return make_client().update_gdrive_watch(
            _validate_identifier(watch_id, "watch_id"),
            name=name,
            template=template,
            voice=voice,
            clear_voice=clear_voice,
            clips_count=clips_count,
            paused=paused,
        )

    @server.tool()
    def delete_gdrive_watch(
        watch_id: Annotated[str, Field(description="Google Drive folder watch ID.")],
    ) -> dict:
        """Delete a watched Google Drive folder pair (DELETE /v1/gdrive/watches/{id})."""
        return make_client().delete_gdrive_watch(_validate_identifier(watch_id, "watch_id"))

    @server.tool()
    def sync_gdrive_watch(
        watch_id: Annotated[str, Field(description="Google Drive folder watch ID.")],
        verify_remote_scopes: bool = False,
        rights_attested: bool = True,
        license_basis: Annotated[
            Literal["customer-owned", "cleared-commercial-license", "public-domain"],
            Field(description="Rights basis attested for ingested Drive videos."),
        ] = "customer-owned",
    ) -> dict:
        """Poll a watched Drive input folder and queue jobs (POST /v1/gdrive/watches/{id}/sync)."""
        return make_client().sync_gdrive_watch(
            _validate_identifier(watch_id, "watch_id"),
            verify_remote_scopes=verify_remote_scopes,
            rights_attested=rights_attested,
            license_basis=license_basis,
        )

    @server.tool()
    def list_gdrive_items(
        watch_id: Annotated[str | None, Field(description="Optional watch ID filter.")] = None,
    ) -> list[dict]:
        """List Google Drive sync items for this tenant (GET /v1/gdrive/items)."""
        clean_watch = _validate_identifier(watch_id, "watch_id") if watch_id is not None else None
        return make_client().gdrive_items(watch_id=clean_watch)

    @server.tool()
    def get_gdrive_item(
        item_id: Annotated[str, Field(description="Google Drive sync item ID.")],
    ) -> dict:
        """Fetch one tenant-owned Google Drive sync item (GET /v1/gdrive/items/{id})."""
        return make_client().gdrive_item(_validate_identifier(item_id, "item_id"))

    @server.tool()
    def writeback_gdrive_item(
        item_id: Annotated[str, Field(description="Google Drive sync item ID.")],
        approved: Annotated[
            bool,
            Field(description="Must be true: explicit approval required before uploading outputs to Google Drive."),
        ] = False,
        include_captions: bool = True,
        include_manifest_json: bool = False,
        verify_remote_scopes: bool = False,
    ) -> dict:
        """Upload succeeded job outputs to the Drive output folder (POST /v1/gdrive/items/{id}/writeback)."""
        return make_client().writeback_gdrive_item(
            _validate_identifier(item_id, "item_id"),
            approved=approved,
            include_captions=include_captions,
            include_manifest_json=include_manifest_json,
            verify_remote_scopes=verify_remote_scopes,
        )

    # ---------- consistent characters & photo-to-effect clips (VS-10-008) ----------

    @server.tool()
    def list_character_rigs() -> list:
        """List shipped commercial-safe VS-14 SVG character rigs (GET /v1/characters/rigs)."""
        return make_client().character_rigs()

    @server.tool()
    def list_characters() -> list:
        """List this tenant's consistent characters (GET /v1/characters)."""
        return make_client().characters()

    @server.tool()
    def get_character(character_id: Annotated[str, Field(description="Character UUID.")]) -> dict:
        """Inspect one tenant-owned consistent character (GET /v1/characters/{id})."""
        return make_client().character(_validate_uuid(character_id, "character_id"))

    @server.tool()
    def create_character(
        name: Annotated[str, Field(description="Display name for the character (1..120 chars).")],
        kind: Annotated[Literal["rig", "doodle", "photo_reference"], Field(description="Character kind.")] = "rig",
        slug: Annotated[str | None, Field(description="Optional URL-safe slug.")] = None,
        description: Annotated[str | None, Field(description="Character description.")] = None,
        appearance_notes: Annotated[str | None, Field(description="Appearance / wardrobe notes.")] = None,
        rig_id: Annotated[str | None, Field(description="Built-in rig id (bobbin, stilt, tuff) or 'custom'.")] = None,
        default_voice: Annotated[str | None, Field(description="Default TTS voice id.")] = None,
        depicts_real_person: Annotated[
            bool | None, Field(description="Whether the character depicts a real person (requires consent).")
        ] = None,
        consent_attestation: Annotated[
            dict | None, Field(description="Consent attestation {who, when, scope, confirmed: true}.")
        ] = None,
        rights_basis: Annotated[
            Literal["original", "customer-owned", "cleared-commercial-license", "public-domain"] | None,
            Field(description="Commercial rights basis."),
        ] = None,
    ) -> dict:
        """Create a tenant-owned consistent character (POST /v1/characters)."""
        return make_client().create_character(
            name,
            kind=kind,
            slug=slug,
            description=description,
            appearance_notes=appearance_notes,
            rig_id=rig_id,
            default_voice=default_voice,
            depicts_real_person=depicts_real_person,
            consent_attestation=consent_attestation,
            rights_basis=rights_basis,
        )

    @server.tool()
    def update_character(
        character_id: Annotated[str, Field(description="Character UUID.")],
        name: Annotated[str | None, Field(description="New display name.")] = None,
        description: Annotated[str | None, Field(description="Updated description.")] = None,
        appearance_notes: Annotated[str | None, Field(description="Updated appearance notes.")] = None,
        default_voice: Annotated[str | None, Field(description="Updated default TTS voice.")] = None,
        consent_attestation: Annotated[
            dict | None, Field(description="Updated consent attestation {who, when, scope, confirmed: true}.")
        ] = None,
    ) -> dict:
        """Update metadata or consent attestation on a tenant-owned character (PATCH /v1/characters/{id})."""
        return make_client().update_character(
            _validate_uuid(character_id, "character_id"),
            name=name,
            description=description,
            appearance_notes=appearance_notes,
            default_voice=default_voice,
            consent_attestation=consent_attestation,
        )

    @server.tool()
    def delete_character(character_id: Annotated[str, Field(description="Character UUID.")]) -> dict:
        """Soft-delete a tenant-owned character and unlink its files (DELETE /v1/characters/{id})."""
        return make_client().delete_character(_validate_uuid(character_id, "character_id"))

    @server.tool()
    def upload_character_reference(
        character_id: Annotated[str, Field(description="Character UUID.")],
        file_path: Annotated[str, Field(description="Local path to a PNG/JPEG/WebP reference photo.")],
        label: Annotated[str | None, Field(description="Optional label (e.g. front, profile).")] = None,
    ) -> dict:
        """Upload a verified PNG/JPEG/WebP reference photo for a character (PUT /v1/characters/{id}/references)."""
        return make_client().upload_character_reference(
            _validate_uuid(character_id, "character_id"),
            _existing_file(file_path),
            label=label,
        )

    @server.tool()
    def train_character(
        character_id: Annotated[str, Field(description="Character UUID.")],
        force: Annotated[bool, Field(description="Re-compile even if already trained with unchanged inputs.")] = False,
    ) -> dict:
        """Train/compile a character once into an immutable reusable identity pack (POST /v1/characters/{id}/train)."""
        return make_client().train_character(_validate_uuid(character_id, "character_id"), force=force)

    @server.tool()
    def create_character_job(
        character_id: Annotated[str, Field(description="Trained character UUID.")],
        topic: Annotated[str, Field(description="Video topic.")],
        template: Annotated[str, Field(description="Video template name.")] = "bold",
        script: Annotated[str | None, Field(description="Optional custom script.")] = None,
        voice: Annotated[str | None, Field(description="Optional TTS voice override.")] = None,
        speed: Annotated[float | None, Field(description="Optional narration speed.")] = None,
        idempotency_key: Annotated[str | None, Field(description="Optional Idempotency-Key header.")] = None,
    ) -> dict:
        """Queue a video job reusing a trained consistent character (POST /v1/jobs with character_id)."""
        return make_client().create_character_job(
            _validate_uuid(character_id, "character_id"),
            topic,
            template=template,
            script=script,
            voice=voice,
            speed=speed,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def list_photo_effect_presets() -> list:
        """List supported photo-to-effect presets and canonical motions (GET /v1/photo-effects/presets)."""
        return make_client().photo_effect_presets()

    @server.tool()
    def create_photo_effect(
        file_path: Annotated[str | None, Field(description="Local path to a PNG/JPEG/WebP image to animate.")] = None,
        character_id: Annotated[str | None, Field(description="Trained character UUID to animate.")] = None,
        source_media_id: Annotated[str | None, Field(description="Tenant media library image UUID.")] = None,
        effect: Annotated[
            str, Field(description="Effect preset id from list_photo_effect_presets.")
        ] = "ken_burns_zoom_in",
        duration_s: Annotated[float, Field(description="Clip duration in seconds (2..15).")] = 4.0,
        aspect: Annotated[
            Literal["vertical", "portrait45", "square", "landscape"], Field(description="Output aspect ratio.")
        ] = "vertical",
        fps: Annotated[int, Field(description="Output framerate (24 or 30).")] = 30,
        caption_text: Annotated[str | None, Field(description="Optional burned-in caption text.")] = None,
        depicts_real_person: Annotated[
            bool | None, Field(description="Whether photo depicts a real person (requires consent).")
        ] = None,
        consent_attestation: Annotated[
            dict | None, Field(description="Consent attestation {who, when, scope, confirmed: true}.")
        ] = None,
        rights_basis: Annotated[
            Literal["original", "customer-owned", "cleared-commercial-license", "public-domain"] | None,
            Field(description="Commercial rights basis."),
        ] = None,
    ) -> dict:
        """Render a photo-to-effect MP4 clip from one image, media item, or trained character."""
        c = make_client()
        if file_path is not None:
            return c.upload_photo_effect(
                _existing_file(file_path),
                effect=effect,
                duration_s=duration_s,
                aspect=aspect,
                fps=fps,
                caption_text=caption_text,
                depicts_real_person=True if depicts_real_person is None else depicts_real_person,
                consent_attestation=consent_attestation,
                rights_basis=rights_basis or "customer-owned",
            )
        return c.create_photo_effect(
            character_id=_validate_uuid(character_id, "character_id") if character_id else None,
            source_media_id=_validate_uuid(source_media_id, "source_media_id") if source_media_id else None,
            effect=effect,
            duration_s=duration_s,
            aspect=aspect,
            fps=fps,
            caption_text=caption_text,
            depicts_real_person=depicts_real_person,
            consent_attestation=consent_attestation,
            rights_basis=rights_basis,
        )

    @server.tool()
    def list_photo_effects() -> list:
        """List this tenant's rendered photo-to-effect clips (GET /v1/photo-effects)."""
        return make_client().photo_effects()

    @server.tool()
    def get_photo_effect(clip_id: Annotated[str, Field(description="Photo-effect clip UUID.")]) -> dict:
        """Inspect one tenant-owned photo-to-effect clip and its verification metadata (GET /v1/photo-effects/{id})."""
        return make_client().photo_effect(_validate_uuid(clip_id, "clip_id"))

    @server.tool()
    def delete_photo_effect(clip_id: Annotated[str, Field(description="Photo-effect clip UUID.")]) -> dict:
        """Soft-delete a tenant-owned photo-to-effect clip (DELETE /v1/photo-effects/{id})."""
        return make_client().delete_photo_effect(_validate_uuid(clip_id, "clip_id"))

    @server.tool()
    def get_longform_policy() -> dict:
        """Return this tenant plan's long-form 16:9 policy, max_video_seconds, and quotas (GET /v1/longform/policy)."""
        return make_client().longform_policy()

    @server.tool()
    def list_longform_templates() -> list[dict]:
        """List built-in 16:9 and custom long-form templates with plan duration caps (GET /v1/longform/templates)."""
        return make_client().longform_templates()

    @server.tool()
    def validate_longform_job(
        template: Annotated[str, Field(min_length=1, max_length=96)] = "landscape-explainer",
        orientation: Annotated[str | None, Field(max_length=24)] = "16:9",
        target_duration_s: Annotated[int | None, Field(ge=1, le=7200)] = None,
        script: Annotated[str | None, Field(max_length=40000)] = None,
    ) -> dict:
        """Dry-run validate a 16:9 long-form request against template and plan limits (POST /v1/longform/validate)."""
        payload: dict[str, Any] = {"template": template}
        if orientation is not None:
            payload["orientation"] = orientation
        if target_duration_s is not None:
            payload["target_duration_s"] = target_duration_s
        if script is not None:
            payload["script"] = script
        return make_client().longform_validate(payload)

    @server.tool()
    def create_longform_job(
        topic: Annotated[str, Field(min_length=3, max_length=500)],
        template: Annotated[str, Field(min_length=1, max_length=96)] = "landscape-explainer",
        orientation: Annotated[str | None, Field(max_length=24)] = "16:9",
        target_duration_s: Annotated[int | None, Field(ge=1, le=7200)] = None,
        script: Annotated[str | None, Field(max_length=40000)] = None,
        chapters: list[dict[str, Any]] | None = None,
        min_duration_s: Annotated[int | None, Field(ge=30, le=3600)] = None,
        fps: Literal[24, 25, 30, 60] = 30,
        idempotency_key: Annotated[str | None, Field(min_length=1, max_length=128)] = None,
    ) -> dict:
        """Queue a 16:9 long-form video job under template declarations and plan limits (POST /v1/longform/jobs)."""
        payload: dict[str, Any] = {"topic": topic, "template": template, "fps": fps}
        if orientation is not None:
            payload["orientation"] = orientation
        if target_duration_s is not None:
            payload["target_duration_s"] = target_duration_s
        if min_duration_s is not None:
            payload["min_duration_s"] = min_duration_s
        if script is not None:
            payload["script"] = script
        if chapters is not None:
            payload["chapters"] = chapters
        return make_client().longform_create_job(payload, idempotency_key=idempotency_key)

    @server.tool()
    def list_longform_jobs(
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        status: Literal["queued", "running", "succeeded", "failed", "cancelled"] | None = None,
    ) -> list[dict]:
        """List this tenant's long-form 16:9 jobs (GET /v1/longform/jobs)."""
        return make_client().longform_list_jobs(limit=limit, status=status)

    @server.tool()
    def get_longform_job(job_id: str) -> dict:
        """Inspect one tenant-owned long-form 16:9 job (GET /v1/longform/jobs/{job_id})."""
        return make_client().longform_get_job(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def cancel_longform_job(job_id: str) -> dict:
        """Cancel a queued or running long-form 16:9 job (POST /v1/longform/jobs/{job_id}/cancel)."""
        return make_client().longform_cancel_job(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def get_longform_verify(job_id: str) -> dict:
        """Read verify.json for a succeeded long-form 16:9 job (GET /v1/longform/jobs/{job_id}/verify)."""
        return make_client().longform_job_verify(_validate_uuid(job_id, "job_id"))

    @server.tool()
    def profile_reference(
        upload_id: str | None = None,
        media_url: Annotated[str | None, Field(min_length=1, max_length=2048)] = None,
        transcript: Annotated[str | None, Field(min_length=1, max_length=16_000)] = None,
        chapters: list[dict | float | int] | None = None,
        scene_threshold: Annotated[float | None, Field(gt=0.0, le=1.0)] = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a measured reference-profile job from an upload or URL (POST /v1/intel/reference-profiles)."""
        uid = _validate_uuid(upload_id, "upload_id") if upload_id is not None else None
        return make_client().intel_profile_create(
            upload_id=uid,
            media_url=media_url,
            transcript=transcript,
            chapters=chapters,
            scene_threshold=scene_threshold,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def list_reference_profiles(limit: Annotated[int, Field(ge=1, le=50)] = 20) -> list[dict]:
        """List completed measured reference profiles for this tenant (GET /v1/intel/reference-profiles)."""
        return make_client().intel_profiles_list(limit=limit)

    @server.tool()
    def get_reference_profile(profile_id: str) -> dict:
        """Inspect one measured reference profile (GET /v1/intel/reference-profiles/{profile_id})."""
        return make_client().intel_profile_get(_validate_uuid(profile_id, "profile_id"))

    @server.tool()
    def delete_reference_profile(profile_id: str) -> dict:
        """Delete one measured reference profile (DELETE /v1/intel/reference-profiles/{profile_id})."""
        pid = _validate_uuid(profile_id, "profile_id")
        make_client().intel_profile_delete(pid)
        return {"deleted": True, "profile_id": pid}

    @server.tool()
    def analyze_reference_format(
        reference_profile_id: str | None = None,
        transcript: Annotated[str | None, Field(min_length=1, max_length=16_000)] = None,
        url_or_id: Annotated[str | None, Field(min_length=1, max_length=2048)] = None,
    ) -> dict:
        """Extract a reusable FormatProfile from a reference profile or transcript (POST /v1/intel/format-profiles)."""
        rid = _validate_uuid(reference_profile_id, "reference_profile_id") if reference_profile_id is not None else None
        return make_client().intel_format_profile_create(
            reference_profile_id=rid,
            transcript=transcript,
            url_or_id=url_or_id,
        )

    @server.tool()
    def list_format_profiles(limit: Annotated[int, Field(ge=1, le=50)] = 20) -> list[dict]:
        """List saved format profiles for this tenant (GET /v1/intel/format-profiles)."""
        return make_client().intel_format_profiles_list(limit=limit)

    @server.tool()
    def get_format_profile(profile_id: str) -> dict:
        """Inspect one saved format profile (GET /v1/intel/format-profiles/{profile_id})."""
        return make_client().intel_format_profile_get(_validate_uuid(profile_id, "profile_id"))

    @server.tool()
    def measure_topic_demand(
        topics: Annotated[list[str], Field(min_length=1, max_length=5)],
        geo: str = "",
        timeframe: str = "today_3m",
    ) -> list[dict]:
        """Measure search demand and trend slope via the paid intel provider (POST /v1/intel/topic-demand)."""
        return make_client().intel_topic_demand(topics, geo=geo, timeframe=timeframe)

    @server.tool()
    def research_niche(
        niche: Annotated[str, Field(min_length=1, max_length=200)],
        seeds: list[str] | None = None,
        forbidden_topics: list[str] | None = None,
        language: str = "en",
    ) -> list[dict]:
        """Expand and rank niche topic candidates via the paid intel provider (POST /v1/intel/niche)."""
        return make_client().intel_niche_research(
            niche,
            seeds=seeds,
            forbidden_topics=forbidden_topics,
            language=language,
        )

    # ---------- Talking AI avatar presenters (VS-10-004) ----------

    @server.tool()
    def list_stock_avatars() -> list[dict]:
        """List commercially licensed stock talking avatars (GET /v1/avatars/stock)."""
        return make_client().list_stock_avatars()

    @server.tool()
    def get_stock_avatar(avatar_id: str) -> dict:
        """Fetch one stock talking avatar (GET /v1/avatars/stock/{avatar_id})."""
        return make_client().get_stock_avatar(_validate_slug_id(avatar_id, "avatar_id"))

    @server.tool()
    def list_avatar_providers() -> list[dict]:
        """List commercial lip-sync providers and tenant connection status (GET /v1/avatars/providers)."""
        return make_client().list_avatar_providers()

    @server.tool()
    def create_custom_avatar(
        name: Annotated[str, Field(min_length=1, max_length=120)],
        image_base64: Annotated[str, Field(min_length=16, max_length=15_000_000)],
        license_attestation: Annotated[str, Field(min_length=10, max_length=500)],
        consent_attestation: dict,
        description: Annotated[str, Field(max_length=500)] = "",
        voice_id: str | None = None,
        voice_consent_attestation: str | None = None,
        style_preset: str = "studio_neutral",
    ) -> dict:
        """Register a tenant-private custom avatar with recorded consent attestation (POST /v1/avatars/custom)."""
        return make_client().create_custom_avatar(
            name=name,
            image_base64=image_base64,
            license_attestation=license_attestation,
            consent_attestation=consent_attestation,
            description=description,
            voice_id=voice_id,
            voice_consent_attestation=voice_consent_attestation,
            style_preset=style_preset,
        )

    @server.tool()
    def list_custom_avatars(limit: Annotated[int, Field(ge=1, le=100)] = 50) -> list[dict]:
        """List this tenant's custom consented avatars (GET /v1/avatars/custom)."""
        return make_client().list_custom_avatars(limit=limit)

    @server.tool()
    def get_custom_avatar(avatar_id: str) -> dict:
        """Fetch one custom avatar (GET /v1/avatars/custom/{avatar_id})."""
        return make_client().get_custom_avatar(_validate_uuid(avatar_id, "avatar_id"))

    @server.tool()
    def delete_custom_avatar(avatar_id: str) -> dict:
        """Delete one custom avatar (DELETE /v1/avatars/custom/{avatar_id})."""
        return make_client().delete_custom_avatar(_validate_uuid(avatar_id, "avatar_id"))

    @server.tool()
    def create_avatar_scene(
        avatar_id: Annotated[str, Field(min_length=1, max_length=80)],
        title: Annotated[str, Field(min_length=1, max_length=200)],
        script: Annotated[str, Field(min_length=3, max_length=4000)],
        voice: str | None = None,
        voice_consent_attestation: str | None = None,
        speed: Annotated[float, Field(ge=0.7, le=1.3)] = 1.0,
        lipsync_provider: str = "native_lipsync",
        width: Annotated[int, Field(ge=240, le=2160)] = 1080,
        height: Annotated[int, Field(ge=240, le=3840)] = 1920,
        fps: Annotated[int, Field(ge=15, le=60)] = 30,
        background_color: str = "#111827",
        caption_style: str = "clean",
        watermark_text: str = "AI-GENERATED PRESENTER",
    ) -> dict:
        """Create a talking AI avatar presenter scene (POST /v1/avatars/scenes)."""
        return make_client().create_avatar_scene(
            avatar_id=avatar_id,
            title=title,
            script=script,
            voice=voice,
            voice_consent_attestation=voice_consent_attestation,
            speed=speed,
            lipsync_provider=lipsync_provider,
            width=width,
            height=height,
            fps=fps,
            background_color=background_color,
            caption_style=caption_style,
            watermark_text=watermark_text,
        )

    @server.tool()
    def list_avatar_scenes(
        avatar_id: str | None = None,
        status: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[dict]:
        """List this tenant's talking avatar scenes (GET /v1/avatars/scenes)."""
        return make_client().list_avatar_scenes(avatar_id=avatar_id, status=status, limit=limit)

    @server.tool()
    def get_avatar_scene(scene_id: str) -> dict:
        """Fetch one talking avatar scene (GET /v1/avatars/scenes/{scene_id})."""
        return make_client().get_avatar_scene(_validate_uuid(scene_id, "scene_id"))

    @server.tool()
    def update_avatar_scene(
        scene_id: str,
        avatar_id: str | None = None,
        title: str | None = None,
        script: str | None = None,
        voice: str | None = None,
        voice_consent_attestation: str | None = None,
        speed: float | None = None,
        lipsync_provider: str | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: int | None = None,
        background_color: str | None = None,
        caption_style: str | None = None,
        watermark_text: str | None = None,
    ) -> dict:
        """Update a talking avatar scene (PATCH /v1/avatars/scenes/{scene_id})."""
        return make_client().update_avatar_scene(
            _validate_uuid(scene_id, "scene_id"),
            avatar_id=avatar_id,
            title=title,
            script=script,
            voice=voice,
            voice_consent_attestation=voice_consent_attestation,
            speed=speed,
            lipsync_provider=lipsync_provider,
            width=width,
            height=height,
            fps=fps,
            background_color=background_color,
            caption_style=caption_style,
            watermark_text=watermark_text,
        )

    @server.tool()
    def delete_avatar_scene(scene_id: str) -> dict:
        """Delete a talking avatar scene (DELETE /v1/avatars/scenes/{scene_id})."""
        return make_client().delete_avatar_scene(_validate_uuid(scene_id, "scene_id"))

    @server.tool()
    def render_avatar_scene(
        scene_id: str,
        approve_external_provider: bool = False,
        async_job: bool = False,
    ) -> dict:
        """Render an avatar scene to MP4 with AI-generated disclosure (POST /v1/avatars/scenes/{scene_id}/render)."""
        return make_client().render_avatar_scene(
            _validate_uuid(scene_id, "scene_id"),
            approve_external_provider=approve_external_provider,
            async_job=async_job,
        )

    @server.tool()
    def get_avatar_scene_disclosure(scene_id: str) -> dict:
        """Inspect AI-generated disclosure & provenance metadata (GET /v1/avatars/scenes/{scene_id}/disclosure)."""
        return make_client().get_avatar_scene_disclosure(_validate_uuid(scene_id, "scene_id"))

    # --- Voice Studio: cloning, design, and voice changer (VS-10-006) ---

    @server.tool()
    def list_voice_studio_models(
        capability: Annotated[str | None, Field(description="Optional filter: clone | design | change.")] = None,
    ) -> dict:
        """List commercial-licensed voice cloning, design, and changer models (GET /v1/voice-studio/models)."""
        return make_client().voice_studio_models(capability=capability)

    @server.tool()
    def get_voice_consent_phrase(
        speaker_name: Annotated[
            str | None, Field(description="Optional account holder name for the consent phrase.")
        ] = None,
    ) -> dict:
        """Fetch the required account-holder consent phrase challenge (GET /v1/voice-studio/consent-phrase)."""
        return make_client().voice_consent_phrase(speaker_name=speaker_name)

    @server.tool()
    def list_custom_voices(
        kind: Annotated[str | None, Field(description="Optional filter: cloned | designed.")] = None,
    ) -> list[dict]:
        """List this tenant's private cloned and designed voices (GET /v1/voice-studio/voices)."""
        return make_client().list_custom_voices(kind=kind)

    @server.tool()
    def get_custom_voice(
        voice_id: Annotated[str, Field(description="Custom voice UUID or custom:<uuid>.")],
    ) -> dict:
        """Inspect one tenant-private custom voice (GET /v1/voice-studio/voices/{voice_id})."""
        return make_client().get_custom_voice(voice_id)

    @server.tool()
    def clone_voice(
        name: Annotated[str, Field(description="Display name for the cloned voice.")],
        sample_upload_id: Annotated[
            str, Field(description="Ready audio upload UUID of the account holder's voice sample.")
        ],
        consent_attestation: Annotated[
            dict,
            Field(
                description="Account-holder consent attestation object: attested, is_account_holder, speaker_name, "
                "rights_holder, statement, consent_phrase_id, consent_recording_upload_id, recorded_transcript."
            ),
        ],
        description: Annotated[str, Field(description="Optional notes for this voice.")] = "",
        language: Annotated[str, Field(description="Language code (default en-us).")] = "en-us",
        model_id: Annotated[
            str | None, Field(description="Commercial cloning model ID (default openvoice-v2).")
        ] = None,
        voicebox_profile_id: Annotated[str | None, Field(description="Optional Voicebox profile ID.")] = None,
    ) -> dict:
        """Clone the account holder's voice with a recorded consent phrase (POST /v1/voice-studio/voices/clone)."""
        return make_client().clone_voice(
            name=name,
            sample_upload_id=_validate_uuid(sample_upload_id, "sample_upload_id"),
            consent_attestation=consent_attestation,
            description=description,
            language=language,
            model_id=model_id,
            voicebox_profile_id=voicebox_profile_id,
        )

    @server.tool()
    def design_voice(
        name: Annotated[str, Field(description="Display name for the designed voice.")],
        description: Annotated[str, Field(description="Text description of vocal traits (>=10 chars).")],
        language: Annotated[str | None, Field(description="Optional language code override.")] = None,
        model_id: Annotated[
            str | None, Field(description="Commercial design model ID (default kokoro-design).")
        ] = None,
        gender: Annotated[str | None, Field(description="Optional gender trait: female | male | neutral.")] = None,
        age_group: Annotated[
            str | None, Field(description="Optional age group: young_adult | adult | middle_aged | mature.")
        ] = None,
        accent: Annotated[str | None, Field(description="Optional accent trait.")] = None,
        tone: Annotated[str | None, Field(description="Optional tone trait.")] = None,
        pitch_semitones: Annotated[float | None, Field(description="Pitch shift (-6.0..6.0 semitones).")] = None,
        pace: Annotated[float | None, Field(description="Pace multiplier (0.7..1.3).")] = None,
        warmth: Annotated[float | None, Field(description="Warmth (0.0..1.0).")] = None,
    ) -> dict:
        """Design a commercial synthetic voice from a text description (POST /v1/voice-studio/voices/design)."""
        return make_client().design_voice(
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

    @server.tool()
    def update_custom_voice(
        voice_id: Annotated[str, Field(description="Custom voice UUID or custom:<uuid>.")],
        name: Annotated[str | None, Field(description="Optional new name.")] = None,
        description: Annotated[str | None, Field(description="Optional new description.")] = None,
        pitch_semitones: Annotated[float | None, Field(description="Optional pitch shift (-6.0..6.0).")] = None,
        pace: Annotated[float | None, Field(description="Optional pace (0.7..1.3).")] = None,
        warmth: Annotated[float | None, Field(description="Optional warmth (0.0..1.0).")] = None,
    ) -> dict:
        """Update a tenant-private custom voice (PATCH /v1/voice-studio/voices/{voice_id})."""
        return make_client().update_custom_voice(
            voice_id,
            name=name,
            description=description,
            pitch_semitones=pitch_semitones,
            pace=pace,
            warmth=warmth,
        )

    @server.tool()
    def delete_custom_voice(
        voice_id: Annotated[str, Field(description="Custom voice UUID or custom:<uuid> to permanently delete.")],
    ) -> dict:
        """Delete a tenant-private custom voice and scrub its files (DELETE /v1/voice-studio/voices/{voice_id})."""
        return make_client().delete_custom_voice(voice_id)

    @server.tool()
    def synthesize_custom_voice(
        voice_id: Annotated[str, Field(description="Custom voice UUID or custom:<uuid>.")],
        text: Annotated[str, Field(description="Text to synthesize (1-2000 chars).")],
        speed: Annotated[float | None, Field(description="Optional speed multiplier (0.7..1.3).")] = None,
    ) -> dict:
        """Synthesize watermarked speech with a custom voice (POST /v1/voice-studio/voices/{voice_id}/synthesize)."""
        return make_client().synthesize_custom_voice(voice_id, text=text, speed=speed)

    @server.tool()
    def change_voice(
        source_upload_id: Annotated[str, Field(description="Ready audio or video upload UUID.")],
        target_voice_id: Annotated[
            str, Field(description="Target voice ID (custom:<uuid>, voicebox:<id>, or Kokoro).")
        ],
        consent_attestation: Annotated[
            dict,
            Field(description="Mandatory consent attestation: attested=true, speaker_name, rights_holder, statement."),
        ],
        model_id: Annotated[
            str | None, Field(description="Commercial voice-changer model ID (default openvoice-v2).")
        ] = None,
        pitch_shift_semitones: Annotated[
            float | None, Field(description="Optional pitch shift override (-6.0..6.0).")
        ] = None,
    ) -> dict:
        """Convert the voice track of an uploaded audio/video file (POST /v1/voice-studio/change)."""
        return make_client().change_voice(
            source_upload_id=_validate_uuid(source_upload_id, "source_upload_id"),
            target_voice_id=target_voice_id,
            consent_attestation=consent_attestation,
            model_id=model_id,
            pitch_shift_semitones=pitch_shift_semitones,
        )

    @server.tool()
    def list_voice_changes(
        limit: Annotated[int, Field(description="Maximum runs to return (1-200).")] = 50,
    ) -> list[dict]:
        """List this tenant's voice-changer conversion runs (GET /v1/voice-studio/changes)."""
        return make_client().list_voice_changes(limit=limit)

    @server.tool()
    def get_voice_change(
        run_id: Annotated[str, Field(description="Voice change run UUID.")],
    ) -> dict:
        """Inspect one voice-changer conversion run (GET /v1/voice-studio/changes/{run_id})."""
        return make_client().get_voice_change(_validate_uuid(run_id, "run_id"))

    @server.tool()
    def delete_voice_change(
        run_id: Annotated[str, Field(description="Voice change run UUID to delete.")],
    ) -> dict:
        """Delete a voice-changer conversion run and its output file (DELETE /v1/voice-studio/changes/{run_id})."""
        return make_client().delete_voice_change(_validate_uuid(run_id, "run_id"))

    # ---------- Custom avatar of yourself (VS-10-005) ----------

    @server.tool()
    def get_self_avatar_consent_template() -> dict:
        """Get consent template and recording rules for a self-avatar (GET /v1/self-avatars/consent-template)."""
        return make_client().self_avatar_consent_template()

    @server.tool()
    def create_self_avatar(
        name: Annotated[str, Field(min_length=1, max_length=120)],
        account_holder_name: Annotated[str, Field(min_length=2, max_length=120)],
        spoken_statement: Annotated[str, Field(min_length=10, max_length=1000)],
        rights_confirmation: Annotated[str, Field(min_length=10, max_length=500)],
        recorded_at: Annotated[str, Field(min_length=10, max_length=64)],
        account_holder_confirmed: bool = True,
        consent_method: str = "recorded_audio_statement",
        source_video_upload_id: str | None = None,
        source_video_base64: str | None = None,
        source_video_filename: str | None = None,
        consent_recording_upload_id: str | None = None,
        consent_recording_base64: str | None = None,
        consent_recording_filename: str | None = None,
        description: str = "",
        default_voice: str = "af_bella",
        voice_consent_attestation: str | None = None,
        style_preset: str = "studio_clean",
        watermark_text: str = "AI-GENERATED SELF-AVATAR",
    ) -> dict:
        """Enroll a self-avatar from recorded video and recorded consent statement (POST /v1/self-avatars)."""
        if source_video_upload_id is not None:
            source_video_upload_id = _validate_uuid(source_video_upload_id, "source_video_upload_id")
        if consent_recording_upload_id is not None:
            consent_recording_upload_id = _validate_uuid(consent_recording_upload_id, "consent_recording_upload_id")
        _validate_choice(
            consent_method,
            ("recorded_audio_statement", "recorded_video_statement"),
            "consent_method",
        )
        return make_client().create_self_avatar(
            name=name,
            description=description,
            source_video_upload_id=source_video_upload_id,
            source_video_base64=source_video_base64,
            source_video_filename=source_video_filename,
            consent_recording_upload_id=consent_recording_upload_id,
            consent_recording_base64=consent_recording_base64,
            consent_recording_filename=consent_recording_filename,
            consent_attestation={
                "account_holder_name": account_holder_name,
                "account_holder_confirmed": account_holder_confirmed,
                "spoken_statement": spoken_statement,
                "recorded_at": recorded_at,
                "rights_confirmation": rights_confirmation,
                "consent_method": consent_method,
            },
            default_voice=default_voice,
            voice_consent_attestation=voice_consent_attestation,
            style_preset=style_preset,
            watermark_text=watermark_text,
        )

    @server.tool()
    def list_self_avatars(limit: Annotated[int, Field(ge=1, le=100)] = 50) -> list[dict]:
        """List this tenant's custom self-avatars (GET /v1/self-avatars)."""
        return make_client().list_self_avatars(limit=limit)

    @server.tool()
    def get_self_avatar(avatar_id: str) -> dict:
        """Inspect one custom self-avatar (GET /v1/self-avatars/{avatar_id})."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        return make_client().get_self_avatar(aid)

    @server.tool()
    def update_self_avatar(
        avatar_id: str,
        name: str | None = None,
        description: str | None = None,
        default_voice: str | None = None,
        voice_consent_attestation: str | None = None,
        style_preset: str | None = None,
        watermark_text: str | None = None,
    ) -> dict:
        """Update mutable defaults on one custom self-avatar (PATCH /v1/self-avatars/{avatar_id})."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        return make_client().update_self_avatar(
            aid,
            name=name,
            description=description,
            default_voice=default_voice,
            voice_consent_attestation=voice_consent_attestation,
            style_preset=style_preset,
            watermark_text=watermark_text,
        )

    @server.tool()
    def delete_self_avatar(avatar_id: str) -> dict:
        """Permanently delete a self-avatar, recordings, and all renders (DELETE /v1/self-avatars/{id})."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        return make_client().delete_self_avatar(aid)

    @server.tool()
    def get_self_avatar_consent(avatar_id: str) -> dict:
        """Inspect recorded consent attestation and hashes (GET /v1/self-avatars/{avatar_id}/consent)."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        return make_client().get_self_avatar_consent(aid)

    @server.tool()
    def render_self_avatar(
        avatar_id: str,
        title: Annotated[str, Field(min_length=2, max_length=200)],
        script: Annotated[str, Field(min_length=5, max_length=4000)],
        voice: str | None = None,
        voice_consent_attestation: str | None = None,
        speed: Annotated[float, Field(ge=0.7, le=1.3)] = 1.0,
        lipsync_provider: str = "native_self_lipsync",
        width: Annotated[int, Field(ge=360, le=2160)] = 1080,
        height: Annotated[int, Field(ge=360, le=3840)] = 1920,
        fps: Annotated[int, Field(ge=24, le=60)] = 30,
        background_color: str = "#111827",
        caption_style: str = "clean",
        watermark_text: str | None = None,
    ) -> dict:
        """Render a talking-head MP4 with AI disclosure and provenance (POST /v1/self-avatars/{id}/renders)."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        return make_client().render_self_avatar(
            aid,
            title=title,
            script=script,
            voice=voice,
            voice_consent_attestation=voice_consent_attestation,
            speed=speed,
            lipsync_provider=lipsync_provider,
            width=width,
            height=height,
            fps=fps,
            background_color=background_color,
            caption_style=caption_style,
            watermark_text=watermark_text,
        )

    @server.tool()
    def list_self_avatar_renders(avatar_id: str, limit: Annotated[int, Field(ge=1, le=100)] = 50) -> list[dict]:
        """List renders for one custom self-avatar (GET /v1/self-avatars/{avatar_id}/renders)."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        return make_client().list_self_avatar_renders(aid, limit=limit)

    @server.tool()
    def get_self_avatar_render(avatar_id: str, render_id: str) -> dict:
        """Inspect one self-avatar render (GET /v1/self-avatars/{avatar_id}/renders/{render_id})."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        rid = _validate_uuid(render_id, "render_id")
        return make_client().get_self_avatar_render(aid, rid)

    @server.tool()
    def get_self_avatar_render_provenance(avatar_id: str, render_id: str) -> dict:
        """Inspect AI disclosure and provenance for one render (GET /v1/self-avatars/{id}/renders/{rid}/provenance)."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        rid = _validate_uuid(render_id, "render_id")
        return make_client().get_self_avatar_render_provenance(aid, rid)

    @server.tool()
    def delete_self_avatar_render(avatar_id: str, render_id: str) -> dict:
        """Delete one self-avatar render and its artifacts (DELETE /v1/self-avatars/{id}/renders/{rid})."""
        aid = _validate_uuid(avatar_id, "avatar_id")
        rid = _validate_uuid(render_id, "render_id")
        return make_client().delete_self_avatar_render(aid, rid)

    # ---------- AI music generation (/v1/music/*, VS-10-007) ----------

    @server.tool()
    def list_music_models() -> dict:
        """List verified commercial-use AI music models, licenses, and tenant quota (GET /v1/music/models)."""
        return make_client().music_models()

    @server.tool()
    def estimate_music(
        prompt: Annotated[str, Field(min_length=3, max_length=600, description="Original instrumental music prompt.")],
        model_id: str = "procedural-music-v1",
        duration_s: Annotated[int, Field(ge=5, le=300)] = 15,
        mood: Literal["upbeat", "calm", "cinematic", "energetic", "dark", "ambient", "corporate", "lofi"] = "upbeat",
        genre: Literal[
            "electronic", "ambient", "cinematic", "lofi", "acoustic", "pop", "synthwave", "corporate"
        ] = "electronic",
        bpm: Annotated[int | None, Field(ge=60, le=200)] = None,
    ) -> dict:
        """Validate prompt/model license and estimate AI music cost and quota (POST /v1/music/estimate)."""
        return make_client().estimate_music(
            prompt,
            model_id=model_id,
            duration_s=duration_s,
            mood=mood,
            genre=genre,
            bpm=bpm,
        )

    @server.tool()
    def generate_music_track(
        prompt: Annotated[str, Field(min_length=3, max_length=600, description="Original instrumental music prompt.")],
        title: Annotated[str | None, Field(max_length=200)] = None,
        model_id: str = "procedural-music-v1",
        duration_s: Annotated[int, Field(ge=5, le=300)] = 15,
        mood: Literal["upbeat", "calm", "cinematic", "energetic", "dark", "ambient", "corporate", "lofi"] = "upbeat",
        genre: Literal[
            "electronic", "ambient", "cinematic", "lofi", "acoustic", "pop", "synthwave", "corporate"
        ] = "electronic",
        bpm: Annotated[int | None, Field(ge=60, le=200)] = None,
        seed: Annotated[int | None, Field(ge=0, le=2147483647)] = None,
        approve_paid: bool = False,
        save_to_library: bool = True,
        idempotency_key: Annotated[str | None, Field(max_length=128)] = None,
    ) -> dict:
        """Generate a commercial-licensed original instrumental AI music track (POST /v1/music/tracks)."""
        return make_client().generate_music_track(
            prompt,
            title=title,
            model_id=model_id,
            duration_s=duration_s,
            mood=mood,
            genre=genre,
            bpm=bpm,
            seed=seed,
            approve_paid=approve_paid,
            save_to_library=save_to_library,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def list_music_tracks(
        model_id: str | None = None,
        mood: Literal["upbeat", "calm", "cinematic", "energetic", "dark", "ambient", "corporate", "lofi"] | None = None,
        genre: Literal["electronic", "ambient", "cinematic", "lofi", "acoustic", "pop", "synthwave", "corporate"]
        | None = None,
        q: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[dict]:
        """List generated AI music tracks belonging to the authenticated tenant (GET /v1/music/tracks)."""
        return make_client().music_tracks(model_id=model_id, mood=mood, genre=genre, q=q, limit=limit, offset=offset)

    @server.tool()
    def get_music_track(track_id: Annotated[str, Field(description="Music track UUID.")]) -> dict:
        """Inspect metadata, commercial license, and provenance of one AI music track (GET /v1/music/tracks/{id})."""
        return make_client().music_track(_validate_uuid(track_id, "track_id"))

    @server.tool()
    def download_music_track(
        track_id: Annotated[str, Field(description="Music track UUID.")],
        dest_path: Annotated[str, Field(description="Local file path where the verified WAV should be written.")],
    ) -> dict:
        """Download the verified WAV audio bytes of an owned AI music track (GET /v1/music/tracks/{id}/audio)."""
        tid = _validate_uuid(track_id, "track_id")
        target = Path(dest_path).expanduser()
        saved = make_client().download_music_track(tid, target)
        return {"track_id": tid, "path": str(saved), "size_bytes": saved.stat().st_size}

    @server.tool()
    def save_music_track_to_library(track_id: Annotated[str, Field(description="Music track UUID.")]) -> dict:
        """Register an owned AI music track in the Tenant Media Library (POST /v1/music/tracks/{id}/save-to-library)."""
        return make_client().save_music_track_to_library(_validate_uuid(track_id, "track_id"))

    @server.tool()
    def render_video_with_music_track(
        track_id: Annotated[str, Field(description="Music track UUID.")],
        topic: Annotated[str, Field(min_length=3, max_length=500, description="Video topic.")],
        template: str | None = None,
        script: str | None = None,
        voice: str | None = None,
        visuals: str | None = None,
        music_gain_db: Annotated[float, Field(ge=-48.0, le=0.0)] = -18.0,
        music_duck: bool = True,
        idempotency_key: Annotated[str | None, Field(max_length=128)] = None,
    ) -> dict:
        """Queue a 9:16 render job with this AI music track as music bed (POST /v1/music/tracks/{id}/render)."""
        return make_client().render_music_track(
            _validate_uuid(track_id, "track_id"),
            topic,
            template=template,
            script=script,
            voice=voice,
            visuals=visuals,
            music_gain_db=music_gain_db,
            music_duck=music_duck,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def delete_music_track(track_id: Annotated[str, Field(description="Music track UUID.")]) -> dict:
        """Delete an owned AI music track and its stored bytes (DELETE /v1/music/tracks/{id})."""
        return make_client().delete_music_track(_validate_uuid(track_id, "track_id"))

    # ---------- owner-attested YouTube & social link imports (VS-09-007) ----------

    @server.tool()
    def list_link_import_platforms() -> dict:
        """List supported YouTube/social link-import platforms, rights policy, and tenant plan limits."""
        return make_client().link_import_platforms()

    @server.tool()
    def inspect_link_import(url: Annotated[str, Field(min_length=1, max_length=2048)]) -> dict:
        """Validate a video link against HTTPS, SSRF public-IP, and platform rules without downloading."""
        return make_client().link_import_inspect(url)

    @server.tool()
    def create_link_import(
        url: Annotated[str, Field(min_length=1, max_length=2048)],
        rights_attested: bool,
        rights_statement: Annotated[str, Field(min_length=10, max_length=1000)],
        attested_by: Annotated[str, Field(min_length=1, max_length=160)],
        license_basis: Literal["owner", "authorized-license", "public-domain", "creative-commons"] = "owner",
        attested_at: str | None = None,
        attribution: str | None = None,
        filename: str | None = None,
        create_project: bool = False,
        name: str | None = None,
        folder: str = "/",
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a rights-attested YouTube or social video link import (POST /v1/link-imports)."""
        return make_client().link_import_create(
            url,
            rights_attested=rights_attested,
            rights_statement=rights_statement,
            attested_by=attested_by,
            license_basis=license_basis,
            attested_at=attested_at,
            attribution=attribution,
            filename=filename,
            create_project=create_project,
            name=name,
            folder=folder,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def list_link_imports(
        status: Literal["queued", "running", "succeeded", "failed", "cancelled"] | None = None,
        platform: Literal[
            "youtube",
            "tiktok",
            "instagram",
            "x",
            "vimeo",
            "linkedin",
            "reddit",
            "twitch",
            "facebook",
            "direct",
        ]
        | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[dict]:
        """List this tenant's link imports, newest first (GET /v1/link-imports)."""
        return make_client().link_imports(status=status, platform=platform, limit=limit)

    @server.tool()
    def get_link_import(import_id: str) -> dict:
        """Inspect one tenant-owned link import (GET /v1/link-imports/{id})."""
        return make_client().link_import(_validate_uuid(import_id, "import_id"))

    @server.tool()
    def get_link_import_provenance(import_id: str) -> dict:
        """Inspect stored rights attestation statement and canonical provenance for a link import."""
        return make_client().link_import_provenance(_validate_uuid(import_id, "import_id"))

    @server.tool()
    def caption_link_import(
        import_id: str,
        style: str | None = None,
        aspect: Literal["9:16", "4:5", "1:1", "16:9", "original"] | None = None,
        hook_text: str | None = None,
        language: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Queue a 9:16 captioned render job from a succeeded link import, propagating its provenance."""
        captions = {
            k: v
            for k, v in {"style": style, "aspect": aspect, "hook_text": hook_text, "language": language}.items()
            if v is not None
        }
        return make_client().link_import_caption(
            _validate_uuid(import_id, "import_id"),
            captions=captions or None,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def delete_link_import(import_id: str) -> dict:
        """Soft-delete one tenant-owned link import (DELETE /v1/link-imports/{id})."""
        iid = _validate_uuid(import_id, "import_id")
        make_client().link_import_delete(iid)
        return {"deleted": True, "import_id": iid}

    # ---------- Storyboard / Production Timeline ----------

    @server.tool()
    def get_storyboard_schema() -> dict:
        """Return the published Draft 2020-12 JSON Schema for Storyboard v1 (GET /v1/schemas/storyboard/1)."""
        return make_client().storyboard_schema()

    @server.tool()
    def create_storyboard(spec: dict) -> dict:
        """Create a validated Storyboard v1 planning document (POST /v1/storyboards; starts awaiting_approval)."""
        return make_client().storyboard_create(spec)

    @server.tool()
    def draft_storyboard(
        title: Annotated[str, Field(min_length=1, max_length=200)],
        brief: Annotated[str | None, Field(min_length=3, max_length=5000)] = None,
        script: Annotated[str | None, Field(min_length=20, max_length=5000)] = None,
        canvas: list[int] | None = None,
        fps: Annotated[int, Field(ge=12, le=60)] = 30,
        target_duration_ms: Annotated[int | None, Field(ge=1000, le=1_800_000)] = None,
        speaker: Annotated[str, Field(min_length=1, max_length=120)] = "Narrator",
        caption_style: Annotated[str, Field(min_length=1, max_length=64)] = "bounce",
        music_bpm: Annotated[float, Field(ge=40.0, le=240.0)] = 116.0,
        duck_to_pct: Annotated[float, Field(ge=0.0, le=100.0)] = 25.0,
    ) -> dict:
        """Draft a scene-by-scene Storyboard from a brief or script (POST /v1/storyboards/draft; zero paid calls)."""
        return make_client().storyboard_draft(
            title=title,
            brief=brief,
            script=script,
            canvas=canvas,
            fps=fps,
            target_duration_ms=target_duration_ms,
            speaker=speaker,
            caption_style=caption_style,
            music_bpm=music_bpm,
            duck_to_pct=duck_to_pct,
        )

    @server.tool()
    def import_storyboard(
        content: Annotated[str, Field(min_length=10)],
        fmt: Literal["md", "csv"] = "md",
        title: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
        canvas: list[int] | None = None,
        fps: Annotated[int, Field(ge=12, le=60)] = 30,
        dry_run: bool = False,
    ) -> dict:
        """Import a 7-column Markdown or CSV production table into a Storyboard (POST /v1/storyboards/import)."""
        return make_client().storyboard_import(
            content,
            fmt=fmt,
            title=title,
            canvas=canvas,
            fps=fps,
            dry_run=dry_run,
        )

    @server.tool()
    def list_storyboards(limit: Annotated[int, Field(ge=1, le=100)] = 50) -> list[dict]:
        """List saved storyboards for this tenant (GET /v1/storyboards)."""
        return make_client().storyboard_list(limit=limit)

    @server.tool()
    def get_storyboard(storyboard_id: str) -> dict:
        """Inspect one saved storyboard, scenes, approval state, and compiled RenderSpec (GET /v1/storyboards/{id})."""
        return make_client().storyboard_get(_validate_uuid(storyboard_id, "storyboard_id"))

    @server.tool()
    def update_storyboard(storyboard_id: str, patch: dict) -> dict:
        """Update an owned storyboard (PATCH /v1/storyboards/{id}; resets approval on content change)."""
        return make_client().storyboard_update(_validate_uuid(storyboard_id, "storyboard_id"), patch)

    @server.tool()
    def delete_storyboard(storyboard_id: str) -> dict:
        """Delete an owned storyboard (DELETE /v1/storyboards/{id})."""
        sid = _validate_uuid(storyboard_id, "storyboard_id")
        make_client().storyboard_delete(sid)
        return {"deleted": True, "storyboard_id": sid}

    @server.tool()
    def validate_storyboard(
        storyboard_id: str | None = None,
        spec: dict | None = None,
    ) -> dict:
        """Validate a stored storyboard ID or inline storyboard JSON with RFC 6901 JSON-pointer errors."""
        if storyboard_id is not None:
            return make_client().storyboard_validate(_validate_uuid(storyboard_id, "storyboard_id"))
        if spec is not None:
            return make_client().storyboard_validate_payload(spec)
        raise ValueError("provide either storyboard_id or spec")

    @server.tool()
    def approve_storyboard(
        storyboard_id: str,
        notes: Annotated[str, Field(max_length=2000)] = "",
        content_hash: Annotated[str | None, Field(pattern=r"^[a-f0-9]{64}$")] = None,
        approver: Annotated[str | None, Field(max_length=200)] = None,
    ) -> dict:
        """Approve a storyboard revision bound to its content_hash (POST /v1/storyboards/{id}/approve)."""
        return make_client().storyboard_approve(
            _validate_uuid(storyboard_id, "storyboard_id"),
            notes=notes,
            content_hash=content_hash,
            approver=approver,
        )

    @server.tool()
    def compile_storyboard(
        storyboard_id: str,
        seed: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0,
        narration_mode: Literal["espeak", "tone", "silent"] = "espeak",
    ) -> dict:
        """Compile an approved storyboard into deterministic RenderSpec v1 (POST /v1/storyboards/{id}/compile)."""
        return make_client().storyboard_compile(
            _validate_uuid(storyboard_id, "storyboard_id"),
            seed=seed,
            narration_mode=narration_mode,
        )

    @server.tool()
    def render_storyboard(
        storyboard_id: str,
        seed: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0,
        narration_mode: Literal["espeak", "tone", "silent"] = "espeak",
        idempotency_key: Annotated[str | None, Field(max_length=128)] = None,
    ) -> dict:
        """Compile an approved storyboard and enqueue a RenderSpec v1 job (POST /v1/storyboards/{id}/render)."""
        return make_client().storyboard_render(
            _validate_uuid(storyboard_id, "storyboard_id"),
            seed=seed,
            narration_mode=narration_mode,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def export_storyboard(
        storyboard_id: str,
        fmt: Literal["md", "csv", "json"] = "md",
    ) -> dict:
        """Export a storyboard as a 7-column Markdown table, CSV, or JSON (GET /v1/storyboards/{id}/export)."""
        sid = _validate_uuid(storyboard_id, "storyboard_id")
        content = make_client().storyboard_export(sid, fmt=fmt)
        return {"storyboard_id": sid, "format": fmt, "content": content}

    # ---------- Style from URL ----------

    @server.tool()
    def create_template_from_url(
        url: Annotated[str, Field(min_length=8, max_length=2048)],
        name: str | None = None,
        render_sample: bool = True,
        idempotency_key: str | None = None,
    ) -> dict:
        """Analyze a public video URL into a reusable custom template draft (POST /v1/templates/from-url)."""
        return make_client().create_template_from_url(
            url,
            name=name,
            render_sample=render_sample,
            idempotency_key=idempotency_key,
        )

    @server.tool()
    def list_templates_from_url(limit: Annotated[int, Field(ge=1, le=100)] = 20) -> list[dict]:
        """List Style-from-URL analysis jobs for this tenant (GET /v1/templates/from-url)."""
        return make_client().list_templates_from_url(limit=limit)

    @server.tool()
    def get_template_from_url(
        style_job_id: str,
        wait_s: Annotated[int, Field(ge=0, le=30)] = 0,
    ) -> dict:
        """Inspect status, stages, draft template, and preview links for a Style-from-URL job."""
        return make_client().get_template_from_url(_validate_uuid(style_job_id, "style_job_id"), wait_s=wait_s)

    @server.tool()
    def get_template_from_url_events(style_job_id: str) -> dict:
        """Fetch ordered stage and agent progress events for a Style-from-URL job."""
        return make_client().template_from_url_events(_validate_uuid(style_job_id, "style_job_id"))

    @server.tool()
    def get_template_from_url_report(style_job_id: str) -> dict:
        """Fetch measured profile, field citations, storyboard skeleton, and human-readable style report."""
        return make_client().template_from_url_report(_validate_uuid(style_job_id, "style_job_id"))

    @server.tool()
    def update_template_from_url(
        style_job_id: str,
        updates: dict[str, Any],
    ) -> dict:
        """Edit or rename any field on a Style-from-URL template draft or storyboard skeleton."""
        return make_client().update_template_from_url(_validate_uuid(style_job_id, "style_job_id"), updates)

    @server.tool()
    def save_template_from_url(
        style_job_id: str,
        template_id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        overwrite: bool = False,
    ) -> dict:
        """Save a reviewed Style-from-URL draft as a tenant VS-08-008 custom template."""
        clean_slug = _validate_slug_id(template_id, "template_id") if template_id is not None else None
        return make_client().save_template_from_url(
            _validate_uuid(style_job_id, "style_job_id"),
            template_id=clean_slug,
            name=name,
            description=description,
            overwrite=overwrite,
        )

    @server.tool()
    def rerun_template_from_url(
        style_job_id: str,
        from_stage: Literal["fetch", "analyze", "synthesize", "preview"] = "fetch",
        render_sample: bool = True,
    ) -> dict:
        """Re-run a Style-from-URL job from a resumable stage (fetch, analyze, synthesize, or preview)."""
        stage = _validate_choice(from_stage, frozenset({"fetch", "analyze", "synthesize", "preview"}), "from_stage")
        return make_client().rerun_template_from_url(
            _validate_uuid(style_job_id, "style_job_id"),
            from_stage=stage,
            render_sample=render_sample,
        )

    @server.tool()
    def delete_template_from_url(style_job_id: str) -> dict:
        """Delete a Style-from-URL job and purge its cached scratch/preview artifacts."""
        return make_client().delete_template_from_url(_validate_uuid(style_job_id, "style_job_id"))

    # ---------- Channel Studio (faceless channel factory) ----------

    @server.tool()
    def channel_studio_research_niches(
        niches: Annotated[list[str], Field(description="Candidate niches to rank by outliers and search demand.")],
        use_live_youtube: bool = False,
    ) -> dict:
        """Wizard step 1: rank candidate faceless channel niches (POST /v1/channel-studio/wizard/research-niches)."""
        return make_client().channel_studio_research_niches(niches, use_live_youtube=use_live_youtube)

    @server.tool()
    def channel_studio_style_frame(
        niche: str,
        look_prompt: str,
        style_id: str | None = None,
        palette: list[str] | None = None,
        aspect: Literal["vertical", "landscape", "square"] = "vertical",
    ) -> dict:
        """Wizard step 2: generate a style frame and StyleBible (POST /v1/channel-studio/wizard/style-frame)."""
        return make_client().channel_studio_style_frame(
            niche=niche,
            look_prompt=look_prompt,
            style_id=style_id,
            palette=palette,
            aspect=aspect,
        )

    @server.tool()
    def channel_studio_voice_samples(
        niche: str,
        sample_text: str | None = None,
        styles: list[str] | None = None,
        voice_ids: list[str] | None = None,
    ) -> dict:
        """Wizard step 3: generate 2 narrator voice samples (POST /v1/channel-studio/wizard/voice-samples)."""
        return make_client().channel_studio_voice_samples(
            niche=niche, sample_text=sample_text, styles=styles, voice_ids=voice_ids
        )

    @server.tool()
    def list_channel_studios() -> list:
        """List this tenant's Channel Studio brains (GET /v1/channel-studio/channels)."""
        return make_client().channel_studio_channels()

    @server.tool()
    def create_channel_studio(
        slug: str,
        name: str,
        niche: str,
        look_prompt: str = "",
        audience: str = "",
        tone: str = "",
        style_frame_id: str | None = None,
        character_id: str | None = None,
        narrator_voice: str = "af_heart",
        narrator_voice_style: str = "playful",
        episode_length_s: int = 45,
        aspect: Literal["vertical", "landscape", "square"] = "vertical",
        drift_threshold: float = 0.72,
        max_scene_retries: int = 2,
    ) -> dict:
        """Create a tenant-scoped Channel Studio brain (POST /v1/channel-studio/channels)."""
        body: dict[str, Any] = {
            "slug": slug,
            "name": name,
            "niche": niche,
            "look_prompt": look_prompt,
            "audience": audience,
            "tone": tone,
            "narrator_voice": narrator_voice,
            "narrator_voice_style": narrator_voice_style,
            "episode_length_s": episode_length_s,
            "aspect": aspect,
            "drift_threshold": drift_threshold,
            "max_scene_retries": max_scene_retries,
        }
        if style_frame_id:
            body["style_frame_id"] = _validate_uuid(style_frame_id, "style_frame_id")
        if character_id:
            body["character_id"] = _validate_uuid(character_id, "character_id")
        return make_client().create_channel_studio(body)

    @server.tool()
    def get_channel_studio(channel_id: str) -> dict:
        """Inspect one Channel Studio brain (GET /v1/channel-studio/channels/{id})."""
        return make_client().channel_studio_channel(_validate_uuid(channel_id, "channel_id"))

    @server.tool()
    def generate_channel_studio_art(channel_id: str, cast_labels: list[str] | None = None) -> dict:
        """Generate profile picture (800x800) and banner (2560x1440) in the channel style."""
        return make_client().generate_channel_studio_art(
            _validate_uuid(channel_id, "channel_id"), cast_labels=cast_labels
        )

    @server.tool()
    def create_channel_studio_episode(
        channel_id: str,
        topic: str,
        title: str | None = None,
        aspect: Literal["vertical", "landscape", "square"] | None = None,
        duration_s: int | None = None,
        render_mp4: bool = True,
    ) -> dict:
        """Produce one episode through a Channel Studio brain with style-drift QA and self-review."""
        body: dict[str, Any] = {"topic": topic, "render_mp4": render_mp4}
        if title is not None:
            body["title"] = title
        if aspect is not None:
            body["aspect"] = aspect
        if duration_s is not None:
            body["duration_s"] = duration_s
        return make_client().create_channel_studio_episode(_validate_uuid(channel_id, "channel_id"), body)

    @server.tool()
    def create_channel_studio_batch(
        channel_id: str,
        topics: list[str],
        name: str | None = None,
        render_mp4: bool = False,
    ) -> dict:
        """Create N episodes in one request inheriting the channel brain."""
        body: dict[str, Any] = {"topics": topics, "render_mp4": render_mp4}
        if name is not None:
            body["name"] = name
        return make_client().create_channel_studio_batch(_validate_uuid(channel_id, "channel_id"), body)

    @server.tool()
    def list_channel_studio_episodes(channel_id: str | None = None) -> list:
        """List Channel Studio episodes for this tenant (GET /v1/channel-studio/episodes)."""
        cid = _validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().channel_studio_episodes(channel_id=cid)

    @server.tool()
    def approve_channel_studio_episode(episode_id: str, notes: str = "") -> dict:
        """Human approval gate before publishing a Channel Studio episode."""
        return make_client().approve_channel_studio_episode(_validate_uuid(episode_id, "episode_id"), notes=notes)

    @server.tool()
    def generate_channel_studio_packaging(episode_id: str, concepts: list[str] | None = None) -> dict:
        """Generate 3 thumbnail concepts + titles + phone-size legibility check for an episode."""
        return make_client().generate_channel_studio_packaging(
            _validate_uuid(episode_id, "episode_id"), concepts=concepts
        )

    @server.tool()
    def edit_channel_studio_thumbnail_region(
        episode_id: str,
        instruction: str,
        thumbnail_index: int = 0,
        region: str | dict[str, float] = "subject",
        operation: Literal["brighten", "darken", "saturate", "glow", "inpaint"] = "brighten",
        strength: float = 1.45,
    ) -> dict:
        """Apply a region-targeted edit ('brighten only X') to one episode thumbnail."""
        return make_client().edit_channel_studio_thumbnail_region(
            _validate_uuid(episode_id, "episode_id"),
            thumbnail_index=thumbnail_index,
            instruction=instruction,
            region=region,
            operation=operation,
            strength=strength,
        )

    # ---------- Owner-only Colab GPU compute ----------

    @server.tool()
    def colab_status() -> dict:
        """Inspect owner-only Colab GPU compute backend status and policy notice (GET /v1/colab/status)."""
        return make_client().colab_status()

    @server.tool()
    def list_colab_models() -> dict:
        """List verified commercially-licensed open models permitted on Colab GPU (GET /v1/colab/models)."""
        return make_client().colab_models()

    @server.tool()
    def run_colab_comfyui_image(
        prompt: str,
        model_id: str = "flux.1-schnell",
        gpu_tier: Literal["T4", "L4", "A100", "H100"] | None = None,
        width: int = 1024,
        height: int = 1024,
        steps: int = 4,
    ) -> dict:
        """Run a commercial open-model ComfyUI image job on owner Colab GPU (requires VS_COLAB_ENABLED=true)."""
        body: dict[str, Any] = {
            "model_id": model_id,
            "prompt": prompt,
            "width": width,
            "height": height,
            "steps": steps,
        }
        if gpu_tier:
            body["gpu_tier"] = gpu_tier
        return make_client().colab_comfyui_image(body)

    @server.tool()
    def colab_usage() -> dict:
        """Summarize owner Colab GPU compute units and session hygiene (GET /v1/colab/usage)."""
        return make_client().colab_usage()

    @server.tool()
    def colab_disconnect_session(session_id: str) -> dict:
        """Disconnect and delete a Colab GPU runtime session (POST /v1/colab/sessions/{id}/disconnect)."""
        return make_client().colab_disconnect_session(_validate_identifier(session_id, "session_id"))

    # ---------- Researched script mode (VS-15-004) ----------

    @server.tool()
    def generate_researched_script(
        topic: Annotated[str, Field(min_length=3, max_length=500)],
        domain: Literal["general", "medical", "auto"] = "general",
        outline: dict | None = None,
        format_profile: dict | None = None,
        study_chapters: list[int] | None = None,
        source_ids: list[str] | None = None,
        inline_sources: list[dict] | None = None,
        fact_sheet: dict | None = None,
        rubric_threshold: float = 7.0,
        min_coverage: float | None = None,
        run_rubric_judge: bool = True,
        strict: bool = False,
    ) -> dict:
        """Generate and verify a cited researched script (POST /v1/researched-scripts/generate)."""
        return make_client().generate_researched_script(
            topic,
            domain=domain,
            outline=outline,
            format_profile=format_profile,
            study_chapters=study_chapters,
            source_ids=source_ids,
            inline_sources=inline_sources,
            fact_sheet=fact_sheet,
            rubric_threshold=rubric_threshold,
            min_coverage=min_coverage,
            run_rubric_judge=run_rubric_judge,
            strict=strict,
        )

    @server.tool()
    def evaluate_researched_script_rubric(
        run_id: str | None = None,
        topic: str | None = None,
        script: dict | None = None,
        outline: dict | None = None,
        format_profile: dict | None = None,
        study_chapters: list[int] | None = None,
        fact_sheet: dict | None = None,
        threshold: float = 7.0,
        use_judge: bool = False,
        strict: bool = False,
    ) -> dict:
        """Evaluate a researched script against a reference outline rubric (POST /v1/researched-scripts/rubric)."""
        return make_client().evaluate_researched_script_rubric(
            run_id=run_id,
            topic=topic,
            script=script,
            outline=outline,
            format_profile=format_profile,
            study_chapters=study_chapters,
            fact_sheet=fact_sheet,
            threshold=threshold,
            use_judge=use_judge,
            strict=strict,
        )

    @server.tool()
    def list_researched_scripts(
        status: Literal["passed", "failed"] | None = None,
        domain: Literal["general", "medical"] | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> list[dict]:
        """List stored researched script runs for this tenant (GET /v1/researched-scripts)."""
        return make_client().list_researched_scripts(status=status, domain=domain, limit=limit, offset=offset)

    @server.tool()
    def get_researched_script(run_id: Annotated[str, Field(min_length=1, max_length=64)]) -> dict:
        """Inspect one researched script run with citations and rubric (GET /v1/researched-scripts/{run_id})."""
        return make_client().get_researched_script(_validate_identifier(run_id, "run_id"))

    @server.tool()
    def delete_researched_script(run_id: Annotated[str, Field(min_length=1, max_length=64)]) -> dict:
        """Delete a researched script run (DELETE /v1/researched-scripts/{run_id})."""
        return make_client().delete_researched_script(_validate_identifier(run_id, "run_id"))

    @server.tool()
    def render_researched_script(
        run_id: Annotated[str, Field(min_length=1, max_length=64)],
        template: str = "bold",
        voice: str | None = None,
        speed: float | None = None,
        visuals: Literal["ai", "stock"] | None = None,
        caption_style: str | None = None,
        channel_id: str | None = None,
        preset_id: str | None = None,
        brand_kit_id: str | None = None,
    ) -> dict:
        """Queue a render job from a verified researched script run (POST /v1/researched-scripts/{run_id}/render)."""
        return make_client().render_researched_script(
            _validate_identifier(run_id, "run_id"),
            template=template,
            voice=voice,
            speed=speed,
            visuals=visuals,
            caption_style=caption_style,
            channel_id=channel_id,
            preset_id=preset_id,
            brand_kit_id=brand_kit_id,
        )

    @server.tool()
    def upsert_format_envelope(
        format_name: Annotated[str, Field(min_length=1, max_length=120)],
        programmatic_min_usd: Annotated[float, Field(ge=0.0)],
        programmatic_max_usd: Annotated[float, Field(ge=0.0)],
        generative_min_usd: Annotated[float, Field(ge=0.0)],
        generative_max_usd: Annotated[float, Field(ge=0.0)],
        preferred_mode: Literal["programmatic", "generative", "hybrid"] | None = None,
        max_budget_usd: Annotated[float, Field(gt=0.0)] | None = None,
    ) -> dict:
        """Declare or update a format cost envelope (PUT /v1/intel/format-envelopes/{format})."""
        return make_client().intel_format_envelope_upsert(
            format_name,
            programmatic_min_usd=programmatic_min_usd,
            programmatic_max_usd=programmatic_max_usd,
            generative_min_usd=generative_min_usd,
            generative_max_usd=generative_max_usd,
            preferred_mode=preferred_mode,
            max_budget_usd=max_budget_usd,
        )

    @server.tool()
    def list_format_envelopes() -> list[dict]:
        """List declared format cost envelopes for this tenant (GET /v1/intel/format-envelopes)."""
        return make_client().intel_format_envelopes_list()

    @server.tool()
    def get_format_envelope(format_name: Annotated[str, Field(min_length=1, max_length=120)]) -> dict:
        """Inspect one declared format cost envelope (GET /v1/intel/format-envelopes/{format})."""
        return make_client().intel_format_envelope_get(format_name)

    @server.tool()
    def delete_format_envelope(format_name: Annotated[str, Field(min_length=1, max_length=120)]) -> dict:
        """Delete one declared format cost envelope (DELETE /v1/intel/format-envelopes/{format})."""
        make_client().intel_format_envelope_delete(format_name)
        return {"deleted": True, "format": format_name}

    @server.tool()
    def rank_opportunities(
        candidates: Annotated[list[dict], Field(min_length=1, max_length=100)],
        comparable_videos: list[dict] | None = None,
        format_envelopes: list[dict] | None = None,
        channel_id: str | None = None,
        use_offline_provider: bool = False,
    ) -> dict:
        """Rank candidate video opportunities by outlier score, competition, seasonality, and format suitability."""
        cid = _validate_uuid(channel_id, "channel_id") if channel_id is not None else None
        return make_client().intel_opportunities_rank(
            candidates,
            comparable_videos=comparable_videos,
            format_envelopes=format_envelopes,
            channel_id=cid,
            use_offline_provider=use_offline_provider,
        )

    @server.tool()
    def list_opportunity_reports() -> list[dict]:
        """List saved opportunity ranking reports for this tenant (GET /v1/intel/opportunities)."""
        return make_client().intel_opportunities_list()

    @server.tool()
    def get_opportunity_report(report_id: str) -> dict:
        """Inspect one saved opportunity ranking report (GET /v1/intel/opportunities/{id})."""
        return make_client().intel_opportunities_get(_validate_uuid(report_id, "report_id"))

    @server.tool()
    def delete_opportunity_report(report_id: str) -> dict:
        """Delete one saved opportunity ranking report (DELETE /v1/intel/opportunities/{id})."""
        rid = _validate_uuid(report_id, "report_id")
        make_client().intel_opportunities_delete(rid)
        return {"deleted": True, "report_id": rid}

    # ---------- Agentic Director (/v1/director/runs) ----------

    @server.tool()
    def director_run(
        brief: Annotated[str, Field(description="Creative brief / topic for the Agentic Director production run.")],
        format: Annotated[str, Field(description="Video format: '16:9' (long-form) or '9:16' (shorts).")] = "16:9",
        duration_s: Annotated[
            int, Field(description="Target duration in seconds (16:9 up to 720s, 9:16 up to 90s).")
        ] = 300,
        channel_id: Annotated[str | None, Field(description="Optional channel profile UUID.")] = None,
        style: Annotated[str | None, Field(description="Optional visual style frame name.")] = None,
        budget_usd: Annotated[float | None, Field(description="Optional USD budget cap for this run.")] = None,
        voice_id: Annotated[str, Field(description="Stock synthetic voice id (no marketplace clones).")] = "Charon",
        offline_fixture: Annotated[bool, Field(description="Run deterministic offline fixture mode.")] = False,
    ) -> dict:
        """Start an Agentic Director production run (POST /v1/director/runs) and pause at human approval."""
        body: dict = {
            "brief": brief,
            "format": _validate_choice(format, ("16:9", "9:16"), "format"),
            "duration_s": duration_s,
            "voice_id": voice_id,
            "offline_fixture": offline_fixture,
        }
        if channel_id:
            body["channel_id"] = _validate_uuid(channel_id, "channel_id")
        if style:
            body["style"] = style
        if budget_usd is not None:
            body["budget_usd"] = budget_usd
        return make_client().director_run_create(body)

    @server.tool()
    def list_director_runs(
        status: Annotated[str | None, Field(description="Optional status filter (e.g. awaiting_approval).")] = None,
        limit: Annotated[int, Field(description="Maximum runs to return (1-100).")] = 50,
    ) -> list:
        """List this tenant's Agentic Director runs (GET /v1/director/runs)."""
        return make_client().director_runs(status=status, limit=limit)

    @server.tool()
    def director_status(run_id: Annotated[str, Field(description="Director run UUID.")]) -> dict:
        """Inspect one Agentic Director run's status, tasks, budget, and artifacts (GET /v1/director/runs/{id})."""
        return make_client().director_run_status(_validate_uuid(run_id, "run_id"))

    @server.tool()
    def director_events(
        run_id: Annotated[str, Field(description="Director run UUID.")],
        after: Annotated[int, Field(description="Return events after this sequence id.")] = 0,
    ) -> list:
        """Read live production events for an Agentic Director run (GET /v1/director/runs/{id}/events)."""
        return make_client().director_run_events(_validate_uuid(run_id, "run_id"), after=after)

    @server.tool()
    def director_log(run_id: Annotated[str, Field(description="Director run UUID.")]) -> dict:
        """Read full production log (factcheck, critiques, costs, not_verified) (GET /v1/director/runs/{id}/log)."""
        return make_client().director_run_log(_validate_uuid(run_id, "run_id"))

    @server.tool()
    def director_approve(
        run_id: Annotated[str, Field(description="Director run UUID.")],
        decision: Annotated[str, Field(description="Approval decision: 'approve', 'reject', or 'revise'.")] = "approve",
        note: Annotated[str, Field(description="Human review note.")] = "",
        revision_instructions: Annotated[str | None, Field(description="Instructions when decision='revise'.")] = None,
    ) -> dict:
        """Approve, reject, or request revision on an Agentic Director run (POST /v1/director/runs/{id}/approve)."""
        return make_client().director_run_approve(
            _validate_uuid(run_id, "run_id"),
            decision=_validate_choice(decision, ("approve", "reject", "revise"), "decision"),
            note=note,
            revision_instructions=revision_instructions,
        )

    # ---------- Billing v2 read tools (VS-10-002; read-only, never initiates checkout/spend) ----------

    @server.tool()
    def list_billing_plans(
        kind: str | None = None,
        interval: str | None = None,
    ) -> list[dict]:
        """List configured plans, annual tiers, top-up credit packs, and self-hosted license (GET /v1/billing/plans)."""
        resolved_kind = (
            _validate_choice(kind, ("subscription", "topup", "license"), "kind") if kind is not None else None
        )
        resolved_interval = (
            _validate_choice(interval, ("month", "year", "one_time"), "interval") if interval is not None else None
        )
        return make_client().billing_plans_catalog(kind=resolved_kind, interval=resolved_interval)

    @server.tool()
    def get_billing_status() -> dict:
        """Read caller's active plan, billing_status, quota limits, and top-up balances (GET /v1/billing/status)."""
        return make_client().billing_status()

    @server.tool()
    def get_billing_usage(
        month: Annotated[str | None, Field(pattern=r"^\d{4}-\d{2}$")] = None,
        ledger_limit: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> dict:
        """Read render minutes, AI credits, active top-up balances, and credit top-up ledger (GET /v1/billing/usage)."""
        return make_client().billing_usage(month=month, ledger_limit=ledger_limit)

    return server


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="video-studio-mcp",
        description="Video Studio MCP server (stdio by default, or Streamable HTTP with --http).",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="Serve over Streamable HTTP instead of stdio.",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HTTP_HOST,
        help=f"Bind host for Streamable HTTP transport (default: {DEFAULT_HTTP_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_HTTP_PORT,
        help=f"Bind port for Streamable HTTP transport (default: {DEFAULT_HTTP_PORT}).",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_HTTP_PATH,
        help=f"Endpoint path for Streamable HTTP transport (default: {DEFAULT_HTTP_PATH}).",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        help="Run Streamable HTTP without server-side session state.",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help="Return application/json instead of SSE streams for Streamable HTTP responses.",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not args.path.startswith("/"):
        parser.error("--path must start with '/'")
    return args


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    try:
        server = build_server(
            host=args.host,
            port=args.port,
            streamable_http_path=args.path,
            stateless_http=args.stateless,
            json_response=args.json_response,
        )
    except ImportError:
        sys.exit("the MCP server needs the mcp extra: pip install 'video-studio[mcp]'")
    try:
        ClientConfig.load()
    except ClientError as exc:
        sys.exit(str(exc))
    if args.http:
        if not hasattr(server, "streamable_http_app"):
            sys.exit("Streamable HTTP transport requires mcp>=1.20 with FastMCP.streamable_http_app")
        server.run("streamable-http")
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
