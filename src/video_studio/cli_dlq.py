"""`video-studio dlq list | show | inspect | requeue`: inspect and replay quarantined poison-pill jobs via HTTP API."""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import contextmanager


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


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _list(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().dlq_jobs(limit=args.limit, before=args.before)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("No quarantined jobs in dead-letter queue.")
        return 0
    table = Table(title=f"Dead-Letter Queue ({len(rows)})")
    for col in ("id", "attempts", "reason", "quarantined_at", "topic", "error"):
        table.add_column(col)
    for job in rows:
        q = job.get("quarantine") or {}
        table.add_row(
            str(job.get("id", ""))[:8],
            str(job.get("attempts", "")),
            str(q.get("reason") or ""),
            str(q.get("quarantined_at") or job.get("finished_at") or "")[:19].replace("T", " "),
            str(job.get("topic") or "")[:36],
            str(job.get("error") or "")[:48],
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
            job = cli._client().dlq_job(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(job)
        return 0
    console = cli._console()
    q = job.get("quarantine") or {}
    table = Table(title=f"Quarantined Job {job.get('id', args.job_id)}", show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    fields = (
        ("id", job.get("id")),
        ("status", job.get("status")),
        ("kind", job.get("kind")),
        ("topic", job.get("topic")),
        ("attempts", job.get("attempts")),
        ("quarantined", job.get("quarantined")),
        ("reason", q.get("reason")),
        ("quarantined_at", q.get("quarantined_at")),
        ("requeued_count", q.get("requeued_count", 0)),
        ("last_requeued_at", q.get("last_requeued_at")),
        ("detail", job.get("detail")),
        ("error", job.get("error")),
    )
    for label, value in fields:
        if value is not None:
            table.add_row(label, str(value))
    console.print(table)
    return 0


def _requeue(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and not as_json and sys.stdin.isatty():
        answer = input(f"Requeue quarantined job {args.job_id}? [y/N]: ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("aborted", file=sys.stderr)
            return 1
    with _quiet_http(as_json):
        try:
            job = cli._client().requeue_job(args.job_id, reason=args.reason)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(job)
        return 0
    cli._console().print(
        f"[green]requeued[/] job [magenta]{job.get('id', args.job_id)}[/] (status: [bold]{job.get('status')}[/])"
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import limit_1_100, subcommands

    g = subcommands(sub, "dlq", help="Dead-letter queue for quarantined poison-pill jobs: list, show, requeue")

    p = g.add_parser("list", help="List quarantined jobs in this tenant's dead-letter queue")
    p.add_argument("--limit", type=limit_1_100, default=20, help="maximum jobs to return (1-100)")
    p.add_argument("--before", metavar="ISO_TIMESTAMP", help="only jobs created before this UTC ISO timestamp")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_list)

    p = g.add_parser("show", aliases=["inspect"], help="Inspect one quarantined dead-letter job")
    p.add_argument("job_id", help="quarantined job UUID")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_show)

    p = g.add_parser("requeue", help="Requeue a quarantined job with a fresh attempt budget")
    p.add_argument("job_id", help="quarantined job UUID")
    p.add_argument("--reason", help="optional operator reason recorded on the quarantine audit trail")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_requeue)
