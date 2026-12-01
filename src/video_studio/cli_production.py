"""Command line entry points for the local production planning workflow."""

import argparse
import sys
from pathlib import Path

from video_studio.cli import subcommands


def configure_plan(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("brief", type=Path, help="Episode brief with cited fact cards (JSON)")
    parser.add_argument("observations", type=Path, help="Captured search and reference observations (JSON)")
    parser.add_argument("run_dir", type=Path, help="Directory for the checkpoint and editable outputs")
    parser.add_argument(
        "--provider", choices=("openrouter", "ollama"), help="Default: OpenRouter, or Ollama with a model digest"
    )
    parser.add_argument("--model", help="OpenRouter model ID or installed Ollama name and tag")
    parser.add_argument(
        "--max-usd", type=float, default=1.0, help="Stop before the next agent call at this recorded spend"
    )
    parser.add_argument("--model-digest", help="Full SHA-256 digest of the installed model")
    parser.add_argument("--endpoint", help="Local Ollama HTTP endpoint")
    parser.add_argument(
        "--retry-stage",
        choices=("research", "keywords", "script", "storyboard", "image_prompts"),
        help="Retry an interrupted or failed role",
    )
    parser.add_argument("--feedback", default="", help="Editorial guidance for the retried role")


def configure_capture(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("output", type=Path, help="New path for the observation snapshot (JSON)")
    parser.add_argument("--seed", action="append", required=True, help="YouTube search phrase (repeatable)")
    parser.add_argument("--youtube-id", help="Include public listing metadata for a reference video")
    parser.add_argument("--local-film", type=Path, help="Measure cuts in a local reference video")


def _run(args: argparse.Namespace) -> int:
    import httpx
    from pydantic import ValidationError

    from video_studio.providers.base import ProviderError

    if args.production_cmd == "plan":
        from video_studio.production.planner import run
    elif args.production_cmd == "costs":
        from video_studio.production.costs import run
    else:
        from video_studio.production.capture import run

    try:
        return run(args)
    except ValidationError as exc:
        issues = exc.errors(include_input=False, include_url=False)
        error = ", ".join(f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}" for issue in issues[:3])
    except (ValueError, OSError, httpx.HTTPError, ProviderError) as exc:
        error = str(exc)
    print(f"production {args.production_cmd}: {error}", file=sys.stderr)
    return 1


def _styles(args: argparse.Namespace) -> int:
    import json

    from video_studio.production.styles import catalog

    print(json.dumps(catalog(), indent=2, ensure_ascii=False))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.production.moneyprinter import register as register_moneyprinter
    from video_studio.production.motion import register as register_motion

    group = subcommands(sub, "production", help="Plan a video sequence with AI production agents")
    register_motion(group)
    register_moneyprinter(group)
    plan = group.add_parser("plan", help="Research, write and storyboard a sequence with one image style")
    configure_plan(plan)
    plan.set_defaults(func=_run)
    costs = group.add_parser("costs", help="Show actual agent charges for one episode, including retries")
    costs.add_argument("run_dirs", type=Path, nargs="+", help="One or more run directories for the same episode")
    costs.add_argument("--json", action="store_true", help="Print machine-readable receipts")
    costs.set_defaults(func=_run)
    capture = group.add_parser("capture", help="Collect search suggestions and reference observations")
    configure_capture(capture)
    capture.set_defaults(func=_run)
    group.add_parser("styles", help="List image style IDs and their prompt recipes").set_defaults(func=_styles)
