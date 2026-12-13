"""`video-studio uploads list|show|add|put|delete` (CLI-07): your uploaded source and voiceover files, over
GET/POST/PATCH/DELETE /v1/uploads and signed direct PUT URLs. `add` uses the same resumable chunked upload as
`caption` (and supports `--resume UPLOAD_ID`), `show` inspects one upload, and `put` streams directly to a signed
import or drive-media PUT URL with automatic retries."""

import argparse
import sys
from pathlib import Path


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().uploads(limit=args.limit)
    cli_output.emit_table(
        rows,
        ("id", "kind", "filename", "status", "size_bytes", "duration_s", "created_at"),
        lambda u: (
            str(u.get("id", "")),
            str(u.get("kind") or ""),
            str(u.get("filename", "")),
            str(u.get("status", "")),
            str(u.get("size_bytes", "")),
            f"{u['duration_ms'] / 1000:.1f}" if u.get("duration_ms") else "",
            str(u.get("created_at") or ""),
        ),
        title="Uploads",
        empty_message="no uploads",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    up = cli._client().get_upload(args.upload_id)

    def _render() -> None:
        console = cli._console()
        t = Table(title=f"Upload {up.get('id', args.upload_id)}")
        t.add_column("field")
        t.add_column("value")
        fields = (
            "id",
            "kind",
            "filename",
            "status",
            "content_type",
            "size_bytes",
            "received_bytes",
            "duration_ms",
            "width",
            "height",
            "sha256",
            "chunk_size",
            "max_bytes",
            "max_duration_s",
            "created_at",
            "completed_at",
            "error",
        )
        for key in fields:
            if key in up and up[key] is not None:
                t.add_row(key, str(up[key]))
        console.print(t)

    cli_output.emit(up, _render, args=args, quiet_value=str(up.get("id", args.upload_id)))
    return 0


def _resume_with_progress(c, upload_id: str, src: Path, console) -> dict:
    from rich.progress import BarColumn, DownloadColumn, Progress, TransferSpeedColumn

    with Progress("uploading", BarColumn(), DownloadColumn(), TransferSpeedColumn(), console=console) as bar:
        task = bar.add_task("upload", total=src.stat().st_size)
        return c.resume_upload(upload_id, src, lambda sent, _total: bar.update(task, completed=sent))


def _add(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    src = Path(args.file).expanduser()
    if not src.is_file():
        if cli_output.is_json(args):
            return cli_output.emit_error(FileNotFoundError(f"no such file: {src}"), args=args, code="file_not_found")
        console.print(f"[red]no such file:[/] {src}")
        return 1
    client = cli._client()
    headless = cli_output.is_json(args) or cli_output.is_quiet(args)
    if args.resume:
        up = (
            client.resume_upload(args.resume, src)
            if headless
            else _resume_with_progress(client, args.resume, src, console)
        )
    else:
        up = client.upload(src) if headless else cli.upload_with_progress(client, src, console)
    if up.get("status") != "ready":
        if cli_output.is_json(args):
            return cli_output.emit_error(
                RuntimeError(f"upload rejected: {up.get('error') or up}"), args=args, code="upload_rejected"
            )
        console.print(f"[red]upload rejected:[/] {up.get('error') or up}")
        return 1
    cli_output.emit(up, lambda: console.print(f"upload [magenta]{up['id']}[/] ready"), args=args, quiet_value=up["id"])
    return 0


def _put(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    src = Path(args.file).expanduser()
    if not src.is_file():
        if cli_output.is_json(args):
            return cli_output.emit_error(FileNotFoundError(f"no such file: {src}"), args=args, code="file_not_found")
        print(f"error: no such file: {src}", file=sys.stderr)
        return 1
    if args.retries < 0:
        if cli_output.is_json(args):
            return cli_output.emit_error(ValueError("--retries must be >= 0"), args=args, code="usage_error")
        print("error: --retries must be >= 0", file=sys.stderr)
        return cli_output.EXIT_USAGE
    client = cli._client()
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        result = client.put_direct_upload(args.upload_url, src, retries=args.retries)
        cli_output.emit(result, args=args, quiet_value=str(result.get("status", "")))
        return 0
    console = cli._console()
    from rich.progress import BarColumn, DownloadColumn, Progress, TransferSpeedColumn

    with Progress("uploading", BarColumn(), DownloadColumn(), TransferSpeedColumn(), console=console) as bar:
        task = bar.add_task("put", total=src.stat().st_size)
        result = client.put_direct_upload(
            args.upload_url,
            src,
            retries=args.retries,
            on_progress=lambda sent, _total: bar.update(task, completed=sent),
        )
    console.print(
        f"uploaded [bold]{src.name}[/] "
        f"({result['size_bytes']} bytes, HTTP {result['status']}, attempts={result['attempts']})"
    )
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    question = f"Delete upload {args.upload_id[:8]} from the server? It cannot be recovered."
    if not cli.confirm_delete(console, question, args.yes):
        return 1
    deleted = cli._client().delete_upload(args.upload_id)
    payload = deleted if isinstance(deleted, dict) else {"id": args.upload_id, "deleted": True}
    cli_output.emit(
        payload,
        lambda: console.print(f"upload {args.upload_id[:8]} deleted"),
        args=args,
        quiet_value=args.upload_id,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import limit_1_100, subcommands

    g = subcommands(sub, "uploads", help="Your uploaded source and voiceover files: list, show, add, put or delete")
    p = g.add_parser("list", help="List your uploads")
    p.add_argument("--limit", type=limit_1_100, default=20, help="how many to show (1-100, default 20)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p.set_defaults(func=_list)
    p = g.add_parser("show", help="Show one upload's metadata and received byte offset")
    p.add_argument("upload_id")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p.set_defaults(func=_show)
    p = g.add_parser("add", help="Upload a video or .wav/.mp3/.m4a/.flac voiceover and print its id")
    p.add_argument("file")
    p.add_argument("--resume", metavar="UPLOAD_ID", help="resume an existing pending upload from its received offset")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p.set_defaults(func=_add)
    p = g.add_parser("put", help="Stream a file to a signed direct PUT URL (import-uploads / drive-media) with retries")
    p.add_argument("upload_url", help="signed upload_url returned by a direct import request")
    p.add_argument("file", help="local file whose exact size matches the reservation")
    p.add_argument(
        "--retries", type=int, default=5, help="retry attempts on transient network/5xx/409 errors (default 5)"
    )
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p.set_defaults(func=_put)
    p = g.add_parser("delete", help="Delete an upload (refused while a job is using it)")
    p.add_argument("upload_id")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p.set_defaults(func=_delete)
