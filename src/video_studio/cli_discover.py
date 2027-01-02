"""Run a single-user niche discovery job or interactive Scout."""

from pathlib import Path


def register(sub):
    p = sub.add_parser("discover", help="Discover commercial faceless video niches with local AI")
    p.add_argument("topics", nargs="*", help="Broad English topics, one per argument")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="Query public catalogs and download MiniLM on first run")
    mode.add_argument("--replay", type=Path, help="Rerun a saved scan with the cached model offline")
    p.add_argument("--limit", type=int, choices=range(1, 11), default=5)
    p.add_argument("--youtube-stdin", action="store_true", help="Use your own YouTube API quota for one topic")
    p.add_argument("--save", type=Path, help="Save research inputs for offline replay")
    p.add_argument("--html", type=Path, help="Export a self-contained interactive report")
    p.add_argument("--plan", type=Path, help="Financial scenario JSON")
    p.add_argument("--serve", action="store_true", help="Launch the local research app on 127.0.0.1:8787")
    p.set_defaults(func=run)


def run(args):
    import json
    import sys

    import httpx
    from pydantic import TypeAdapter

    from video_studio.intel.outliers import YouTubeDataApiOutlierProvider
    from video_studio.providers.base import ProviderError
    from video_studio.scout.discovery import MiniLM, Plan, Scan, research, shortlist
    from video_studio.scout.interface import dashboard, serve

    try:
        topics = list(dict.fromkeys(s.strip().lower() for s in args.topics if s.strip()))
        if args.youtube_stdin and (not args.live or len(topics) != 1 or args.serve or sys.stdin.isatty()):
            raise ValueError("Pipe your key to one --live topic without --serve")
        if args.replay and topics:
            raise ValueError("Replay uses topics from the scan")
        if not topics and args.live and not args.serve:
            topics = ["gardening", "photography", "programming", "drawing", "sewing", "chess"]
        plan = Plan.model_validate_json(args.plan.read_bytes()) if args.plan else Plan()
        codec = TypeAdapter(list[Scan])
        provider = (
            YouTubeDataApiOutlierProvider(sys.stdin.readline().strip(), single_page=True)
            if args.youtube_stdin
            else None
        )
        with httpx.Client(
            timeout=25, headers={"User-Agent": "AividioScout/1.0 (https://github.com/connorodea/aividio)"}
        ) as c:
            encoder = MiniLM(Path.home() / ".cache/aividio/scout", c if args.live else None)
            if args.replay:
                scans = codec.validate_json(args.replay.read_bytes())
            else:
                scans = [research(topic, args.limit, c, encoder, provider) for topic in topics]
            if args.save:
                args.save.write_bytes(codec.dump_json(scans))
            rows = shortlist(scans, encoder, plan)
            if args.html:
                args.html.write_text(dashboard(rows, plan), encoding="utf8")
            if args.serve:
                serve(rows, plan, c if args.live else None, encoder, args.limit)
            else:
                print(json.dumps({"assumptions": plan.model_dump(), "opportunities": rows}, indent=2))
        return 0
    except (ImportError, ValueError, OSError, KeyError, TypeError, httpx.HTTPError, ProviderError) as exc:
        print(f"Discovery failed — {exc}", file=sys.stderr)
        return 1
