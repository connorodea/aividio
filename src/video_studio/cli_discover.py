"""Run a single-user niche discovery job or interactive Scout."""

from pathlib import Path


def register(sub):
    p = sub.add_parser("discover", help="Discover commercial faceless video niches with GPT")
    p.add_argument("topics", nargs="*", help="Broad English topics, one per argument")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Search YouTube Data API v3 (default)")
    mode.add_argument("--csv", type=Path, help="Use an existing US YouTube trending CSV")
    p.add_argument("--start", help="First observation date in CSV (YYYY-MM-DD)")
    p.add_argument("--end", help="Last observation date in CSV (YYYY-MM-DD)")
    mode.add_argument("--replay", type=Path, help="Recalculate a saved scan offline")
    analysis = p.add_mutually_exclusive_group()
    analysis.add_argument("--local", action="store_true", help="Compare title matches without paid API calls")
    analysis.add_argument(
        "--allow-paid", action="store_true", help="Allow one billable OpenAI call per topic or dashboard search"
    )
    p.add_argument("--limit", type=int, choices=range(1, 11), default=5)
    p.add_argument("--youtube-stdin", action="store_true", help="Read the YouTube Data API key from stdin")
    p.add_argument("--save", type=Path, help="Save research inputs for offline replay")
    p.add_argument("--html", type=Path, help="Export a self-contained interactive report")
    p.add_argument("--plan", type=Path, help="Financial scenario JSON")
    p.add_argument("--serve", action="store_true", help="Launch the local research app on 127.0.0.1:8787")
    p.set_defaults(func=run)


def run(args):
    import json
    import os
    import sys
    from datetime import date

    import httpx
    from pydantic import TypeAdapter

    from video_studio.providers.base import ProviderError
    from video_studio.scout.discovery import GPT, Plan, Scan, research, shortlist
    from video_studio.scout.interface import dashboard, serve
    from video_studio.scout.screen import Local
    from video_studio.scout.youtube import Chart, Live

    try:
        topics = list(dict.fromkeys(s.strip().lower() for s in args.topics if s.strip()))
        live = not (args.csv or args.replay)
        if args.youtube_stdin and (not live or sys.stdin.isatty()):
            raise ValueError("Pipe a YouTube key on stdin with --live")
        if args.replay and topics:
            raise ValueError("Replay uses topics from the scan")
        if not args.csv and (args.start or args.end):
            raise ValueError("Dates apply to --csv only")
        serve_dashboard = args.serve or (not topics and not args.replay)
        outputs = [p.resolve() for p in (args.save, args.html) if p]
        if len(set(outputs)) != len(outputs) or any(p.exists() for p in outputs):
            raise ValueError("Choose a distinct new file for each export. Existing files are never overwritten.")
        if not topics and not args.replay and outputs:
            raise ValueError("Specify a topic for the export")
        plan = Plan.model_validate_json(args.plan.read_bytes()) if args.plan else Plan()
        codec = TypeAdapter(list[Scan])
        source = None
        gpt = None
        if not args.replay:
            if not (args.allow_paid or args.local):
                raise ValueError("Choose --local for free matching or --allow-paid for GPT.")
            gpt = Local() if args.local else GPT(os.environ.get("OPENAI_API_KEY", ""))
        if live:
            from video_studio.config import get_settings

            key = sys.stdin.readline().strip() if args.youtube_stdin else get_settings().youtube_data_api_key
            if not key:
                raise ValueError("Set VS_YOUTUBE_DATA_API_KEY, use --youtube-stdin or supply --csv")
            source = Live(key, single_page=True)
        if args.csv:
            if not (args.start and args.end):
                raise ValueError("Use --start and --end to select a chart window")
            source = Chart(args.csv, date.fromisoformat(args.start), date.fromisoformat(args.end))
        if args.replay:
            scans = codec.validate_json(args.replay.read_bytes())
        else:
            scans = [research(topic, args.limit, source, gpt) for topic in topics]
        if args.save:
            with args.save.open("xb") as f:
                f.write(codec.dump_json(scans))
        rows = shortlist(scans, plan)
        if args.html:
            with args.html.open("x", encoding="utf8") as f:
                f.write(dashboard(rows, plan))
        if serve_dashboard:
            serve(rows, plan, source, gpt, args.limit)
        else:
            print(json.dumps({"assumptions": plan.model_dump(), "opportunities": rows}, indent=2))
        return 0
    except (ImportError, ValueError, OSError, KeyError, TypeError, httpx.HTTPError, ProviderError) as exc:
        print(f"Discovery failed — {exc}", file=sys.stderr)
        return 1
