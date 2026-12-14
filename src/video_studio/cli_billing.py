"""`video-studio billing plans | usage | topup`: Whop-style CLI for Pricing & Billing v2 (VS-10-002).

Calls the real HTTP API via `Client` (`/v1/billing/plans`, `/v1/billing/usage`, `/v1/billing/topup`),
supports `--json` and `--format table|json|jsonl`, never prompts when `--yes`/`--no-input`/non-TTY,
and exits non-zero on errors with structured Whop-style JSON errors when in machine mode.
"""

from __future__ import annotations

import argparse
import os
import sys
import webbrowser

TOPUP_CHOICES = ("topup_s", "topup_m", "topup_l", "s", "m", "l", "starter", "studio", "agency")


def _resolve_url(args: argparse.Namespace) -> str:
    url = getattr(args, "url", None) or os.environ.get("VS_API_URL") or "http://localhost:8080"
    return str(url).rstrip("/")


def _unauth_client(url: str):
    from video_studio.client import Client, ClientConfig

    return Client(ClientConfig(url, ""))


def _fmt_render_budget(plan: dict) -> str:
    ent = plan.get("entitlements") or {}
    limits = plan.get("limits") or {}
    if ent.get("unlimited_renders"):
        return "unlimited"
    if plan.get("kind") == "topup":
        mins = plan.get("bonus_render_minutes")
        if mins is not None:
            return f"+{mins} min"
    sec = limits.get("monthly_render_seconds")
    if isinstance(sec, int | float) and sec > 0:
        return f"{int(sec) // 60} min/mo"
    return "-"


def _fmt_credits(plan: dict) -> str:
    ent = plan.get("entitlements") or {}
    if ent.get("byok"):
        return "BYOK"
    credits = plan.get("credits") if plan.get("kind") == "topup" else ent.get("included_ai_credits")
    if isinstance(credits, int | float):
        return f"{int(credits):,}"
    return "-"


def _fmt_price(plan: dict) -> str:
    display = plan.get("price_display")
    interval = plan.get("interval") or ""
    if display:
        if interval == "month":
            return f"{display}/mo"
        if interval == "year":
            return f"{display}/yr"
        return str(display)
    return "Polar live" if plan.get("provider") == "polar" else str(plan.get("lookup_key") or "configured")


