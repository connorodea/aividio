"""`video-studio exports create | files` (and extended `video-studio export`): multi-format video & caption exports.

Supports aspect presets (`vertical`, `portrait`, `portrait45` 1080x1350, `square`, `landscape`),
30/60 fps (60 fps gated to paid plans), WebVTT (`captions.vtt`), animated GIF (`preview.gif`),
and chroma-key green-screen caption-only MP4 (`captions_greenscreen.mp4`) via the HTTP API.
"""

from __future__ import annotations

import argparse
import logging
from contextlib import contextmanager
from pathlib import Path

PRESET_CHOICES = ("vertical", "portrait45", "square", "landscape")
FPS_CHOICES = (30, 60)


@contextmanager
def _quiet_http(enabled: bool):
    """Keep httpx INFO logs off stdout/stderr when emitting machine-readable JSON."""
    http_logger = logging.getLogger("httpx")
    previous = http_logger.level
    if enabled:
        http_logger.setLevel(max(http_logger.getEffectiveLevel(), logging.WARNING))
    try:
        yield
    finally:
        http_logger.setLevel(previous)


def _attach_export_options(parser: argparse.ArgumentParser, *, preset_required: bool) -> None:
    parser.add_argument("job_id", help="Succeeded topic job UUID to export.")
    parser.add_argument(
        "--preset",
        required=preset_required,
        default="vertical",
        choices=list(PRESET_CHOICES),
        help=(
            "Target aspect ratio preset: vertical (1080x1920), "
            "portrait45 (1080x1350), square (1080x1080), or landscape (1920x1080)."
        ),
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=30,
        choices=list(FPS_CHOICES),
        help="Output frame rate: 30 or 60 (60 fps requires a paid plan).",
    )
    parser.add_argument(
        "--gif",
        action="store_true",
        help="Also render animated palette GIF (preview.gif) downloadable via GET /v1/jobs/{id}/files.",
    )
    parser.add_argument(
        "--gif-width",
        type=int,
        default=540,
        help="Even pixel width for optional preview.gif (64-1920, default: 540).",
    )
    parser.add_argument(
        "--gif-fps",
        type=int,
        default=15,
        help="Frame rate for optional preview.gif (1-30, default: 15).",
    )
    parser.add_argument(
        "--gif-max-duration-ms",
        type=int,
        default=15_000,
        help="Maximum GIF duration in milliseconds (1-60000, default: 15000).",
    )
    parser.add_argument(
        "--greenscreen-captions",
        action="store_true",
        help="Also render caption-only chroma-key MP4 (captions_greenscreen.mp4) for NLE keying.",
    )
    parser.add_argument(
        "--chroma-hex",
        default="#00FF00",
        help="Solid hex background color for green-screen captions (default: #00FF00).",
    )
    parser.add_argument("--out", default="videos", help="Output directory for downloaded files when waiting.")
    parser.add_argument("--open", action="store_true", help="Open downloaded video when finished (human mode).")
    parser.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Wait for the export to finish via SSE, falling back to polling (--no-wait returns after queueing).",
    )


