"""`video-studio longform policy | templates | validate | create | list | show | cancel | verify | download`
(VS-15-003): Long-form 16:9 jobs — orientation and duration limits per template and plan over `/v1/longform`.

Every subcommand calls the live HTTP API via `Client` (no local DB shortcuts), supports `--json`
(one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY
is active, and returns a semantic non-zero exit code on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from video_studio.cli import subcommands

LONGFORM_EPILOG = """Examples:
  video-studio longform policy --json
  video-studio longform templates --json
  video-studio longform validate --template landscape-explainer --orientation 16:9 --duration 300 --json
  video-studio longform create --template landscape-explainer --topic "Distributed systems" --duration 240 --json
  video-studio longform create --spec episode.json --idempotency-key ep-001 --json
  video-studio longform list --status succeeded --json
  video-studio longform show <job_id> --json
  video-studio longform cancel <job_id> --yes --json
  video-studio longform verify <job_id> --json
  video-studio longform download <job_id> --file output.mp4 -o episode.mp4 --yes --json
"""


def _is_json(args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    return bool(getattr(args, "json", False) or cli_output.is_json(args))


def _emit(data: Any, args: argparse.Namespace) -> None:
    from video_studio import cli, cli_output

    if _is_json(args):
        cli_output.emit_json(data)
        return
    cli._console().print_json(json.dumps(data, default=str))


def _fail(exc: Exception | str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    err = exc if isinstance(exc, BaseException) else RuntimeError(str(exc))
    return cli_output.emit_error(err, args=args)


def _read_json_file(path_str: str, label: str) -> dict[str, Any]:
    if path_str == "-":
        raw = sys.stdin.read()
    else:
        path = Path(path_str).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"{label} file not found: {path}")
        raw = path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    return parsed


def _policy(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().longform_policy()
    except ClientError as exc:
        return _fail(exc, args)
    if _is_json(args):
        _emit(data, args)
        return 0
    table = Table(title=f"Long-form Policy ({data.get('plan', '')})", show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value", overflow="fold")
    for key in (
        "plan",
        "longform_allowed",
        "max_video_seconds",
        "shorts_max_seconds",
        "monthly_render_seconds",
        "render_seconds_used",
        "render_seconds_remaining",
        "max_concurrent_jobs",
        "jobs_running",
        "supported_orientations",
        "decision_ref",
    ):
        val = data.get(key)
        table.add_row(key, ", ".join(val) if isinstance(val, list) else str(val))
    cli._console().print(table)
    return 0


def _templates(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().longform_templates()
    except ClientError as exc:
        return _fail(exc, args)
    cli_output.emit_table(
        rows,
        ("id", "origin", "aspect", "canvas", "max_s", "allowed", "name"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("origin", "")),
            str(r.get("aspect_ratio", "")),
            "x".join(str(x) for x in (r.get("canvas") or [])),
            str(r.get("effective_max_duration_s", "")),
            "yes" if r.get("allowed_on_plan") else "no",
            str(r.get("name", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _validate(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        payload: dict[str, Any] = _read_json_file(args.spec, "--spec") if args.spec else {}
    except (FileNotFoundError, ValueError) as exc:
        return _fail(exc, args)

    if args.template is not None:
        payload["template"] = args.template
    elif "template" not in payload:
        payload["template"] = "landscape-explainer"
    if args.orientation is not None:
        payload["orientation"] = args.orientation
    if args.duration is not None:
        payload["target_duration_s"] = args.duration
    if args.script_file is not None:
        p = Path(args.script_file).expanduser()
        if not p.is_file():
            return _fail(FileNotFoundError(f"--script-file not found: {p}"), args)
        payload["script"] = p.read_text(encoding="utf-8")

    try:
        data = cli._client().longform_validate(payload)
    except ClientError as exc:
        return _fail(exc, args)
    _emit(data, args)
    return 0 if data.get("valid") and data.get("allowed") else cli_output.EXIT_VALIDATION


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        payload: dict[str, Any] = _read_json_file(args.spec, "--spec") if args.spec else {}
    except (FileNotFoundError, ValueError) as exc:
        return _fail(exc, args)

    if args.topic is not None:
        payload["topic"] = args.topic
    if args.template is not None:
        payload["template"] = args.template
    elif "template" not in payload:
        payload["template"] = "landscape-explainer"
    if args.orientation is not None:
        payload["orientation"] = args.orientation
    if args.duration is not None:
        payload["target_duration_s"] = args.duration
    if args.min_duration is not None:
        payload["min_duration_s"] = args.min_duration
    if args.fps is not None:
        payload["fps"] = args.fps
    if args.voice is not None:
        payload["voice"] = args.voice
    if args.speed is not None:
        payload["speed"] = args.speed
    if args.visuals is not None:
        payload["visuals"] = args.visuals
    if args.script is not None:
        payload["script"] = args.script
    if args.script_file is not None:
        p = Path(args.script_file).expanduser()
        if not p.is_file():
            return _fail(FileNotFoundError(f"--script-file not found: {p}"), args)
        payload["script"] = p.read_text(encoding="utf-8")

    if not payload.get("topic"):
        return _fail(ValueError("create requires --topic (or 'topic' inside --spec)"), args)

    idem = getattr(args, "idempotency_key", None)
    try:
        client = cli._client()
        job = client.longform_create_job(payload, idempotency_key=idem)
        if args.wait:
            job = client.wait(str(job["id"]))
    except ClientError as exc:
        return _fail(exc, args)
    _emit(job, args)
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().longform_list_jobs(limit=args.limit, status=args.status)
    except ClientError as exc:
        return _fail(exc, args)
    cli_output.emit_table(
        rows,
        ("id", "status", "template", "aspect", "mode", "topic"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("status", "")),
            str(r.get("template", "")),
            str(r.get("aspect_ratio", "")),
            str(r.get("mode", "")),
            str(r.get("topic", ""))[:48],
        ),
        id_key="id",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().longform_get_job(args.job_id)
    except ClientError as exc:
        return _fail(exc, args)
    _emit(data, args)
    return 0


def _cancel(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    skip_prompt = bool(
        getattr(args, "yes", False) or _is_json(args) or cli_output.is_no_input(args) or not cli_output.stdin_is_tty()
    )
    if not skip_prompt:
        ans = input(f"Cancel long-form job {args.job_id}? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            return 1
    try:
        data = cli._client().longform_cancel_job(args.job_id)
    except ClientError as exc:
        return _fail(exc, args)
    _emit(data, args)
    return 0


def _verify(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().longform_job_verify(args.job_id)
    except ClientError as exc:
        return _fail(exc, args)
    _emit(data, args)
    return 0


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser() if args.out else Path(args.file)
    if dest.exists() and not (args.yes or _is_json(args)):
        return _fail(FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)"), args)
    try:
        saved = cli._client().longform_download_file(args.job_id, args.file, dest)
    except ClientError as exc:
        return _fail(exc, args)
    payload = {
        "job_id": args.job_id,
        "file": args.file,
        "path": str(saved),
        "size_bytes": saved.stat().st_size,
    }
    if _is_json(args):
        _emit(payload, args)
        return 0
    cli._console().print(f"downloaded {args.file} -> {saved} ({payload['size_bytes']} bytes)")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    """Register `video-studio longform` subcommands."""
    g = subcommands(
        sub,
        "longform",
        help="Long-form 16:9 jobs: policy, templates, validate, create, list, show, cancel, verify, download",
        epilog=LONGFORM_EPILOG,
    )

    p = g.add_parser("policy", help="Show this tenant plan's long-form 16:9 policy, max_video_seconds, and quotas")
    p.set_defaults(func=_policy)

    p = g.add_parser("templates", help="List built-in 16:9 and custom long-form templates with plan caps")
    p.set_defaults(func=_templates)

    p = g.add_parser("validate", help="Dry-run validate template, orientation, duration, and plan quotas")
    p.add_argument("--spec", help="path to JSON spec file (or '-' for stdin)")
    p.add_argument("--template", help="template id (default: landscape-explainer)")
    p.add_argument("--orientation", choices=("16:9", "landscape", "9:16", "vertical", "portrait"), help="orientation")
    p.add_argument("--duration", type=int, help="target duration in seconds")
    p.add_argument("--script-file", help="path to a narration script text file")
    p.set_defaults(func=_validate)

    p = g.add_parser("create", help="Queue a 16:9 long-form video job (pipeline or chaptered)")
    p.add_argument("--spec", help="path to JSON job spec file (or '-' for stdin; supports chapters)")
    p.add_argument("--topic", help="episode topic / title")
    p.add_argument("--template", help="16:9 long-form template id (default: landscape-explainer)")
    p.add_argument("--orientation", choices=("16:9", "landscape", "9:16", "vertical", "portrait"), help="orientation")
    p.add_argument("--duration", type=int, help="target max duration in seconds (bounded by plan)")
    p.add_argument("--min-duration", type=int, help="minimum duration in seconds for chaptered episodes")
    p.add_argument("--fps", type=int, choices=(24, 25, 30, 60), help="frame rate (default: 30)")
    p.add_argument("--script", help="inline narration script text")
    p.add_argument("--script-file", help="path to narration script file")
    p.add_argument("--voice", help="voice id")
    p.add_argument("--speed", type=float, help="narration speed (0.7..1.3)")
    p.add_argument("--visuals", choices=("ai", "stock"), help="visuals source")
    p.add_argument("--wait", action="store_true", help="wait until the job reaches a terminal state")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="List this tenant's long-form 16:9 jobs")
    p.add_argument("--limit", type=int, default=20, help="maximum jobs to return (1..100)")
    p.add_argument("--status", choices=("queued", "running", "succeeded", "failed", "cancelled"), help="filter status")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show one long-form 16:9 job")
    p.add_argument("job_id", help="long-form job UUID")
    p.set_defaults(func=_show)

    p = g.add_parser("cancel", help="Cancel a queued or running long-form 16:9 job")
    p.add_argument("job_id", help="long-form job UUID")
    p.add_argument("-y", "--yes", action="store_true", help="cancel without prompting")
    p.set_defaults(func=_cancel)

    p = g.add_parser("verify", help="Read verify.json for a succeeded long-form 16:9 job")
    p.add_argument("job_id", help="long-form job UUID")
    p.set_defaults(func=_verify)

    p = g.add_parser("download", help="Download a verified output artifact from a succeeded long-form job")
    p.add_argument("job_id", help="long-form job UUID")
    p.add_argument(
        "--file",
        default="output.mp4",
        choices=(
            "output.mp4",
            "captions.srt",
            "captions.vtt",
            "timeline.json",
            "metadata.json",
            "verify.json",
            "verification.json",
            "package.json",
        ),
        help="artifact filename to download (default: output.mp4)",
    )
    p.add_argument("-o", "--out", help="destination file path (default: ./<file>)")
    p.add_argument("-y", "--yes", action="store_true", help="overwrite existing file without prompting")
    p.set_defaults(func=_download)