def _billing_plans(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    client = _unauth_client(_resolve_url(args))
    plans = client.billing_plans_catalog(kind=args.kind, interval=args.interval)
    cli_output.emit_table(
        plans,
        ("id", "kind", "name", "price", "render", "ai_credits", "max_res", "checkout"),
        lambda p: (
            str(p.get("id", "")),
            str(p.get("kind", "subscription")),
            str(p.get("name", "")),
            _fmt_price(p),
            _fmt_render_budget(p),
            _fmt_credits(p),
            str((p.get("limits") or {}).get("max_export_resolution") or "-"),
            "ready" if p.get("checkout_enabled") else ("free" if p.get("id") == "free" else "unconfigured"),
        ),
        args=args,
        title="Plans, Top-Up Packs & Licenses",
    )
    return 0


def _billing_usage(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    data = cli._client().billing_usage(month=args.month, ledger_limit=args.ledger_limit)
    fmt = cli_output.get_output_format(args)
    if fmt == "json":
        cli_output.emit_json(data)
        return 0
    if fmt == "jsonl":
        cli_output.emit_jsonl([data])
        return 0
    if cli_output.is_quiet(args):
        return 0

    console = cli._console()
    render = data.get("render") or {}
    ai = data.get("ai_credits") or {}
    topups = data.get("topups") or {}
    status_val = data.get("billing_status", "")
    status_style = "green" if data.get("active") else "yellow"

    console.print(
        f"[bold]{data.get('name', '')}[/]  plan [magenta]{data.get('plan', '')}[/]  "
        f"status [{status_style}]{status_val}[/]  month [cyan]{data.get('month', '')}[/]"
    )
    if not data.get("active", True) and data.get("upgrade_url"):
        console.print(f"[yellow]Upgrade required:[/] {data['upgrade_url']}")

    summary = Table(title="Quotas & AI Credits")
    summary.add_column("metric")
    summary.add_column("used")
    summary.add_column("limit")
    summary.add_column("remaining")

    render_limit = (
        "unlimited"
        if render.get("unlimited")
        else f"{render.get('effective_limit_seconds', 0)} s "
        f"(plan {render.get('plan_limit_seconds', 0)} s + topup {render.get('topup_bonus_seconds', 0)} s)"
    )
    render_rem = "unlimited" if render.get("unlimited") else f"{render.get('remaining_seconds', 0)} s"
    summary.add_row("render_seconds", f"{render.get('used_seconds', 0)} s", render_limit, render_rem)
    summary.add_row(
        "concurrent_jobs",
        str(render.get("jobs_running", 0)),
        str(render.get("max_concurrent_jobs", 0)),
        str(max(0, int(render.get("max_concurrent_jobs", 0)) - int(render.get("jobs_running", 0)))),
    )

    if ai.get("byok"):
        summary.add_row("ai_credits", f"{ai.get('used_credits', 0):g}", "BYOK", "BYOK")
    else:
        ai_limit = (
            f"{ai.get('effective_limit_credits', 0):g} cr "
            f"(plan {ai.get('plan_included_credits', 0):g} + topup {ai.get('topup_credits_balance', 0):g})"
        )
        summary.add_row(
            "ai_credits",
            f"{ai.get('used_credits', 0):g} cr (${ai.get('used_usd', 0.0):.4f})",
            ai_limit,
            f"{ai.get('remaining_credits', 0):g} cr",
        )
    console.print(summary)

    ledger = topups.get("ledger") or []
    if ledger:
        lt = Table(title=f"Credit Top-Up Ledger (active: {topups.get('active_credits', 0)} cr)")
        lt.add_column("order_id")
        lt.add_column("type")
        lt.add_column("pack")
        lt.add_column("credits")
        lt.add_column("bonus_render_s")
        lt.add_column("expires_at")
        for row in ledger:
            lt.add_row(
                str(row.get("external_order_id", "")),
                str(row.get("entry_type", "")),
                str(row.get("pack_id", "")),
                f"{int(row.get('credits_delta', 0)):+d}",
                f"{int(row.get('bonus_render_seconds', 0)):+d}",
                str(row.get("expires_at") or "-")[:19],
            )
        console.print(lt)
    return 0


def _billing_topup(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    pack = args.pack or args.pack_pos
    if not pack:
        msg = "pack is required: pass topup_s, topup_m, or topup_l (aliases: s, m, l)"
        if cli_output.is_machine_output(args):
            cli_output.emit_usage_error(msg, json_mode=True)
        else:
            print(f"✗ {msg}", file=sys.stderr)
        return cli_output.EXIT_USAGE

    res = cli._client().billing_topup(pack)
    fmt = cli_output.get_output_format(args)
    if fmt == "json":
        cli_output.emit_json(res)
        return 0
    if fmt == "jsonl":
        cli_output.emit_jsonl([res])
        return 0
    if cli_output.is_quiet(args):
        return 0

    url = str(res.get("url") or "")
    console = cli._console()
    console.print(
        f"[green]✓[/] Top-up checkout ready for [bold]{res.get('pack', pack)}[/] "
        f"([cyan]+{res.get('credits', 0)}[/] AI credits, +{int(res.get('bonus_render_seconds', 0)) // 60} min)"
    )
    console.print(url, markup=False, highlight=False, soft_wrap=True)
    if (
        getattr(args, "open", False)
        and not getattr(args, "yes", False)
        and not cli_output.is_no_input(args)
        and sys.stdin.isatty()
        and url
    ):
        webbrowser.open(url)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    bill_sub = cli.subcommands(
        sub,
        "billing",
        help="Plans, usage, credit top-ups, Polar/Stripe checkout and billing portal",
    )

    p_plans = bill_sub.add_parser(
        "plans",
        help="List hosted plans (monthly + annual), top-up packs, and self-hosted license",
    )
    p_plans.add_argument(
        "--kind",
        choices=("subscription", "topup", "license"),
        default=None,
        help="Filter catalog by item kind",
    )
    p_plans.add_argument(
        "--interval",
        choices=("month", "year", "one_time"),
        default=None,
        help="Filter catalog by billing interval",
    )
    p_plans.add_argument("--url", help="API base URL (works unauthenticated)")
    p_plans.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_plans.set_defaults(func=_billing_plans)

    p_usage = bill_sub.add_parser(
        "usage",
        help="Show render minutes, AI credits, active top-up balances, and credit ledger",
    )
    p_usage.add_argument("--month", default=None, help="UTC month YYYY-MM (default: current month)")
    p_usage.add_argument("--ledger-limit", type=int, default=20, help="Maximum top-up ledger rows (1-100)")
    p_usage.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_usage.set_defaults(func=_billing_usage)

    p_topup = bill_sub.add_parser(
        "topup",
        help="Create a one-time Polar checkout URL for a credit top-up pack (topup_s, topup_m, topup_l)",
    )
    p_topup.add_argument(
        "pack_pos",
        nargs="?",
        choices=TOPUP_CHOICES,
        metavar="PACK",
        help="topup_s (s), topup_m (m), or topup_l (l)",
    )
    p_topup.add_argument(
        "--pack",
        choices=TOPUP_CHOICES,
        help="Top-up credit pack (topup_s, topup_m, topup_l)",
    )
    p_topup.add_argument("--open", action="store_true", help="Open checkout URL in browser (interactive TTY only)")
    p_topup.add_argument("--yes", "-y", action="store_true", help="Non-interactive mode; never prompt or open browser")
    p_topup.add_argument("--no-input", action="store_true", help="Never prompt or open browser")
    p_topup.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_topup.set_defaults(func=_billing_topup)
