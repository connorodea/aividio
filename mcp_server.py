"""MCP server exposing clip-machine + Grok-style Clip Bot tools for Claude Code, Antigravity, and Codex.

Run: python3 mcp_server.py  (stdio transport)
"""

from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path
from typing import Literal, Optional

from mcp.server import MCPServer

from clipbot.models import ASRProviderName, CaptionStyleName, LayoutMode, PipelineRunRequest, WatchlistRecord
from clipbot.pipeline import ClipBotPipeline
from clipmaker import build_video, download_clip

OUTPUT_DIR = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", Path(__file__).parent / "outputs"))

mcp = MCPServer("clip-machine")


def _output_dir() -> Path:
    out_dir = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", OUTPUT_DIR))
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def _pipeline() -> ClipBotPipeline:
    return ClipBotPipeline(_output_dir())


@mcp.tool()
def create_clip(
    url: str,
    start: str,
    end: str,
    hashtags: str,
    quote: str,
    highlight: Optional[str] = None,
) -> str:
    """Download a manual time range from a YouTube URL and render it as a vertical
    (1080x1920) quote-post video: a hashtag bar at top, a quote box with one
    highlighted keyword, and the clip below. Returns the absolute path to
    the finished mp4.
    """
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
    srt_path: Optional[str] = None,
) -> dict:
    """Grok-style Clip Bot: ingest a long-form recording (URL or local file), transcribe speech
    (Deepgram Nova-3 or local faster-whisper), cut 20-90s single-idea sentence-aligned vertical 9:16
    clips with smart speaker crop / podcast split-screen and word-by-word captions, verify QA, and
    save strictly as drafts (never auto-publishes or invents quotes/speakers/timestamps).
    """
    drafts = _pipeline().run(
        PipelineRunRequest(
            source=source,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            max_clips=max_clips,
            asr_provider=asr_provider,
            layout=layout,
            caption_style=caption_style,
            srt_path=srt_path,
        )
    )
    return {"count": len(drafts), "drafts": [d.as_dict() for d in drafts]}


@mcp.tool()
def clipbot_list_drafts(status: Optional[str] = None, limit: int = 25) -> dict:
    """List Clip Bot draft clips in the review queue (`status`: draft, approved, rejected, handed_off)."""
    return {"drafts": [d.as_dict() for d in _pipeline().store.list_drafts(status=status, limit=limit)]}


@mcp.tool()
def clipbot_review_draft(
    draft_id: str,
    decision: Literal["approved", "rejected", "draft"],
    title: Optional[str] = None,
) -> dict:
    """Approve or reject a Clip Bot draft clip before handoff or scheduling."""
    return _pipeline().review_draft(draft_id, decision=decision, title=title).as_dict()


@mcp.tool()
def clipbot_trim_draft(
    draft_id: str,
    start_ms: int,
    end_ms: int,
    title: Optional[str] = None,
    layout: Optional[LayoutMode] = None,
    caption_style: Optional[CaptionStyleName] = None,
) -> dict:
    """Re-cut and re-render a Clip Bot draft to `[start_ms, end_ms]` along verbatim ASR words."""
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
    webhook_url: Optional[str] = None,
    notion_database_id: Optional[str] = None,
    publish_mode: str = "draft",
) -> dict:
    """Hand off an APPROVED Clip Bot draft to Notion or a signed social-scheduler webhook (draft mode)."""
    return _pipeline().handoff_draft(
        draft_id,
        target=target,
        webhook_url=webhook_url,
        notion_database_id=notion_database_id,
        publish_mode=publish_mode,
    ).as_dict()


@mcp.tool()
def clipbot_manage_watchlist(
    action: Literal["list", "add", "poll", "delete"],
    watchlist_id: Optional[str] = None,
    name: Optional[str] = None,
    source_type: Literal["youtube_channel", "podcast_rss", "playlist"] = "podcast_rss",
    feed_url: Optional[str] = None,
    interval_minutes: int = 60,
) -> dict:
    """Manage 24/7 recurring Clip Bot watchlists that scout new uploads into the draft review queue."""
    pipe = _pipeline()
    if action == "list":
        return {"watchlists": [w.as_dict() for w in pipe.store.list_watchlists()]}
    if action == "add":
        if not name or not feed_url:
            raise ValueError("name and feed_url are required for action='add'")
        wl = WatchlistRecord(
            id=uuid.uuid4().hex[:12],
            name=name,
            source_type=source_type,
            feed_url=feed_url,
            interval_minutes=interval_minutes,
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
