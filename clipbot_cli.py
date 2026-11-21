#!/usr/bin/env python3
"""CLI for Grok-style Clip Bot in clip-machine: run, review drafts, trim, handoff, watchlists, and web studio."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

from clipbot.asr import ASRError
from clipbot.cards import FlywheelError, normalize_card_formats, validate_safe_draft_id
from clipbot.handoff import HandoffError
from clipbot.models import PipelineRunRequest, WatchlistRecord
from clipbot.netguard import SSRFError, sanitize_error_message
from clipbot.pipeline import ClipBotPipeline

DEFAULT_OUT = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", Path(__file__).parent / "outputs"))
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _pipe(args: argparse.Namespace) -> ClipBotPipeline:
    return ClipBotPipeline(Path(args.output_dir))


def cmd_run(args: argparse.Namespace) -> int:
    if args.min_seconds < 5 or args.max_seconds > 300 or args.min_seconds > args.max_seconds:
        raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")
    if args.max_clips < 1 or args.max_clips > 20:
        raise ValueError("max_clips must be between 1 and 20")
    drafts = _pipe(args).run(
        PipelineRunRequest(
            source=args.source,
            min_seconds=args.min_seconds,
            max_seconds=args.max_seconds,
            max_clips=args.max_clips,
            asr_provider=args.asr,
            layout=args.layout,
            caption_style=args.caption_style,
            language=args.language,
            hashtags=args.hashtags,
            srt_path=args.srt,
        )
    )
    print(json.dumps({"count": len(drafts), "drafts": [d.as_dict() for d in drafts]}, indent=2))
    return 0


def cmd_drafts(args: argparse.Namespace) -> int:
    if args.limit < 1 or args.limit > 500:
        raise ValueError("limit must be between 1 and 500")
    drafts = _pipe(args).store.list_drafts(status=args.status, limit=args.limit)
    print(json.dumps({"drafts": [d.as_dict() for d in drafts]}, indent=2))
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    updated = _pipe(args).review_draft(args.draft_id, decision=args.decision, title=args.title)
    print(json.dumps(updated.as_dict(), indent=2))
    return 0


def cmd_trim(args: argparse.Namespace) -> int:
    start_ms_f = args.start * 1000.0
    end_ms_f = args.end * 1000.0
    if not (math.isfinite(start_ms_f) and math.isfinite(end_ms_f)):
        raise ValueError("start and end must be finite numbers")
    if args.start < 0 or args.end <= args.start + 1.0:
        raise ValueError("start must be >= 0 and end must be > start + 1.0")
    updated = _pipe(args).trim_draft(
        args.draft_id,
        start_ms=round(start_ms_f),
        end_ms=round(end_ms_f),
        title=args.title,
        layout=args.layout,
        caption_style=args.caption_style,
    )
    print(json.dumps(updated.as_dict(), indent=2))
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    if args.publish_mode not in ("draft", "scheduled"):
        raise ValueError("publish_mode must be 'draft' or 'scheduled'")
    receipt = _pipe(args).handoff_draft(
        args.draft_id,
        target=args.target,
        webhook_url=args.webhook_url,
        notion_database_id=args.notion_db,
        publish_mode=args.publish_mode,
    )
    print(json.dumps(receipt.as_dict(), indent=2))
    return 0


def cmd_flywheel(args: argparse.Namespace) -> int:
    safe_id = validate_safe_draft_id(args.draft_id)
    chosen_formats = normalize_card_formats(args.formats)
    bundle = _pipe(args).generate_flywheel(safe_id, formats=chosen_formats)
    print(json.dumps(bundle, indent=2))
    return 0


def cmd_watchlists(args: argparse.Namespace) -> int:
    pipe = _pipe(args)
    if args.wl_cmd == "list":
        print(json.dumps({"watchlists": [w.as_dict() for w in pipe.store.list_watchlists()]}, indent=2))
        return 0
    if args.wl_cmd == "add":
        clean_name = (args.name or "").strip()
        clean_url = (args.url or "").strip()
        if not clean_name or len(clean_name) > 160:
            raise ValueError("watchlist name must be 1..160 characters")
        if args.interval < 5 or args.interval > 1440:
            raise ValueError("interval must be between 5 and 1440 minutes")
        if args.min_seconds < 5 or args.max_seconds > 300 or args.min_seconds > args.max_seconds:
            raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")
        if args.max_clips < 1 or args.max_clips > 10:
            raise ValueError("max_clips must be between 1 and 10")
        if args.type == "youtube_channel" and "://" not in clean_url and "/" not in clean_url:
            if not _YT_CHANNEL_ID_RE.fullmatch(clean_url):
                raise ValueError("youtube_channel ID must match UC[A-Za-z0-9_-]{20,30}")
        elif not clean_url.startswith(("http://", "https://")):
            raise ValueError("feed URL must use http:// or https://")
        wl = WatchlistRecord(
            id=uuid.uuid4().hex[:12],
            name=clean_name,
            source_type=args.type,
            feed_url=clean_url,
            interval_minutes=args.interval,
            min_seconds=args.min_seconds,
            max_seconds=args.max_seconds,
            max_clips=args.max_clips,
            asr_provider=args.asr,
            layout=args.layout,
            caption_style=args.caption_style,
        )
        print(json.dumps(pipe.store.save_watchlist(wl).as_dict(), indent=2))
        return 0
    if args.wl_cmd == "poll":
        if args.id:
            drafts = pipe.poll_watchlist(args.id)
            print(json.dumps({"created": len(drafts), "draft_ids": [d.id for d in drafts]}, indent=2))
        else:
            print(json.dumps(pipe.poll_due_watchlists(), indent=2))
        return 0
    if args.wl_cmd == "delete":
        wl_id = (args.id_flag or args.watchlist_id or "").strip()
        if not wl_id:
            raise ValueError("watchlist id is required")
        if not pipe.store.delete_watchlist(wl_id):
            raise KeyError(f"watchlist {wl_id} not found")
        print(json.dumps({"deleted": wl_id}, indent=2))
        return 0
    if args.wl_cmd == "daemon":
        if args.tick_seconds < 1:
            raise ValueError("--tick-seconds must be >= 1")
        print(f"Watching active routines every {args.tick_seconds}s (Ctrl-C to stop)...", file=sys.stderr)
        try:
            while True:
                summary = pipe.poll_due_watchlists()
                if summary["polled"]:
                    print(json.dumps(summary), flush=True)
                time.sleep(args.tick_seconds)
        except KeyboardInterrupt:
            return 0
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    if args.port < 1 or args.port > 65535:
        raise ValueError("port must be between 1 and 65535")
    if args.host.strip().lower() not in _LOOPBACK_HOSTS and not os.environ.get("CLIPBOT_API_TOKEN", "").strip():
        raise ValueError("CLIPBOT_API_TOKEN must be set before binding serve to a non-loopback host")
    os.environ["CLIPBOT_OUTPUT_DIR"] = str(Path(args.output_dir).expanduser().resolve())
    import uvicorn

    uvicorn.run("api:app", host=args.host, port=args.port, reload=False)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clipbot", description=__doc__)
    p.add_argument("--output-dir", default=str(DEFAULT_OUT), help="Directory for SQLite store & rendered draft clips")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="Ingest recording/URL, find 20-90s sentence highlights, render 9:16 draft clips")
    r.add_argument("source", help="YouTube/podcast URL or local media file path")
    r.add_argument("--min-seconds", type=int, default=20)
    r.add_argument("--max-seconds", type=int, default=90)
    r.add_argument("--max-clips", type=int, default=5)
    r.add_argument("--asr", choices=["auto", "deepgram", "faster-whisper", "srt"], default="auto")
    r.add_argument("--layout", choices=["auto", "speaker_crop", "split_screen", "quote_card"], default="auto")
    r.add_argument("--caption-style", choices=["pop", "highlight", "boxed", "sweep"], default="pop")
    r.add_argument("--language", default=None)
    r.add_argument("--hashtags", default="#PodcastClips #Shorts")
    r.add_argument("--srt", default=None, help="Optional verbatim .srt path")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("drafts", help="List saved clip drafts")
    d.add_argument("--status", choices=["draft", "approved", "rejected", "handed_off"], default=None)
    d.add_argument("--limit", type=int, default=30)
    d.set_defaults(func=cmd_drafts)

    rev = sub.add_parser("review", help="Approve or reject a draft clip")
    rev.add_argument("draft_id")
    rev.add_argument("decision", choices=["approved", "rejected", "draft"])
    rev.add_argument("--title", default=None)
    rev.set_defaults(func=cmd_review)

    tr = sub.add_parser("trim", help="Re-trim a draft clip along verbatim word timestamps")
    tr.add_argument("draft_id")
    tr.add_argument("--start", type=float, required=True, help="Start seconds")
    tr.add_argument("--end", type=float, required=True, help="End seconds")
    tr.add_argument("--title", default=None)
    tr.add_argument("--layout", choices=["auto", "speaker_crop", "split_screen", "quote_card"], default=None)
    tr.add_argument("--caption-style", choices=["pop", "highlight", "boxed", "sweep"], default=None)
    tr.set_defaults(func=cmd_trim)

    ho = sub.add_parser("handoff", help="Hand off an APPROVED draft clip to Notion or a signed webhook")
    ho.add_argument("draft_id")
    ho.add_argument("--target", choices=["notion", "webhook"], default="webhook")
    ho.add_argument("--webhook-url", default=None)
    ho.add_argument("--notion-db", default=None)
    ho.add_argument("--publish-mode", choices=["draft", "scheduled"], default="draft")
    ho.set_defaults(func=cmd_handoff)

    fw = sub.add_parser(
        "flywheel",
        help="Generate verbatim ASR quote-card PNG carousel + Markdown blog draft (status=draft)",
    )
    fw.add_argument("draft_id")
    fw.add_argument(
        "--formats",
        nargs="+",
        choices=["1080x1350", "1080x1920", "4:5", "9:16"],
        default=["1080x1350", "1080x1920"],
    )
    fw.set_defaults(func=cmd_flywheel)

    wl = sub.add_parser("watchlists", help="Manage 24/7 recurring scouting & clipping watchlists")
    wl_sub = wl.add_subparsers(dest="wl_cmd", required=True)
    wl_sub.add_parser("list").set_defaults(func=cmd_watchlists)
    wl_add = wl_sub.add_parser("add")
    wl_add.add_argument("--name", required=True)
    wl_add.add_argument("--type", choices=["youtube_channel", "podcast_rss", "playlist"], default="podcast_rss")
    wl_add.add_argument("--url", required=True)
    wl_add.add_argument("--interval", type=int, default=60)
    wl_add.add_argument("--min-seconds", type=int, default=20)
    wl_add.add_argument("--max-seconds", type=int, default=90)
    wl_add.add_argument("--max-clips", type=int, default=3)
    wl_add.add_argument("--asr", choices=["auto", "deepgram", "faster-whisper", "srt"], default="auto")
    wl_add.add_argument("--layout", choices=["auto", "speaker_crop", "split_screen", "quote_card"], default="auto")
    wl_add.add_argument("--caption-style", choices=["pop", "highlight", "boxed", "sweep"], default="pop")
    wl_add.set_defaults(func=cmd_watchlists)
    wl_poll = wl_sub.add_parser("poll")
    wl_poll.add_argument("--id", default=None)
    wl_poll.set_defaults(func=cmd_watchlists)
    wl_del = wl_sub.add_parser("delete")
    wl_del.add_argument("watchlist_id", nargs="?", default=None)
    wl_del.add_argument("--id", dest="id_flag", default=None)
    wl_del.set_defaults(func=cmd_watchlists)
    wl_daemon = wl_sub.add_parser("daemon")
    wl_daemon.add_argument("--tick-seconds", type=int, default=60)
    wl_daemon.set_defaults(func=cmd_watchlists)

    sv = sub.add_parser("serve", help="Launch HTTP API + Clip Bot Studio Web Dashboard")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sv.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (
        ValueError,
        KeyError,
        FileNotFoundError,
        PermissionError,
        OSError,
        TimeoutError,
        OverflowError,
        subprocess.SubprocessError,
        FlywheelError,
        HandoffError,
        ASRError,
        SSRFError,
        RuntimeError,
        ET.ParseError,
        http.client.HTTPException,
    ) as exc:
        print(f"error: {sanitize_error_message(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
