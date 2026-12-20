"""`video-studio budget summary | list | show | reconcile`: inspect and reconcile persistent provider spend.

Calls the real HTTP API via `Client` (no local DB shortcuts). Supports `--json` for single-document machine output
and never prompts when `--yes`, `--json`, or non-TTY stdin is used.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation


def _failed(exc: Exception) -> int:
    print(f"error: {exc}", file=sys.stderr)
    return 1


def _emit_json(data: object) -> None:
    print(json.dumps(data, indent=2))


def _summary(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().budget_summary(month=args.month, job_id=args.job_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    cap = f"${data['tenant_cap_usd']:.4f}" if data.get("tenant_cap_usd") is not None else "unlimited"
    rem = f"${data['remaining_tenant_usd']:.4f}" if data.get("remaining_tenant_usd") is not None else "unlimited"
    console.print(f"[bold]Provider budget ({data['month']})[/]")
    console.print(
        f"  charged: ${data['charged_usd']:.6f}  "
        f"(settled: ${data['settled_usd']:.6f}, reserved: ${data['reserved_usd']:.6f}, "
        f"uncertain: ${data['uncertain_usd']:.6f})"
    )
    console.print(f"  tenant cap: {cap}  remaining: {rem}")
    console.print(
        f"  reservations: {data['reservations']}  "
        f"(settled={data['settled_count']}, reserved={data['reserved_count']}, "
        f"uncertain={data['uncertain_count']}, released={data['released_count']}, "
        f"unresolved={data['unresolved_count']})"
    )
    return 0


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().budget_reservations(
            job_id=args.job_id,
            state=args.state,
            provider=args.provider,
            month=args.month,
            limit=args.limit,
        )
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    table = Table("id", "state", "provider", "operation", "charged_usd", "request_id", "attempts")
    for row in rows:
        table.add_row(
            row["id"],
            row["state"],
            str(row.get("provider") or ""),
            str(row.get("operation") or ""),
            f"{row['charged_usd']:.6f}",
            str(row.get("provider_request_id") or ""),
            str(row.get("attempts", 1)),
        )
    cli._console().print(table)
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        row = cli._client().budget_reservation(args.reservation_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print_json(json.dumps(row))
    return 0


def _reconcile(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    actual_usd: float | None = None
    if args.release and args.usd is not None:
        print("error: specify either --usd or --release, not both", file=sys.stderr)
        return 2
    if not args.release and args.usd is None:
        print("error: specify --usd AMOUNT or --release", file=sys.stderr)
        return 2
    if args.usd is not None:
        try:
            parsed = Decimal(args.usd)
        except InvalidOperation:
            print("error: --usd must be a non-negative decimal amount", file=sys.stderr)
            return 2
        if not parsed.is_finite() or parsed < 0:
            print("error: --usd must be a non-negative decimal amount", file=sys.stderr)
            return 2
        actual_usd = float(parsed)

    if not args.yes and not args.json and sys.stdin.isatty():
        action = "release ($0)" if args.release else f"settle at ${actual_usd:.6f}"
        answer = input(f"Reconcile reservation {args.reservation_id} as {action}? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("aborted", file=sys.stderr)
            return 1

    try:
        row = cli._client().budget_reconcile(
            args.reservation_id,
            actual_usd=actual_usd,
            release=args.release,
            note=args.note,
        )
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"[green]reconciled[/] {row['id']} -> {row['state']} (${row['charged_usd']:.6f})")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    budget_sub = subcommands(
        sub,
        "budget",
        help="Inspect persistent provider budget reservations and reconcile unknown outcomes",
    )

    p = budget_sub.add_parser("summary", help="Show monthly/job provider spend, caps, and unresolved count")
    p.add_argument("--month", default=None, help="UTC month YYYY-MM (default: current month)")
    p.add_argument("--job-id", default=None, help="Filter summary to one job UUID")
    p.add_argument("--json", action="store_true", help="Output one JSON document on stdout")
    p.set_defaults(func=_summary)

    p = budget_sub.add_parser("list", help="List provider budget reservations for your tenant")
    p.add_argument("--job-id", default=None, help="Filter by job UUID")
    p.add_argument("--state", choices=["reserved", "settled", "released", "uncertain"], default=None)
    p.add_argument("--provider", default=None, help="Filter by provider name (e.g. replicate, fal, openrouter)")
    p.add_argument("--month", default=None, help="UTC month YYYY-MM")
    p.add_argument("--limit", type=int, default=50, help="Maximum rows (1-200)")
    p.add_argument("--json", action="store_true", help="Output one JSON document on stdout")
    p.set_defaults(func=_list)

    p = budget_sub.add_parser("show", help="Show one provider budget reservation")
    p.add_argument("reservation_id", help="Budget reservation UUID")
    p.add_argument("--json", action="store_true", help="Output one JSON document on stdout")
    p.set_defaults(func=_show)

    p = budget_sub.add_parser("reconcile", help="Reconcile an uncertain or stale provider reservation")
    p.add_argument("reservation_id", help="Budget reservation UUID")
    p.add_argument("--usd", default=None, help="Confirmed actual USD billed by the provider (e.g. 0.05)")
    p.add_argument("--release", action="store_true", help="Release the reservation ($0 billed)")
    p.add_argument("--note", required=True, help="Reason / evidence note for the audit log")
    p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Output one JSON document on stdout")
    p.set_defaults(func=_reconcile)
