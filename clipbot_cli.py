#!/usr/bin/env python3
"""CLI for Grok-style Clip Bot in clip-machine: run, review drafts, trim, handoff, watchlists, and web studio."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

from clipbot.models import PipelineRunRequest, WatchlistRecord
from clipbot.pipeline import ClipBotPipeline

DEFAULT_OUT = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", Path(__file__).parent / "outputs"))


def _pipe(args: argparse.Namespace) -> ClipBotPipeline:
    return ClipBotPipeline(Path(args.output_dir))


def cmd_run(args: argparse.Namespace) -> int:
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
    drafts = _pipe(args).store.list_drafts(status=args.status, limit=args.limit)
    print(json.dumps({"drafts": [d.as_dict() for d in drafts]}, indent=2))
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    updated = _pipe(args).review_draft(args.draft_id, decision=args.decision, title=args.title)
    print(json.dumps(updated.as_dict(), indent=2))
    return 0


def cmd_trim(args: argparse.Namespace) -> int:
    updated = _pipe(args).trim_draft(
        args.draft_id,
        start_ms=int(round(args.start * 1000)),
        end_ms=int(round(args.end * 1000)),
        title=args.title,
        layout=args.layout,
        caption_style=args.caption_style,
    )
    print(json.dumps(updated.as_dict(), indent=2))
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    receipt = _pipe(args).handoff_draft(
        args.draft_id,
        target=args.target,
        webhook_url=args.webhook_url,
        notion_database_id=args.notion_db,
        publish_mode=args.publish_mode,
    )
    print(json.dumps(receipt.as_dict(), indent=2))
    return 0


def cmd_watchlists(args: argparse.Namespace) -> int:
    pipe = _pipe(args)
    if args.wl_cmd == "list":
        print(json.dumps({"watchlists": [w.as_dict() for w in pipe.store.list_watchlists()]}, indent=2))
        return 0
    if args.wl_cmd == "add":
        wl = WatchlistRecord(
            id=uuid.uuid4().hex[:12],
            name=args.name,
            source_type=args.type,
            feed_url=args.url,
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
    if args.wl_cmd == "daemon":
        print(f"Watching active routines every {args.tick_seconds}s (Ctrl-C to stop)...", file=sys.stderr)
        while True:
            summary = pipe.poll_due_watchlists()
            if summary["polled"]:
                print(json.dumps(summary), flush=True)
            time.sleep(args.tick_seconds)
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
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
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
