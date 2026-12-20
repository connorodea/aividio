"""`video-studio assets list | upload | delete` (CLI-06): the tenant's B-roll library clips, from /v1/assets.
Captioned videos match these clips against the narration."""

import argparse
from pathlib import Path

# same as asset_library.VIDEO_SUFFIXES, not imported so the CLI needs no server code
_SUFFIXES = (".mp4", ".mov", ".webm", ".mkv")


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    assets = cli._client().assets()
    cli_output.emit_table(
        assets,
        ("name", "size (bytes)", "tags", "license", "author"),
        lambda a: (
            a["name"],
            str(a["size_bytes"]),
            ", ".join(a.get("tags") or []),
            a.get("license") or "",
            a.get("author") or "",
        ),
        title="B-roll library",
        empty_message="no assets yet: add one with `video-studio assets upload FILE`",
        id_key="name",
        args=args,
    )
    return 0


def _upload(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    path = Path(args.file).expanduser()
    if not path.is_file():
        return cli_output.emit_error(FileNotFoundError(f"file not found: {path}"), args=args, code="file_not_found")
    if path.suffix.lower() not in _SUFFIXES:
        return cli_output.emit_error(
            ValueError(f"{path.name} must end in {', '.join(sorted(_SUFFIXES))}"),
            args=args,
            code="invalid_file",
        )
    asset = cli._client().upload_asset(path, tags=args.tags, license=args.license, author=args.author)
    cli_output.emit(
        asset,
        lambda: cli._console().print(f"uploaded {asset['name']} ({asset['size_bytes']} bytes)"),
        args=args,
        quiet_value=asset["name"],
    )
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    if not cli.confirm_delete(console, f"Delete asset {args.name} from the library? It cannot be recovered.", args.yes):
        return 1
    result = cli._client().delete_asset(args.name)
    cli_output.emit(
        result,
        lambda: console.print(f"deleted {result['deleted']}"),
        args=args,
        quiet_value=result["deleted"],
    )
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