def _export_create(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    fps = int(getattr(args, "fps", 30))
    include_gif = bool(getattr(args, "gif", False))
    include_gs = bool(getattr(args, "greenscreen_captions", False))
    chroma_hex = str(getattr(args, "chroma_hex", "#00FF00"))
    gif_width = int(getattr(args, "gif_width", 540))
    gif_fps = int(getattr(args, "gif_fps", 15))
    gif_max_duration_ms = int(getattr(args, "gif_max_duration_ms", 15_000))

    has_extended = (
        fps != 30
        or include_gif
        or include_gs
        or chroma_hex != "#00FF00"
        or gif_width != 540
        or gif_fps != 15
        or gif_max_duration_ms != 15_000
    )

    console = cli._console()
    with _quiet_http(as_json):
        c = cli._client()
        try:
            if has_extended or getattr(args, "cmd", None) == "exports":
                job = c.export_video(
                    args.job_id,
                    args.preset,
                    fps=fps,
                    include_gif=include_gif,
                    include_greenscreen_captions=include_gs,
                    chroma_hex=chroma_hex,
                    gif_width=gif_width,
                    gif_fps=gif_fps,
                    gif_max_duration_ms=gif_max_duration_ms,
                )
            else:
                job = c.export(args.job_id, args.preset)
        except (ClientError, httpx.HTTPError) as exc:
            return cli_output.emit_error(exc, args=args)

        label_parts = [args.preset]
        if fps != 30:
            label_parts.append(f"{fps}fps")
        if include_gif:
            label_parts.append("gif")
        if include_gs:
            label_parts.append("greenscreen")
        label = ", ".join(label_parts)

        if not getattr(args, "wait", True):
            cli_output.emit(
                job,
                lambda: console.print(f"export job [magenta]{job['id']}[/] ({label})"),
                args=args,
                quiet_value=job["id"],
            )
            return 0

        if cli_output.is_json(args) or cli_output.is_quiet(args):
            try:
                job = cli._poll_quiet(c, job["id"])
            except (ClientError, httpx.HTTPError) as exc:
                return cli_output.emit_error(exc, args=args)
            if job["status"] != "succeeded":
                return cli_output.emit_error(
                    RuntimeError(f"export {job['status']}: {job.get('error') or ''}"),
                    args=args,
                    code="job_failed",
                )
            try:
                files = cli._download_files(c, job, Path(args.out))
            except (ClientError, httpx.HTTPError) as exc:
                return cli_output.emit_error(exc, args=args)
            payload = {**job, "files": {name: str(path) for name, path in files.items()}}
            cli_output.emit(payload, args=args, quiet_value=job["id"])
            return 0

        console.print(f"export job [magenta]{job['id']}[/] ({label})")
        try:
            job = cli._watch(c, job["id"], console)
        except (ClientError, httpx.HTTPError) as exc:
            return cli_output.emit_error(exc, args=args)
        if job["status"] != "succeeded":
            console.print(f"[red]export {job['status']}:[/] {job.get('error') or ''}")
            return 1
        cli._report(c, job, Path(args.out), console, getattr(args, "open", False))
        return 0


def _export_files(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    selected = list(getattr(args, "name", None) or [])
    download_dir = getattr(args, "download", None)

    with _quiet_http(as_json):
        c = cli._client()
        try:
            data = c.export_files(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return cli_output.emit_error(exc, args=args)

        raw_files: dict[str, str] = dict(data.get("files") or {})
        if selected:
            missing = [n for n in selected if n not in raw_files]
            if missing:
                return cli_output.emit_error(
                    ClientError(f"artifact(s) not found on job {args.job_id}: {', '.join(missing)}", status=404),
                    args=args,
                )
            files_map = {n: raw_files[n] for n in selected}
        else:
            files_map = raw_files

        downloaded: dict[str, str] = {}
        if download_dir:
            dest_root = Path(download_dir)
            dest_root.mkdir(parents=True, exist_ok=True)
            try:
                for name, url in files_map.items():
                    saved = c.download(url, dest_root / name)
                    downloaded[name] = str(saved)
            except (ClientError, httpx.HTTPError) as exc:
                return cli_output.emit_error(exc, args=args)

    payload: dict[str, object] = {
        "job_id": args.job_id,
        "expires_in": data.get("expires_in"),
        "files": files_map,
    }
    if downloaded:
        payload["downloaded"] = downloaded

    if as_json:
        cli_output.emit_json(payload)
        return 0
    if cli_output.is_quiet(args):
        for name in files_map:
            print(downloaded.get(name, name))
        return 0

    console = cli._console()
    if not files_map:
        console.print(f"No downloadable export files for job {args.job_id}.")
        return 0
    table = Table(title=f"Export Files for {args.job_id}")
    table.add_column("file", style="bold")
    table.add_column("target" if downloaded else "signed_url")
    for name, url in files_map.items():
        table.add_row(name, downloaded.get(name, url))
    console.print(table)
    return 0


def _extend_export_shortcut(sub: argparse._SubParsersAction) -> None:
    """Extend the built-in `video-studio export` command with portrait45, fps, gif, and green-screen flags."""
    p = sub.choices.get("export")
    if p is None:
        return
    p.description = (
        "Re-render a finished video in another aspect ratio (vertical, portrait45 1080x1350, "
        "square, landscape) and frame rate (30 or paid 60 fps), with optional GIF and green-screen captions."
    )
    for action in p._actions:
        if "--preset" in action.option_strings:
            action.choices = list(PRESET_CHOICES)
            action.help = "Target preset: vertical, portrait45 (1080x1350), square, or landscape."
    existing = {opt for action in p._actions for opt in action.option_strings}
    if "--fps" not in existing:
        p.add_argument(
            "--fps",
            type=int,
            default=30,
            choices=list(FPS_CHOICES),
            help="Output frame rate: 30 or 60 (60 fps requires a paid plan).",
        )
    if "--gif" not in existing:
        p.add_argument(
            "--gif",
            action="store_true",
            help="Also generate animated preview.gif downloadable via GET /v1/jobs/{id}/files.",
        )
    if "--gif-width" not in existing:
        p.add_argument("--gif-width", type=int, default=540, help="Even pixel width for optional preview.gif.")
    if "--gif-fps" not in existing:
        p.add_argument("--gif-fps", type=int, default=15, help="Frame rate for optional preview.gif (1-30).")
    if "--gif-max-duration-ms" not in existing:
        p.add_argument(
            "--gif-max-duration-ms", type=int, default=15_000, help="Maximum GIF duration in milliseconds (1-60000)."
        )
    if "--greenscreen-captions" not in existing:
        p.add_argument(
            "--greenscreen-captions",
            action="store_true",
            help="Also render caption-only chroma-key MP4 (captions_greenscreen.mp4).",
        )
    if "--chroma-hex" not in existing:
        p.add_argument(
            "--chroma-hex",
            default="#00FF00",
            help="Chroma background hex color for green-screen captions (default: #00FF00).",
        )
    p.set_defaults(func=_export_create)


def register(sub: argparse._SubParsersAction) -> None:
    _extend_export_shortcut(sub)

    epilog = (
        "Examples:\n"
        "  video-studio exports create <job_id> --preset portrait45 --fps 60 --gif --greenscreen-captions --json\n"
        "  video-studio exports files <job_id> --json\n"
        "  video-studio exports files <job_id> --name captions.vtt --name preview.gif --download ./out --json"
    )
    p = sub.add_parser(
        "exports",
        help="Export videos (4:5 portrait45, 30/60 fps, GIF, WebVTT, green-screen captions) and fetch export files",
        description=(
            "Create multi-format exports from finished jobs and inspect/download signed export artifacts "
            "(output.mp4, captions.srt, captions.vtt, preview.gif, captions_greenscreen.mp4)."
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    esub = p.add_subparsers(dest="exports_cmd", required=True, metavar="COMMAND")

    c = esub.add_parser(
        "create",
        help="Queue a multi-format export (portrait45, 30/60 fps, optional GIF & green-screen captions)",
        description=(
            "POST /v1/jobs/{job_id}/exports to re-render a finished job at another preset/fps "
            "and produce optional deliverables."
        ),
    )
    _attach_export_options(c, preset_required=False)
    c.set_defaults(func=_export_create)

    f = esub.add_parser(
        "files",
        help="List or download signed export files (output.mp4, captions.vtt, preview.gif, captions_greenscreen.mp4)",
        description="GET /v1/jobs/{job_id}/files to inspect or download signed export deliverables.",
    )
    f.add_argument("job_id", help="Succeeded job UUID.")
    f.add_argument(
        "--name",
        action="append",
        help="Filter to specific artifact filename(s) (repeatable, e.g. --name captions.vtt --name preview.gif).",
    )
    f.add_argument(
        "--download",
        metavar="DIR",
        help="Download matching export artifacts into DIR.",
    )
    f.set_defaults(func=_export_files)
