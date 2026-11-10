"""`video-studio assets list | upload | delete` (CLI-06): the tenant's B-roll library clips, from /v1/assets.
Captioned videos match these clips against the narration."""

import argparse
import json
import sys
from pathlib import Path

# same as asset_library.VIDEO_SUFFIXES, not imported so the CLI needs no server code
_SUFFIXES = (".mp4", ".mov", ".webm", ".mkv")


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli

    assets = cli._client().assets()
    console = cli._console()
    if args.json:
        console.print_json(json.dumps(assets))
        return 0
    if not assets:
        console.print("no assets yet: add one with `video-studio assets upload FILE`")
        return 0
    from rich.table import Table

    t = Table(title="B-roll library")
    for col in ("name", "size (bytes)", "tags", "license", "author"):
        t.add_column(col)
    for a in assets:
        t.add_row(
            a["name"],
            str(a["size_bytes"]),
            ", ".join(a.get("tags") or []),
            a.get("license") or "",
            a.get("author") or "",
        )
    console.print(t)
    return 0


def _upload(args: argparse.Namespace) -> int:
    from video_studio import cli

    path = Path(args.file).expanduser()
    if not path.is_file():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 1
    if path.suffix.lower() not in _SUFFIXES:
        print(f"error: {path.name} must end in {', '.join(sorted(_SUFFIXES))}", file=sys.stderr)
        return 1
    asset = cli._client().upload_asset(path, tags=args.tags, license=args.license, author=args.author)
    cli._console().print(f"uploaded {asset['name']} ({asset['size_bytes']} bytes)")
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    if not cli.confirm_delete(console, f"Delete asset {args.name} from the library? It cannot be recovered.", args.yes):
        return 1
    result = cli._client().delete_asset(args.name)
    console.print(f"deleted {result['deleted']}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "assets", help="The B-roll clip library that videos match against the narration")
    p = g.add_parser("list", help="Clips in the library: name, size, tags, license, author")
    p.add_argument("--json", action="store_true", help="print the raw JSON")
    p.set_defaults(func=_list)
    p = g.add_parser("upload", help="Add a clip (.mp4, .mov, .webm or .mkv) to the library")
    p.add_argument("file")
    p.add_argument("--tags", default="", help="comma-separated words B-roll matches on")
    p.add_argument("--license", default="", help="shown in the video's credits")
    p.add_argument("--author", default="")
    p.set_defaults(func=_upload)
    p = g.add_parser("delete", help="Remove a clip from the library")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p.set_defaults(func=_delete)
