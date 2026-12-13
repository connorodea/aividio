"""`video-studio reframe`: face-tracking 9:16 auto-reframe for landscape sources over /v1/reframe.

Subcommands:
  status    Show MediaPipe, built-in active-speaker detector, and FFmpeg availability
  create    Queue a 9:16 face-tracking auto-reframe job from an upload ID, job ID, or local file
  list      List this tenant's auto-reframe jobs, newest first
  show      Inspect one auto-reframe job, its telemetry, verify.json, and signed download links
  verify    Read verify.json (tracking mode, center-crop fallback, speaker-in-frame ratio)
  download  Download output.mp4 or verify.json for a succeeded auto-reframe job
"""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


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


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _fail(exc: Exception | str, *, args: argparse.Namespace | None = None) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)), args=args)


def _confirm_overwrite(dest: Path, *, yes: bool, as_json: bool) -> bool:
    if not dest.exists():
        return True
    if dest.is_dir():
        raise ValueError(f"output path is a directory: {dest}")
    if yes or as_json or not sys.stdin.isatty():
        if not yes:
            raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
        return True
    answer = input(f"Overwrite existing file {dest}? [y/N]: ")
    return answer.strip().lower() in {"y", "yes"}


def _status(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().reframe_status()
        except (ClientError, httpx.HTTPError) as exc:
            return _fail(exc, args=args)
    if as_json:
        _emit_json(data)
        return 0

    table = Table(title="Auto-Reframe Status")
    for col in ("component", "available", "license", "detail"):
        table.add_column(col)
    table.add_row("ffmpeg", "yes" if data.get("ffmpeg") else "no", "LGPL/GPL", "required for reframe rendering")
    table.add_row("ffprobe", "yes" if data.get("ffprobe") else "no", "LGPL/GPL", "required for source verification")
    for name, info in (data.get("detectors") or {}).items():
        table.add_row(
            name,
            "yes" if info.get("available") else "no",
            str(info.get("license") or ""),
            str(info.get("detail") or ""),
        )
    console = cli._console()
    console.print(table)
    console.print(f"default detector: [bold]{data.get('default_detector')}[/]")
    return 0


def _create(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    sources = [bool(args.upload_id), bool(args.job_id), bool(args.file)]
    if sum(sources) != 1:
        return _fail("supply exactly one of --upload-id, --job-id, or --file", args=args)

    download_dest: Path | None = Path(args.download).expanduser() if args.download else None
    if download_dest is not None:
        try:
            if not _confirm_overwrite(download_dest, yes=bool(args.yes), as_json=as_json):
                print("aborted", file=sys.stderr)
                return 1
        except (OSError, ValueError) as exc:
            return _fail(exc, args=args)

    with _quiet_http(as_json):
        client = cli._client()
        source_upload_id = args.upload_id
        source_job_id = args.job_id
        try:
            if args.file:
                src_path = Path(args.file).expanduser()
                if not src_path.is_file():
                    return _fail(f"video file not found: {src_path}", args=args)
                uploaded = client.upload(src_path)
                source_upload_id = str(uploaded["id"])

            job = client.create_reframe(
                source_upload_id=source_upload_id,
                source_job_id=source_job_id,
                detector=args.detector,
                output_width=args.width,
                output_height=args.height,
                fps=args.fps,
                sample_fps=args.sample_fps,
                min_face_ratio=args.min_face_ratio,
                min_hold_s=args.min_hold_s,
                max_pan_px_per_sec=args.max_pan,
                deadband_px=args.deadband,
                smoothing_alpha=args.smoothing,
                idempotency_key=getattr(args, "idempotency_key", None),
            )

            need_wait = bool(args.wait or download_dest is not None)
            if need_wait and job.get("status") not in TERMINAL_STATUSES:
                waited = client.wait_for_job(str(job["id"]))
                job = client.get_reframe(str(waited["id"]))

            saved_path: str | None = None
            if download_dest is not None:
                if job.get("status") != "succeeded":
                    return _fail(
                        f"reframe job {job.get('id')} finished with status {job.get('status')!r}",
                        args=args,
                    )
                client.download_reframe_file(str(job["id"]), "output.mp4", download_dest)
                saved_path = str(download_dest)
        except (ClientError, httpx.HTTPError, OSError, ValueError) as exc:
            return _fail(exc, args=args)

    payload: dict[str, Any] = dict(job)
    if saved_path is not None:
        payload["downloaded_to"] = saved_path

    if as_json:
        _emit_json(payload)
        return 0 if payload.get("status") not in {"failed", "cancelled"} else 1

    console = cli._console()
    console.print(f"[green]reframe[/] job [magenta]{payload.get('id')}[/] status=[bold]{payload.get('status')}[/]")
    if isinstance(payload.get("reframe"), dict):
        rf = payload["reframe"]
        console.print(
            f"mode={rf.get('mode')} fallback={rf.get('fallback_center_crop')} "
            f"detector={rf.get('detector')} in_frame={rf.get('speaker_in_frame_ratio')}"
        )
    if saved_path is not None:
        console.print(f"saved: {saved_path}")
    return 0 if payload.get("status") not in {"failed", "cancelled"} else 1


def _list(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().list_reframes(limit=args.limit, before=args.before)
        except (ClientError, httpx.HTTPError) as exc:
            return _fail(exc, args=args)
    if as_json:
        _emit_json(rows)
        return 0

    console = cli._console()
    if not rows:
        console.print("No auto-reframe jobs found.")
        return 0
    table = Table(title=f"Auto-Reframe Jobs ({len(rows)})")
    for col in ("id", "status", "mode", "fallback", "created_at", "topic"):
        table.add_column(col)
    for row in rows:
        rf = ((row.get("result") or {}).get("reframe") or {}) if isinstance(row.get("result"), dict) else {}
        table.add_row(
            str(row.get("id", ""))[:8],
            str(row.get("status", "")),
            str(rf.get("mode") or ""),
            str(rf.get("fallback_center_crop", "")),
            str(row.get("created_at") or "")[:19].replace("T", " "),
            str(row.get("topic") or "")[:40],
        )
    console.print(table)
    return 0


def _show(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            job = cli._client().get_reframe(args.job_id, wait_s=args.wait_s)
        except (ClientError, httpx.HTTPError) as exc:
            return _fail(exc, args=args)
    if as_json:
        _emit_json(job)
        return 0

    table = Table(title=f"Auto-Reframe Job {job.get('id', args.job_id)}", show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    rf = job.get("reframe") or {}
    for label, value in (
        ("id", job.get("id")),
        ("status", job.get("status")),
        ("stage", job.get("stage")),
        ("progress", job.get("progress")),
        ("topic", job.get("topic")),
        ("mode", rf.get("mode")),
        ("fallback_center_crop", rf.get("fallback_center_crop")),
        ("fallback_reason", rf.get("fallback_reason")),
        ("detector", rf.get("detector")),
        ("speaker_in_frame_ratio", rf.get("speaker_in_frame_ratio")),
        ("output_resolution", rf.get("output_resolution")),
        ("error", job.get("error")),
    ):
        if value is not None:
            table.add_row(label, str(value))
    cli._console().print(table)
    return 0


def _verify(args: argparse.Namespace) -> int:
    import json

    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().get_reframe_verify(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _fail(exc, args=args)
    if as_json:
        _emit_json(data)
        return 0
    cli._console().print_json(json.dumps(data))
    return 0


def _download(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    dest = Path(args.out).expanduser()
    try:
        if not _confirm_overwrite(dest, yes=bool(args.yes), as_json=as_json):
            print("aborted", file=sys.stderr)
            return 1
    except (OSError, ValueError) as exc:
        return _fail(exc, args=args)

    with _quiet_http(as_json):
        try:
            saved = cli._client().download_reframe_file(args.job_id, args.file, dest)
        except (ClientError, httpx.HTTPError, OSError) as exc:
            return _fail(exc, args=args)
    result = {"job_id": args.job_id, "file": args.file, "path": str(saved), "bytes": saved.stat().st_size}
    if as_json:
        _emit_json(result)
        return 0
    cli._console().print(f"Downloaded [bold]{args.file}[/] to {saved} ({result['bytes']} bytes).")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import limit_1_100, subcommands

    g = subcommands(
        sub,
        "reframe",
        help="Face-tracking 9:16 auto-reframe for landscape sources: status, create, list, show, verify, download",
    )

    p = g.add_parser("status", help="Show face-tracking detector and FFmpeg availability")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_status)

    p = g.add_parser("create", help="Queue a 9:16 face-tracking auto-reframe job for a landscape video")
    p.add_argument("--upload-id", dest="upload_id", help="ready tenant-owned video upload UUID")
    p.add_argument("--job-id", dest="job_id", help="succeeded tenant-owned job UUID with a video output")
    p.add_argument("--file", help="local landscape video path (uploaded over HTTP before queuing reframe)")
    p.add_argument(
        "--detector",
        default="auto",
        choices=("auto", "mediapipe", "builtin"),
        help="face detector backend (default: auto)",
    )
    p.add_argument("--width", type=int, default=1080, help="even output width in pixels (default: 1080)")
    p.add_argument("--height", type=int, default=1920, help="even output height in pixels (default: 1920)")
    p.add_argument("--fps", type=int, default=30, help="output frame rate 15-60 (default: 30)")
    p.add_argument(
        "--sample-fps", dest="sample_fps", type=float, default=12.0, help="analysis sampling fps (default: 12)"
    )
    p.add_argument(
        "--min-face-ratio",
        dest="min_face_ratio",
        type=float,
        help="minimum fraction of frames with a face before falling back to center crop",
    )
    p.add_argument(
        "--min-hold-s", dest="min_hold_s", type=float, help="minimum seconds to hold active speaker before switching"
    )
    p.add_argument("--max-pan", dest="max_pan", type=float, help="maximum horizontal pan speed in pixels/sec")
    p.add_argument("--deadband", type=float, help="deadband in pixels to suppress micro-jitter")
    p.add_argument("--smoothing", type=float, help="exponential smoothing alpha (0..1]")
    p.add_argument("--idempotency-key", dest="idempotency_key", help="idempotency key for safe retries")
    p.add_argument("--wait", action="store_true", help="wait for the reframe job to finish")
    p.add_argument("--download", metavar="PATH", help="wait and download output.mp4 to PATH")
    p.add_argument("--yes", action="store_true", help="overwrite existing output path without prompting")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="List this tenant's auto-reframe jobs, newest first")
    p.add_argument("--limit", type=limit_1_100, default=20, help="maximum jobs to return (1-100)")
    p.add_argument("--before", metavar="ISO_TIMESTAMP", help="only jobs created before this UTC ISO timestamp")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show one auto-reframe job, telemetry, verify.json, and signed download links")
    p.add_argument("job_id", help="auto-reframe job UUID")
    p.add_argument("--wait-s", dest="wait_s", type=int, default=0, help="long-poll up to 30 seconds for completion")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_show)

    p = g.add_parser("verify", help="Show verify.json telemetry for a succeeded auto-reframe job")
    p.add_argument("job_id", help="auto-reframe job UUID")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_verify)

    p = g.add_parser("download", help="Download output.mp4 or verify.json from a succeeded auto-reframe job")
    p.add_argument("job_id", help="auto-reframe job UUID")
    p.add_argument("--file", default="output.mp4", choices=("output.mp4", "verify.json"), help="artifact to download")
    p.add_argument("-o", "--out", required=True, metavar="PATH", help="destination file path")
    p.add_argument("--yes", action="store_true", help="overwrite existing destination file without prompting")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_download)
