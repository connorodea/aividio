"""MCP server exposing clip-machine + Grok-style Clip Bot tools for Claude Code, Antigravity, and Codex.

Run: python3 mcp_server.py  (stdio transport)
"""

from __future__ import annotations

import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from mcp.server import MCPServer

from clipbot.cards import FlywheelError, normalize_card_formats, validate_safe_draft_id
from clipbot.models import (
    ASRProviderName,
    CaptionStyleName,
    DraftStatus,
    LayoutMode,
    PipelineRunRequest,
    WatchlistRecord,
)
from clipbot.netguard import (
    resolve_allowed_media_roots,
    sanitize_error_message,
    validate_and_pin_url,
)
from clipbot.pipeline import ClipBotPipeline
from clipmaker import build_video, download_clip, parse_time

WORKSPACE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", WORKSPACE_DIR / "outputs"))
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")

mcp = MCPServer("clip-machine")


def _output_dir() -> Path:
    out_dir = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", OUTPUT_DIR))
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def _allowed_roots() -> list[Path]:
    return resolve_allowed_media_roots(_output_dir(), WORKSPACE_DIR)


def _pipeline() -> ClipBotPipeline:
    return ClipBotPipeline(_output_dir())


@mcp.tool()
def create_clip(
    url: str,
    start: str,
    end: str,
    hashtags: str,
    quote: str,
    highlight: str | None = None,
) -> str:
    """Download a manual time range from a YouTube URL and render it as a vertical
    (1080x1920) quote-post video: a hashtag bar at top, a quote box with one
    highlighted keyword, and the clip below. Returns the absolute path to
    the finished mp4.
    """
    validate_and_pin_url(url, allow_http=True, allow_loopback=False)
    start_s = parse_time(start)
    end_s = parse_time(end)
    if end_s <= start_s:
        raise ValueError("end timestamp must be after start timestamp")
    output = _output_dir() / f"{uuid.uuid4().hex}.mp4"
    with tempfile.TemporaryDirectory() as td:
        trimmed = Path(td) / "trimmed.mp4"
        download_clip(url, start, end, trimmed)
        build_video(trimmed, hashtags, quote, highlight, output)
    return str(output)


@mcp.tool()
def clipbot_run(
    source: str,
    min_seconds: int = 20,
    max_seconds: int = 90,
    max_clips: int = 5,
    asr_provider: ASRProviderName = "auto",
    layout: LayoutMode = "auto",
    caption_style: CaptionStyleName = "pop",
    language: str | None = None,
    hashtags: str = "#PodcastClips #Shorts",
    srt_path: str | None = None,
) -> dict:
    """Grok-style Clip Bot: ingest a long-form recording (URL or local file), transcribe speech
    (Deepgram Nova-3 or local faster-whisper), cut 20-90s single-idea sentence-aligned vertical 9:16
    clips with smart speaker crop / podcast split-screen and word-by-word captions, verify QA, and
    save strictly as drafts (never auto-publishes or invents quotes/speakers/timestamps).
    """
    if min_seconds < 5 or max_seconds > 300 or min_seconds > max_seconds:
        raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")
    if max_clips < 1 or max_clips > 20:
        raise ValueError("max_clips must be between 1 and 20")
    drafts = _pipeline().run(
        PipelineRunRequest(
            source=source,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            max_clips=max_clips,
            asr_provider=asr_provider,
            layout=layout,
            caption_style=caption_style,
            language=language,
            hashtags=hashtags,
            srt_path=srt_path,
        ),
        allowed_roots=_allowed_roots(),
    )
    return {"count": len(drafts), "drafts": [d.as_dict() for d in drafts]}


@mcp.tool()
def clipbot_list_drafts(status: DraftStatus | None = None, limit: int = 25) -> dict:
    """List Clip Bot draft clips in the review queue (`status`: draft, approved, rejected, handed_off)."""
    if status is not None and status not in ("draft", "approved", "rejected", "handed_off"):
        raise ValueError("status must be one of draft, approved, rejected, handed_off")
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")
    return {"drafts": [d.as_dict() for d in _pipeline().store.list_drafts(status=status, limit=limit)]}


@mcp.tool()
def clipbot_review_draft(
    draft_id: str,
    decision: Literal["approved", "rejected", "draft"],
    title: str | None = None,
) -> dict:
    """Approve or reject a Clip Bot draft clip before handoff or scheduling."""
    return _pipeline().review_draft(draft_id, decision=decision, title=title).as_dict()


