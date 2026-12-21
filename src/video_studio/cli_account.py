"""`video-studio account`, `video-studio account spend`, and `video-studio doctor` (CLI-09). `account` shows the plan,
limits and usage this billing period from GET /v1/account. `account spend` shows unified monthly USD spend across
provider, agent, and studio usage vs the plan cap from GET /v1/account/spend. `doctor` runs the same checks as the
menu's doctor (menu.logic.run_doctor: /health, clock, /ready, API key, latency, ffmpeg/ffprobe) and exits 1 when any
fails."""

import argparse

# usage field -> the limit it counts against; any other field prints as-is
USAGE_LIMITS = {"render_seconds_used": "monthly_render_seconds", "jobs_running": "max_concurrent_jobs"}


def _bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _seconds(n: float) -> str:
    if n >= 3600:
        return f"{n / 3600:.1f} h"
    if n >= 600:
        return f"{n / 60:.1f} min"
    return f"{n:g} s"


def _fmt(key: str, value) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return str(value)
    if "bytes" in key:
        return _bytes(value)
    if "seconds" in key:
        return _seconds(value)
    return str(value)


def _account(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    client = cli._client()
    try:
        acct = client.account()
    except ClientError as exc:
        if exc.status == 402 and hasattr(client, "billing_status"):
            acct = client.billing_status()
        else:
            raise
    console = cli._console()
    if cli_output.is_json(args):
        cli_output.emit_json(acct)
        return 0
    if cli_output.is_quiet(args):
        return 0
    status_val = acct.get("status") or acct.get("billing_status")
    status_part = f"  status [cyan]{status_val}[/]" if status_val else ""
    console.print(
        f"[bold]{acct.get('name', '')}[/]  plan [magenta]{acct.get('plan', '')}[/]{status_part}  "
        f"({acct.get('tenant_id', '')})"
    )
    if acct.get("active") is False and acct.get("pricing_url"):
        console.print(f"[yellow]Payment required:[/] complete your subscription at {acct['pricing_url']}")
    for title, key in (("Limits", "limits"), ("Usage this billing period", "usage")):
        t = Table(title=title)
        t.add_column("name")
        t.add_column("value")
        limits = acct.get("limits") or {}
        for name, value in (acct.get(key) or {}).items():
            shown = _fmt(name, value)
            if key == "usage" and USAGE_LIMITS.get(name) in limits:
                shown = f"{shown} / {_fmt(USAGE_LIMITS[name], limits[USAGE_LIMITS[name]])}"
            t.add_row(name, shown)
        console.print(t)
    return 0


def _account_spend(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    client = cli._client()
    data = client.account_spend(month=getattr(args, "month", None))
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    if cli_output.is_quiet(args):
        return 0

    console = cli._console()
    cap = data.get("cap") or {}
    totals = data.get("totals") or {}
    sources = data.get("sources") or {}
    compute = data.get("compute_quota") or {}

    cap_usd = cap.get("monthly_usd")
    cap_label = f"${cap_usd:.4f} USD" if cap_usd is not None else "unconfigured"
    rem_usd = totals.get("remaining_usd")
    rem_label = f"${rem_usd:.6f} USD" if rem_usd is not None else "n/a"
    mode = data.get("enforcement_mode", "warn")
    status_tag = (
        "[red]BLOCKED[/]"
        if totals.get("blocked")
        else ("[yellow]OVER CAP (warn)[/]" if totals.get("over_cap") else "[green]OK[/]")
    )

    console.print(
        f"[bold]Unified spend ({data.get('month', '')})[/]  plan [magenta]{data.get('plan', '')}[/]  "
        f"mode [cyan]{mode}[/]  status {status_tag}"
    )
    console.print(
        f"  charged: ${totals.get('charged_usd', 0.0):.6f} USD  "
        f"(settled: ${totals.get('settled_usd', 0.0):.6f}, reserved: ${totals.get('reserved_usd', 0.0):.6f}, "
        f"uncertain: ${totals.get('uncertain_usd', 0.0):.6f})"
    )
    console.print(f"  plan cap: {cap_label}  remaining: {rem_label}")
    if cap_usd is None and cap.get("reason"):
        console.print(f"  [dim]{cap['reason']}[/]")
    if compute:
        console.print(
            f"  cpu concurrency: {compute.get('active_cpu_ops', 0)} / {compute.get('max_concurrent_cpu_ops', 1)}"
        )

    table = Table(title="Spend by source")
    table.add_column("source")
    table.add_column("charged_usd")
    table.add_column("settled_usd")
    table.add_column("reserved_usd")
    table.add_column("uncertain_usd")
    table.add_column("entries")
    for name in ("provider", "agent", "studio"):
        bucket = sources.get(name) or {}
        table.add_row(
            name,
            f"${bucket.get('charged_usd', 0.0):.6f}",
            f"${bucket.get('settled_usd', 0.0):.6f}",
            f"${bucket.get('reserved_usd', 0.0):.6f}",
            f"${bucket.get('uncertain_usd', 0.0):.6f}",
            str(bucket.get("entries", 0)),
        )
    console.print(table)
    return 0


def _doctor(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError
    from video_studio.menu.logic import run_doctor

    local_only = bool(getattr(args, "local", False))
    if local_only:
        checks = []
    else:
        try:
            client = cli._client()
        except ClientError:
            client = None  # run_doctor reports "logged in" as a failed check
        checks = run_doctor(client)
    failed = [c for c in checks if not c.ok]
    include_media = local_only or bool(getattr(args, "media", False))
    media_report = None
    if include_media:
        from video_studio.media_precheck import format_media_report, media_dependency_report

        media_report = media_dependency_report()
    overall_ok = (not failed) and (media_report.ok if media_report is not None else True)
    if cli_output.is_json(args):
        payload = {
            "ok": overall_ok,
            "passed": len(checks) - len(failed),
            "total": len(checks),
            "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in checks],
        }
        if media_report is not None:
            payload["media"] = media_report.to_dict()
        cli_output.emit_json(payload)
        return 0 if overall_ok else 1
    if not cli_output.is_quiet(args):
        console = cli._console()
        for c in checks:
            mark = "[green]PASS[/]" if c.ok else "[red]FAIL[/]"
            console.print(f"{mark}  {c.name}  [dim]{c.detail}[/]")
        console.print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
        if media_report is not None:
            console.print("")
            console.print(format_media_report(media_report))
    return 0 if overall_ok else 1


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("account", help="Your plan, limits, usage, and unified monthly spend")
    p.add_argument("--json", action="store_true", help="print the raw JSON")
    p.set_defaults(func=_account)
    acct_sub = p.add_subparsers(dest="account_cmd")
    sp = acct_sub.add_parser("spend", help="Unified monthly USD spend (provider, agent, studio) vs plan cap")
    sp.add_argument("--month", default=None, help="UTC month YYYY-MM (default: current month)")
    sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print the raw JSON")
    sp.set_defaults(func=_account_spend)
    p = sub.add_parser("doctor", help="Check the API, its dependencies and local tools; exit 1 if any fails")
    p.add_argument(
        "--local", action="store_true", help="check local media dependencies without API login or network access"
    )
    p.add_argument(
        "--media",
        action="store_true",
        help="include local media tool versions, FFmpeg codecs/filters, ImageMagick formats, and missing capabilities",
    )
    p.set_defaults(func=_doctor)
