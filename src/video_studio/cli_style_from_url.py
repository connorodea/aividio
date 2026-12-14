"""`video-studio templates from-url*` CLI commands for Style-from-URL custom templates.

Extends `video-studio templates` (keeping bare `video-studio templates` listing templates) with:
  from-url <URL> [--name] [--no-sample] [--wait] [--timeout] [--json]
  from-url-list [--limit N] [--json]
  from-url-status <ID> [--events] [--wait-s N] [--json]
  from-url-report <ID> [--markdown] [--json]
  from-url-edit <ID> [--id] [--name] [--description] [--spec] [caption/motion/pacing flags] [--json]
  from-url-save <ID> [--id] [--name] [--description] [--overwrite] [--json]
  from-url-rerun <ID> [--from-stage fetch|analyze|synthesize|preview] [--no-sample] [--wait] [--json]
  from-url-preview <ID> [--sample] [--out PATH] [--json]
  from-url-delete <ID> [--yes] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from video_studio.cli_core_extra import _confirm_action, _load_json_arg
from video_studio.cli_custom_templates import _add_template_field_args

_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _err(msg: str, code: int = 2) -> int:
    print(msg, file=sys.stderr)
    return code


def _is_json(args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    return bool(getattr(args, "json", False) or cli_output.is_json(args))


def _wait_until_terminal(client: Any, style_job_id: str, *, timeout_s: float = 300.0) -> dict[str, Any]:
    deadline = time.monotonic() + max(5.0, float(timeout_s))
    row = client.get_template_from_url(style_job_id)
    while row.get("status") not in _TERMINAL and time.monotonic() < deadline:
        remaining = max(1, min(20, int(deadline - time.monotonic())))
        row = client.get_template_from_url(style_job_id, wait_s=remaining)
    return row


def _cmd_from_url(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    idem = getattr(args, "idempotency_key", None)
    row = client.create_template_from_url(
        args.url,
        name=getattr(args, "name", None),
        render_sample=not bool(getattr(args, "no_sample", False)),
        idempotency_key=idem,
    )
    if getattr(args, "wait", False):
        row = _wait_until_terminal(client, str(row["id"]), timeout_s=float(getattr(args, "wait_timeout", 300.0)))
    if _is_json(args):
        _emit_json(row)
        return 0 if row.get("status") != "failed" else 1
    console = cli._console()
    console.print(
        f"style-from-url job [magenta]{row['id']}[/] status=[bold]{row.get('status')}[/] "
        f"stage={row.get('current_stage') or 'done'} completeness={row.get('completeness')}"
    )
    if row.get("template_draft"):
        draft = row["template_draft"]
        console.print(f"draft template: [cyan]{draft.get('id')}[/] ({draft.get('name')})")
    return 0 if row.get("status") != "failed" else 1


def _cmd_from_url_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().list_templates_from_url(limit=int(getattr(args, "limit", 20)))
    if _is_json(args):
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("no style-from-url jobs found")
        return 0
    t = Table(title="Style-from-URL Jobs")
    for col in ("id", "status", "completeness", "stage", "platform", "saved_template_id", "source_url"):
        t.add_column(col, overflow="fold")
    for r in rows:
        t.add_row(
            str(r.get("id") or ""),
            str(r.get("status") or ""),
            str(r.get("completeness") or ""),
            str(r.get("current_stage") or ""),
            str(r.get("platform") or ""),
            str(r.get("saved_template_id") or ""),
            str(r.get("source_url") or ""),
        )
    console.print(t)
    return 0


def _cmd_from_url_status(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    client = cli._client()
    if getattr(args, "events", False):
        data = client.template_from_url_events(args.style_job_id)
        if _is_json(args):
            _emit_json(data)
            return 0
        console = cli._console()
        t = Table(title=f"Style-from-URL Events {args.style_job_id}")
        for col in ("seq", "stage", "status", "progress", "agent", "detail"):
            t.add_column(col, overflow="fold")
        for ev in data.get("events") or []:
            t.add_row(
                str(ev.get("seq", "")),
                str(ev.get("stage", "")),
                str(ev.get("status", "")),
                f"{float(ev.get('progress', 0.0)):.0%}",
                str(ev.get("agent") or ""),
                str(ev.get("detail") or ""),
            )
        console.print(t)
        return 0

    row = client.get_template_from_url(args.style_job_id, wait_s=int(getattr(args, "wait_s", 0)))
    if _is_json(args):
        _emit_json(row)
        return 0 if row.get("status") != "failed" else 1
    console = cli._console()
    t = Table(title=f"Style-from-URL {row['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value", overflow="fold")
    for key in (
        "id",
        "job_id",
        "status",
        "completeness",
        "current_stage",
        "progress",
        "platform",
        "source_url",
        "fallback_reason",
        "saved_template_id",
        "preview_url",
        "sample_video_url",
        "error",
    ):
        if row.get(key) is not None:
            t.add_row(key, str(row[key]))
    console.print(t)
    return 0 if row.get("status") != "failed" else 1


def _cmd_from_url_report(args: argparse.Namespace) -> int:
    from video_studio import cli

    report = cli._client().template_from_url_report(args.style_job_id)
    if _is_json(args):
        _emit_json(report)
        return 0
    if getattr(args, "markdown", False) or report.get("report_markdown"):
        print(report.get("report_markdown") or json.dumps(report, indent=2, default=str))
        return 0
    cli._console().print(json.dumps(report, indent=2, default=str))
    return 0


def _cmd_from_url_edit(args: argparse.Namespace) -> int:
    from video_studio import cli

    payload: dict[str, Any] = {}
    if getattr(args, "spec", None) is not None:
        try:
            loaded = _load_json_arg(args.spec, "--spec")
        except ValueError as exc:
            return _err(str(exc), 2)
        if not isinstance(loaded, dict):
            return _err("--spec must be a JSON object", 2)
        payload.update(loaded)

    for attr, key in (
        ("template_id", "id"),
        ("name", "name"),
        ("description", "description"),
        ("words_per_caption", "words_per_caption"),
        ("wpm", "tts_words_per_minute"),
        ("tail_ms", "tail_ms"),
        ("transition", "transition"),
        ("voice", "voice"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            payload[key] = val

    if getattr(args, "motion", None):
        payload["motion_pattern"] = [m.strip() for m in str(args.motion).split(",") if m.strip()]

    caption_style = dict(payload.get("caption_style") or {})
    cap_changed = False
    for attr, key in (
        ("font_size", "font_size"),
        ("text_color", "text_color"),
        ("stroke_color", "stroke_color"),
        ("stroke_width", "stroke_width"),
        ("box_color", "box_color"),
        ("y_ratio", "y_ratio"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            caption_style[key] = val
            cap_changed = True
    if getattr(args, "no_box", False):
        caption_style["box_color"] = None
        cap_changed = True
    if cap_changed:
        payload["caption_style"] = caption_style

    if getattr(args, "effects_spec", None) is not None:
        try:
            fx = _load_json_arg(args.effects_spec, "--effects-spec")
        except ValueError as exc:
            return _err(str(exc), 2)
        if not isinstance(fx, dict):
            return _err("--effects-spec must be a JSON object", 2)
        payload["effects"] = fx

    if not payload:
        return _err("nothing to update: pass --spec or at least one template field flag", 2)

    row = cli._client().update_template_from_url(args.style_job_id, payload)
    if _is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(f"updated style-from-url draft [magenta]{row['id']}[/]")
    return 0


def _cmd_from_url_save(args: argparse.Namespace) -> int:
    from video_studio import cli

    res = cli._client().save_template_from_url(
        args.style_job_id,
        template_id=getattr(args, "template_id", None),
        name=getattr(args, "name", None),
        description=getattr(args, "description", None),
        overwrite=bool(getattr(args, "overwrite", False)),
    )
    if _is_json(args):
        _emit_json(res)
        return 0
    cli._console().print(
        f"saved custom template [magenta]{res.get('saved_template_id')}[/] from style job {args.style_job_id}"
    )
    return 0


def _cmd_from_url_rerun(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    row = client.rerun_template_from_url(
        args.style_job_id,
        from_stage=str(getattr(args, "from_stage", "fetch")),
        render_sample=not bool(getattr(args, "no_sample", False)),
    )
    if getattr(args, "wait", False):
        row = _wait_until_terminal(client, str(row["id"]), timeout_s=float(getattr(args, "wait_timeout", 300.0)))
    if _is_json(args):
        _emit_json(row)
        return 0 if row.get("status") != "failed" else 1
    cli._console().print(
        f"re-ran style-from-url job [magenta]{row['id']}[/] from {args.from_stage} -> status={row.get('status')}"
    )
    return 0 if row.get("status") != "failed" else 1


def _cmd_from_url_preview(args: argparse.Namespace) -> int:
    from video_studio import cli

    sample = bool(getattr(args, "sample", False))
    ext = "mp4" if sample else "png"
    default_name = f"style-{args.style_job_id}-sample.{ext}" if sample else f"style-{args.style_job_id}.{ext}"
    dest = Path(args.out) if getattr(args, "out", None) else Path(default_name)
    saved = cli._client().download_template_from_url_preview(args.style_job_id, dest, sample=sample)
    payload = {
        "style_job_id": args.style_job_id,
        "kind": "sample_mp4" if sample else "preview_png",
        "path": str(saved),
        "size_bytes": saved.stat().st_size,
    }
    if _is_json(args):
        _emit_json(payload)
        return 0
    cli._console().print(f"saved {payload['kind']} to {saved} ({payload['size_bytes']} bytes)")
    return 0


def _cmd_from_url_delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    skip_prompt = bool(getattr(args, "yes", False) or _is_json(args))
    if not _confirm_action(
        console,
        f"Delete style-from-url job {args.style_job_id}?",
        yes=skip_prompt,
        no_input=bool(getattr(args, "no_input", False)),
    ):
        return 1
    row = cli._client().delete_template_from_url(args.style_job_id)
    if _is_json(args):
        _emit_json(row)
        return 0
    console.print(f"deleted style-from-url job {row['id']}")
    return 0


def _templates_subcommands(sub: argparse._SubParsersAction) -> argparse._SubParsersAction:
    parser = sub.choices.get("templates")
    if parser is None:
        parser = sub.add_parser("templates", help="List video templates or build custom templates from a URL")
        return parser.add_subparsers(dest="templates_cmd", required=True, metavar="COMMAND")
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return parser.add_subparsers(dest="templates_cmd", required=False, metavar="COMMAND")


def register(sub: argparse._SubParsersAction) -> None:
    """Register `video-studio templates from-url*` subcommands while keeping bare `video-studio templates` working."""
    g = _templates_subcommands(sub)

    p = g.add_parser("from-url", help="Analyze a video URL into a reusable custom template draft")
    p.add_argument("url", help="Public YouTube/TikTok/Instagram or HTTPS video URL")
    p.add_argument("--name", help="Optional display name for the synthesized template")
    p.add_argument("--no-sample", action="store_true", help="Skip 10-15s placeholder sample MP4 render during preview")
    p.add_argument("--wait", action="store_true", help="Wait until the staged job completes")
    p.add_argument(
        "--wait-timeout", type=float, default=300.0, help="Seconds to wait when --wait is set (default: 300)"
    )
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url)

    p = g.add_parser("from-url-list", help="List your Style-from-URL jobs")
    p.add_argument("--limit", type=int, default=20, help="Maximum jobs to return (1-100)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_list)

    p = g.add_parser("from-url-status", help="Show status, stages, or progress events for a Style-from-URL job")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument("--events", action="store_true", help="Return stage/agent progress events")
    p.add_argument("--wait-s", type=int, default=0, help="Long-poll up to 30 seconds for terminal status")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_status)

    p = g.add_parser("from-url-report", help="Show the measured style profile, citations, storyboard, and report")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument("--markdown", action="store_true", help="Print the human-readable Markdown style report")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_report)

    p = g.add_parser("from-url-edit", help="Edit or rename fields on a Style-from-URL template draft")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument("--id", dest="template_id", help="Updated lowercase hyphenated template slug id")
    _add_template_field_args(p)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_edit)

    p = g.add_parser("from-url-save", help="Save a reviewed Style-from-URL draft as your custom template")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument("--id", dest="template_id", help="Custom template slug id override")
    p.add_argument("--name", help="Custom template display name override")
    p.add_argument("--description", help="Custom template description override")
    p.add_argument("--overwrite", action="store_true", help="Update existing custom template if id already exists")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_save)

    p = g.add_parser("from-url-rerun", help="Re-run Style-from-URL analysis from a resumable stage")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument(
        "--from-stage",
        choices=("fetch", "analyze", "synthesize", "preview"),
        default="fetch",
        help="Stage to resume/re-run from (default: fetch)",
    )
    p.add_argument("--no-sample", action="store_true", help="Skip 10-15s placeholder sample MP4 render")
    p.add_argument("--wait", action="store_true", help="Wait until the re-run reaches terminal status")
    p.add_argument("--wait-timeout", type=float, default=300.0, help="Seconds to wait when --wait is set")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_rerun)

    p = g.add_parser("from-url-preview", help="Download a Style-from-URL preview PNG or 10-15s sample MP4")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument("--sample", action="store_true", help="Download the 10-15s sample MP4 instead of PNG preview")
    p.add_argument("--out", metavar="PATH", help="Destination file path")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_preview)

    p = g.add_parser("from-url-delete", help="Delete a Style-from-URL job and its cached scratch artifacts")
    p.add_argument("style_job_id", help="Style-from-URL job UUID")
    p.add_argument("--yes", "-y", action="store_true", help="delete without prompting")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_cmd_from_url_delete)