@mcp.tool()
def clipbot_trim_draft(
    draft_id: str,
    start_ms: int,
    end_ms: int,
    title: str | None = None,
    layout: LayoutMode | None = None,
    caption_style: CaptionStyleName | None = None,
) -> dict:
    """Re-cut and re-render a Clip Bot draft to `[start_ms, end_ms]` along verbatim ASR words."""
    if start_ms < 0 or end_ms <= start_ms + 1000:
        raise ValueError("start_ms must be >= 0 and end_ms must be > start_ms + 1000")
    return _pipeline().trim_draft(
        draft_id,
        start_ms=start_ms,
        end_ms=end_ms,
        title=title,
        layout=layout,
        caption_style=caption_style,
    ).as_dict()


@mcp.tool()
def clipbot_handoff_draft(
    draft_id: str,
    target: Literal["notion", "webhook"] = "webhook",
    webhook_url: str | None = None,
    notion_database_id: str | None = None,
    publish_mode: Literal["draft", "scheduled"] = "draft",
) -> dict:
    """Hand off an APPROVED Clip Bot draft to Notion or a signed social-scheduler webhook (draft/scheduled)."""
    if publish_mode not in ("draft", "scheduled"):
        raise ValueError("publish_mode must be 'draft' or 'scheduled'")
    return _pipeline().handoff_draft(
        draft_id,
        target=target,
        webhook_url=webhook_url,
        notion_database_id=notion_database_id,
        publish_mode=publish_mode,
    ).as_dict()


@mcp.tool()
def generate_clipbot_flywheel(
    draft_id: str,
    formats: list[Literal["1080x1350", "1080x1920", "4:5", "9:16"]] | None = None,
) -> dict:
    """Generate offline Phase 8 Content Flywheel assets (1080x1350 & 1080x1920 verbatim ASR quote-card
    PNG carousels + timestamped Markdown blog/show-notes draft) strictly in draft mode (never auto-publishes).
    """
    safe_id = validate_safe_draft_id(draft_id)
    chosen_formats = normalize_card_formats(formats)
    try:
        return _pipeline().generate_flywheel(safe_id, formats=chosen_formats)
    except (ValueError, KeyError, PermissionError, FlywheelError) as exc:
        raise type(exc)(sanitize_error_message(exc)) from exc
    except Exception as exc:
        raise RuntimeError(sanitize_error_message(exc)) from exc


@mcp.tool()
def clipbot_manage_watchlist(
    action: Literal["list", "add", "poll", "delete"],
    watchlist_id: str | None = None,
    name: str | None = None,
    source_type: Literal["youtube_channel", "podcast_rss", "playlist"] = "podcast_rss",
    feed_url: str | None = None,
    interval_minutes: int = 60,
    min_seconds: int = 20,
    max_seconds: int = 90,
    max_clips: int = 3,
    asr_provider: ASRProviderName = "auto",
    layout: LayoutMode = "auto",
    caption_style: CaptionStyleName = "pop",
) -> dict:
    """Manage 24/7 recurring Clip Bot watchlists that scout new uploads into the draft review queue."""
    pipe = _pipeline()
    if action == "list":
        return {"watchlists": [w.as_dict() for w in pipe.store.list_watchlists()]}
    if action == "add":
        clean_name = (name or "").strip()
        clean_url = (feed_url or "").strip()
        if not clean_name or not clean_url:
            raise ValueError("name and feed_url are required for action='add'")
        if len(clean_name) > 160 or len(clean_url) > 2048:
            raise ValueError("name or feed_url exceeds maximum length")
        if interval_minutes < 5 or interval_minutes > 1440:
            raise ValueError("interval_minutes must be between 5 and 1440")
        if min_seconds < 5 or max_seconds > 300 or min_seconds > max_seconds:
            raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")
        if max_clips < 1 or max_clips > 10:
            raise ValueError("max_clips must be between 1 and 10")
        if source_type == "youtube_channel" and "://" not in clean_url and "/" not in clean_url:
            if not _YT_CHANNEL_ID_RE.fullmatch(clean_url):
                raise ValueError("youtube_channel ID must match UC[A-Za-z0-9_-]{20,30}")
        elif not clean_url.startswith(("http://", "https://")):
            raise ValueError("feed_url must use http:// or https://")
        wl = WatchlistRecord(
            id=uuid.uuid4().hex[:12],
            name=clean_name,
            source_type=source_type,
            feed_url=clean_url,
            interval_minutes=interval_minutes,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            max_clips=max_clips,
            asr_provider=asr_provider,
            layout=layout,
            caption_style=caption_style,
        )
        return pipe.store.save_watchlist(wl).as_dict()
    if action == "poll":
        if not watchlist_id:
            return pipe.poll_due_watchlists()
        drafts = pipe.poll_watchlist(watchlist_id)
        return {"created": len(drafts), "draft_ids": [d.id for d in drafts]}
    if action == "delete":
        if not watchlist_id:
            raise ValueError("watchlist_id is required for action='delete'")
        return {"deleted": pipe.store.delete_watchlist(watchlist_id)}
    raise ValueError(f"unknown action: {action}")


if __name__ == "__main__":
    mcp.run()
