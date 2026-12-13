"""`video-studio integrations`: manage Zapier, Make, and n8n automation connectors and REST Hook subscriptions.

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with a semantic non-zero code on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CONNECTORS: tuple[str, ...] = ("zapier", "make", "n8n")
EVENTS: tuple[str, ...] = ("job.succeeded", "job.failed", "job.canceled")


def _confirm(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _connectors(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    data = cli._client().integration_connectors()
    rows = data.get("connectors") or []
    cli_output.emit_table(
        rows,
        ("name", "display_name", "license", "pricing", "actions", "triggers"),
        lambda r: (
            str(r["name"]),
            str(r["display_name"]),
            str(r["license"]),
            str(r["pricing"]),
            ", ".join(r.get("actions") or ()),
            ", ".join(r.get("triggers") or ()),
        ),
        title=f"Automation connectors ({data.get('base_url', '')})",
        empty_message="No automation connectors available.",
        id_key="name",
        args=args,
        raw_data=data,
    )
    return cli_output.EXIT_OK


def _export(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    data = cli._client().integration_connector(args.connector, base_url=args.base_url)
    written: list[str] = []
    if args.out:
        out_path = Path(args.out).expanduser()
        descriptor = data.get("descriptor") or {}
        if args.connector == "n8n" and (out_path.is_dir() or not out_path.suffix):
            out_path.mkdir(parents=True, exist_ok=True)
            for filename, content in descriptor.items():
                target = out_path / filename
                target.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
                written.append(str(target))
        else:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(descriptor, indent=2) + "\n", encoding="utf-8")
            written.append(str(out_path))
        payload = {**data, "written": written}
    else:
        payload = data

    def _human() -> None:
        if written:
            cli_output.emit_success(
                f"Exported {args.connector} connector descriptor to {', '.join(written)}",
                args=args,
            )
        else:
            cli._console().print_json(json.dumps(data))

    cli_output.emit(payload, _human, args=args, quiet_value=args.connector)
    return cli_output.EXIT_OK


def _validate(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    data = cli._client().validate_integration_connectors(base_url=args.base_url)

    def _human() -> None:
        t = Table(title="Connector descriptor validation", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("valid", str(data.get("valid")))
        t.add_row("base_url", str(data.get("base_url", "")))
        t.add_row("connectors", ", ".join(data.get("connectors") or ()))
        t.add_row("templates", str(len(data.get("template_ids") or ())))
        t.add_row("voices", str(len(data.get("voice_ids") or ())))
        t.add_row("events", ", ".join(data.get("events") or ()))
        cli._console().print(t)

    cli_output.emit(data, _human, args=args, quiet_value="valid" if data.get("valid") else "invalid")
    return cli_output.EXIT_OK if data.get("valid") else cli_output.EXIT_VALIDATION


def _verify_webhook(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if bool(args.body) == bool(args.body_file):
        return cli_output.emit_error(
            ValueError("provide exactly one of --body or --body-file"),
            args=args,
            code="usage_error",
        )
    if args.body_file:
        path = Path(args.body_file).expanduser()
        if not path.is_file():
            return cli_output.emit_error(FileNotFoundError(f"file not found: {path}"), args=args, code="file_not_found")
        raw_body = path.read_text(encoding="utf-8")
    else:
        raw_body = args.body

    result = cli._client().verify_integration_webhook(
        signature=args.signature,
        body=raw_body,
        tolerance_s=args.tolerance,
    )
    cli_output.emit(
        result,
        lambda: cli_output.emit_success(
            f"Valid webhook signature (timestamp={result['timestamp']}, event={result.get('event') or '-'})",
            args=args,
        ),
        args=args,
        quiet_value=str(result["timestamp"]),
    )
    return cli_output.EXIT_OK


def _subs_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().webhook_subscriptions(connector=args.connector)
    cli_output.emit_table(
        rows,
        ("id", "connector", "target_url", "events", "created_at"),
        lambda r: (
            str(r["id"]),
            str(r["connector"]),
            str(r["target_url"]),
            ", ".join(r.get("events") or ()),
            str(r.get("created_at", ""))[:19].replace("T", " "),
        ),
        title="REST Hook subscriptions",
        empty_message=(
            "No active REST Hook subscriptions yet; register one with "
            "`video-studio integrations subscriptions create --connector zapier --target-url https://...`."
        ),
        id_key="id",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _subs_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    events = list(args.event) if args.event else ["job.succeeded"]
    row = cli._client().create_webhook_subscription(
        connector=args.connector,
        target_url=args.target_url,
        events=events,
    )
    cli_output.emit(
        row,
        lambda: cli_output.emit_success(
            f"Created {row['connector']} subscription {row['id']} -> {row['target_url']} ({', '.join(row['events'])})",
            args=args,
        ),
        args=args,
        quiet_value=str(row["id"]),
    )
    return cli_output.EXIT_OK


def _subs_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().webhook_subscription(args.subscription_id)

    def _human() -> None:
        t = Table(title=f"Subscription {row['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in ("id", "connector", "target_url", "active", "created_at"):
            t.add_row(key, str(row.get(key, "")))
        t.add_row("events", ", ".join(row.get("events") or ()))
        cli._console().print(t)

    cli_output.emit(row, _human, args=args, quiet_value=str(row["id"]))
    return cli_output.EXIT_OK


def _subs_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm(f"Unsubscribe REST Hook {args.subscription_id}?", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    row = cli._client().delete_webhook_subscription(args.subscription_id)
    cli_output.emit(
        row,
        lambda: cli_output.emit_success(f"Unsubscribed {row.get('id', args.subscription_id)}", args=args),
        args=args,
        quiet_value=str(row.get("id", args.subscription_id)),
    )
    return cli_output.EXIT_OK


def _subs_deliveries(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().webhook_subscription_deliveries(args.subscription_id)
    cli_output.emit_table(
        rows,
        ("id", "event", "status", "status_code", "error", "created_at"),
        lambda r: (
            str(r["id"]),
            str(r["event"]),
            str(r["status"]),
            "" if r.get("status_code") is None else str(r["status_code"]),
            "" if r.get("error") is None else str(r["error"]),
            str(r.get("created_at", ""))[:19].replace("T", " "),
        ),
        title=f"Deliveries for {args.subscription_id}",
        empty_message="No webhook deliveries recorded for this subscription yet.",
        id_key="id",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _subs_test(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm(f"Send a signed test webhook event to subscription {args.subscription_id}?", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    row = cli._client().test_webhook_subscription(args.subscription_id)
    cli_output.emit(
        row,
        lambda: cli_output.emit_success(
            f"Test delivery {row['id']} ({row['status']}, HTTP {row.get('status_code')})",
            args=args,
        ),
        args=args,
        quiet_value=str(row["id"]),
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "integrations", help="Zapier, Make, and n8n automation connectors and REST Hook subscriptions")

    p = g.add_parser("connectors", help="List supported connectors (Zapier, Make, n8n) and parity status")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_connectors)

    p = g.add_parser("export", help="Export a validated Zapier, Make, or n8n connector descriptor")
    p.add_argument("connector", choices=CONNECTORS, help="Connector platform to export")
    p.add_argument("--base-url", dest="base_url", help="Override HTTPS public API base URL")
    p.add_argument("-o", "--out", help="Write descriptor to this JSON file (or directory for n8n)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_export)

    p = g.add_parser("validate", help="Validate Zapier, Make, and n8n descriptors against this server")
    p.add_argument("--base-url", dest="base_url", help="Override HTTPS public API base URL")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_validate)

    p = g.add_parser("verify-webhook", help="Verify an X-VS-Signature header and payload against your signing secret")
    p.add_argument("--signature", required=True, help="Value of the X-VS-Signature header (t=...,v1=...)")
    p.add_argument("--body", help="Raw JSON webhook request body")
    p.add_argument("--body-file", dest="body_file", help="Path to a file containing the raw JSON webhook body")
    p.add_argument("--tolerance", type=int, default=300, help="Replay window tolerance in seconds (default: 300)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_verify_webhook)

    subs = g.add_parser("subscriptions", help="Manage REST Hook webhook subscriptions for Zapier, Make, and n8n")
    sg = subs.add_subparsers(dest="integrations_subs_cmd", required=True, metavar="COMMAND")

    p = sg.add_parser("list", help="List active REST Hook subscriptions")
    p.add_argument("--connector", choices=CONNECTORS, help="Filter by connector platform")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_subs_list)

    p = sg.add_parser("create", help="Register a public HTTPS REST Hook subscription")
    p.add_argument("--connector", required=True, choices=CONNECTORS, help="Connector platform")
    p.add_argument(
        "--target-url",
        dest="target_url",
        required=True,
        help="Public HTTPS target URL for signed deliveries",
    )
    p.add_argument(
        "--event",
        action="append",
        choices=EVENTS,
        default=[],
        help="Job lifecycle event to subscribe to (repeatable; default: job.succeeded)",
    )
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_subs_create)

    p = sg.add_parser("show", help="Inspect one REST Hook subscription")
    p.add_argument("subscription_id", help="Subscription ID (sub_...)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_subs_show)

    p = sg.add_parser("delete", help="Unsubscribe and deactivate a REST Hook subscription")
    p.add_argument("subscription_id", help="Subscription ID (sub_...)")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_subs_delete)

    p = sg.add_parser("deliveries", help="List sanitized webhook delivery logs for one subscription")
    p.add_argument("subscription_id", help="Subscription ID (sub_...)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_subs_deliveries)

    p = sg.add_parser("test", help="Send a signed synthetic test event to one subscription")
    p.add_argument("subscription_id", help="Subscription ID (sub_...)")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_subs_test)
