import argparse
import json
import sys
from pathlib import Path

from video_studio.config import get_settings


def _render(args: argparse.Namespace) -> int:
    from video_studio.pipeline import build_providers, run_pipeline

    settings = get_settings()
    summary = run_pipeline(args.topic, Path(args.out), build_providers(settings), settings,
                           on_stage=lambda s: print(f"stage: {s}", file=sys.stderr))
    print(json.dumps(summary, indent=2))
    return 0


def _create_tenant(args: argparse.Namespace) -> int:
    from video_studio.db import create_tenant, session_scope

    with session_scope() as db:
        tenant, key = create_tenant(db, args.name)
        print(json.dumps({"tenant_id": str(tenant.id), "api_key": key}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="video-studio")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render", help="Run the full pipeline locally for one topic")
    r.add_argument("topic")
    r.add_argument("--out", required=True, help="Job directory")
    r.set_defaults(func=_render)
    t = sub.add_parser("create-tenant", help="Create a tenant and print its API key once")
    t.add_argument("name")
    t.set_defaults(func=_create_tenant)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
