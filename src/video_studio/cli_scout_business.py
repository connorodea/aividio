"""Scout commercial screen. Explicit network modes, no implicit spend or persistence."""

from pathlib import Path


def register(sub):
    p = sub.add_parser("scout-business", help="Compare owned and managed faceless niches")
    p.add_argument("folder", type=Path, help="Directory containing Scout CSV and JSON inputs")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--collect", metavar="YYYY-MM-01", help="Fetch 24 complete Wikimedia months and print JSON")
    mode.add_argument("--evidence", action="store_true", help="Print evidence for AI Scout")
    mode.add_argument("--youtube", metavar="NICHE", help="Check one candidate using a YouTube Data API key on stdin")
    mode.add_argument("--ai", metavar="TOPIC", help="Opt in to one potentially paid Scout idea request")
    mode.add_argument("--ideas", type=Path, help="Include variants from an existing Scout JSON report")
    p.set_defaults(func=_run)


def _run(args):
    import json
    import sys
    import time
    from datetime import UTC, date, datetime

    import httpx

    from video_studio.intel.outliers import YouTubeDataApiOutlierProvider
    from video_studio.providers.base import ProviderError
    from video_studio.scout.business import Assumptions, candidates, discover, evidence, observations
    from video_studio.scout.collection import channel_sample, collect
    from video_studio.scout.comparison import report
    from video_studio.scout.niches import ScoutError, ScoutReport, run_scout

    try:
        rows = candidates(args.folder)
        if args.collect:
            start = date.fromisoformat(args.collect)
            payload = {}
            with httpx.Client(
                headers={"User-Agent": "AividioScout/1.0 (https://github.com/connorodea/aividio)"}, timeout=20
            ) as client:
                for c in rows:
                    payload[c.article] = collect(client, c.article, start).model_dump(mode="json")
                    time.sleep(0.5)
            print(json.dumps(payload, indent=2))
            return 0
        data = observations(args.folder, rows)
        if args.evidence:
            print(json.dumps([e.model_dump() for e in evidence(data)], indent=2))
            return 0
        p = Assumptions.model_validate_json((args.folder / "model.json").read_bytes())
        variants = discover(rows, ScoutReport.model_validate_json(args.ideas.read_bytes())) if args.ideas else []
        if args.ai:
            from video_studio.config import get_settings

            settings = get_settings()
            ideas = run_scout(
                f"{args.ai}. Suggest narrow faceless series, each linked to exactly one relevant article ID. "
                "Treat readership solely as article interest. Do not predict sales, audience or earnings.",
                api_key=settings.openrouter_api_key,
                model=settings.openrouter_model,
                evidence=evidence(data),
            )
            variants = discover(rows, ideas)
            if not variants:
                raise ValueError("Scout returned no distinct, single-source ideas")
        sample = None
        if args.youtube is not None:
            if args.youtube not in {c.niche for c in rows}:
                raise ValueError("Supply one exact candidate name")
            if sys.stdin.isatty():
                raise ValueError("Pipe a YouTube Data API key on stdin")
            provider = YouTubeDataApiOutlierProvider(sys.stdin.readline().strip(), single_page=True)
            sample = channel_sample(provider, args.youtube, datetime.now(UTC).date())
        print(report(rows, data, p, sample, variants), end="")
        return 0
    except (ScoutError, ValueError, KeyError, TypeError, OSError, httpx.HTTPError, ProviderError) as exc:
        print(f"Scout research failed — {exc}", file=sys.stderr)
        return 1
