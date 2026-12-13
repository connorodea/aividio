"""`video-studio webhooks secret create | show` and `webhooks status JOB_ID` (CLI-10): the tenant's webhook signing
secret (/v1/webhooks/secret) and one job's delivery state (/v1/jobs/{id}/webhook)."""

import argparse


def _when(value: str | None) -> str:
    return (value or "")[:19].replace("T", " ")


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    client = cli._client()
    if not args.yes:
        state = client.webhook_secret()
        if state.get("configured"):
            cli_output.require_interactive(
                "confirmation required to rotate existing webhook secret: pass --yes in non-interactive mode",
                args=args,
            )
            since = _when(state.get("created_at"))
            question = (
                f"A webhook secret already exists (created {since}). Rotating it breaks existing receivers "
                "until they use the new one. Rotate? [y/N]: "
            )
            if input(question).strip().lower() not in ("y", "yes"):
                console.print("not rotated")
                return 1
    created = client.create_webhook_secret()

    def _render_human() -> None:
        console.print(f"signing secret: {created['secret']}", markup=False, highlight=False)
        console.print("Save this now, it is not shown again.")

    cli_output.emit(created, _render_human, args=args, quiet_value=created["secret"])
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    state = cli._client().webhook_secret()
    safe_state = {k: v for k, v in state.items() if k != "secret"}
    console = cli._console()

    def _render_human() -> None:
        if state.get("configured"):
            console.print(f"a webhook secret is set (created {_when(state.get('created_at'))})")
        else:
            console.print("no webhook secret yet: create one with `video-studio webhooks secret create`")

    cli_output.emit(safe_state, _render_human, args=args)
    return 0


def _status(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    row = cli._client().job_webhook(args.job_id)
    console = cli._console()
    if cli_output.is_json(args):
        cli_output.emit_json(row)
        return 0
    if cli_output.is_quiet(args):
        return 0
    from rich.table import Table

    t = Table(title=f"Webhook for job {args.job_id}", show_header=False)
    fields = (
        ("url", row.get("url")),
        ("status", row.get("status")),
        ("attempts", row.get("attempts")),
        ("last status code", row.get("last_status_code")),
        ("last error", row.get("last_error")),
        ("next attempt", _when(row.get("next_attempt_at"))),
        ("delivered", _when(row.get("delivered_at"))),
    )
    for label, value in fields:
        t.add_row(label, "" if value is None else str(value))
    console.print(t)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "webhooks", help="Webhook signing secret and per-job delivery state")
    secret = g.add_parser("secret", help="The secret that signs webhook calls")
    sg = secret.add_subparsers(dest="webhooks_secret_cmd", required=True, metavar="COMMAND")
    p = sg.add_parser("create", help="Create or rotate the signing secret (shown once)")
    p.add_argument("--yes", action="store_true", help="rotate without asking")
    p.set_defaults(func=_create)
    p = sg.add_parser("show", help="Whether a secret exists and when it was created (never the value)")
    p.set_defaults(func=_show)
    p = g.add_parser("status", help="Delivery state of one job's webhook")
    p.add_argument("job_id")
    p.add_argument("--json", action="store_true", help="print the raw JSON")
    p.set_defaults(func=_status)
