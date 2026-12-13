"""Self-serve auth and billing CLI commands: `signup`, `logout`, `auth`, `billing`, and email login helper."""

import argparse
import getpass
import json
import os
import sys


def _emit_json(data: object) -> None:
    print(json.dumps(data))


def _err(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _can_prompt(args: argparse.Namespace) -> bool:
    return not getattr(args, "yes", False) and sys.stdin.isatty()


def _resolve_url(args: argparse.Namespace) -> str:
    url = getattr(args, "url", None) or os.environ.get("VS_API_URL") or "http://localhost:8080"
    return url.rstrip("/")


def _read_password(args: argparse.Namespace, *, prompt: str = "Password: ") -> str | None:
    if getattr(args, "password", None):
        return str(args.password)
    if getattr(args, "password_stdin", False):
        return sys.stdin.read().rstrip("\r\n")
    if env_pw := os.environ.get("VS_PASSWORD"):
        return env_pw
    if _can_prompt(args):
        return getpass.getpass(prompt)
    return None


def _unauth_client(url: str):
    from video_studio.client import Client, ClientConfig

    return Client(ClientConfig(url, ""))


def login_with_email(args: argparse.Namespace) -> int:
    """Handle `video-studio login --email <email>` by minting an API key via POST /v1/auth/login."""
    from video_studio import cli
    from video_studio.client import ClientConfig, ClientError

    email = str(args.email).strip()
    password = _read_password(args)
    if not password:
        return _err("password required (pass --password, --password-stdin, or set VS_PASSWORD)")
    url = _resolve_url(args)
    try:
        res = _unauth_client(url).auth_login(email, password, mint_api_key=True)
    except (ClientError, OSError) as exc:
        return _err(f"login failed: {exc}")

    api_key = res.get("api_key")
    if not isinstance(api_key, str) or not api_key:
        return _err("server did not return an API key")
    saved_path = ClientConfig(url, api_key).save()

    out = {**res, "url": url, "config_path": str(saved_path)}
    if getattr(args, "json", False):
        _emit_json(out)
        return 0

    console = cli._console()
    console.print(
        f"[green]logged in[/] as [bold]{res.get('email', email)}[/]  "
        f"plan [magenta]{res.get('plan', '')}[/]  status [cyan]{res.get('status', '')}[/]"
    )
    console.print(f"saved credentials to {saved_path} (mode 600)")
    if not res.get("active", True) and res.get("pricing_url"):
        console.print(f"[yellow]Payment required:[/] complete your subscription at {res['pricing_url']}")
    return 0


def _signup(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientConfig, ClientError

    email = (args.email or "").strip()
    if not email:
        if _can_prompt(args):
            email = input("Email: ").strip()
        else:
            return _err("--email is required in non-interactive mode")
    password = _read_password(args)
    if not password:
        return _err("password required (pass --password, --password-stdin, or set VS_PASSWORD)")

    url = _resolve_url(args)
    try:
        res = _unauth_client(url).auth_signup(email, password, name=args.name, mint_api_key=True)
    except (ClientError, OSError) as exc:
        return _err(f"signup failed: {exc}")

    api_key = res.get("api_key")
    saved_path = None
    if isinstance(api_key, str) and api_key:
        saved_path = ClientConfig(url, api_key).save()

    out = {**res, "url": url, "config_path": str(saved_path) if saved_path else None}
    if args.json:
        _emit_json(out)
        return 0

    console = cli._console()
    if saved_path:
        console.print(
            f"[green]account created[/] for [bold]{res.get('email', email)}[/]  "
            f"plan [magenta]{res.get('plan', '')}[/]  status [cyan]{res.get('status', '')}[/]"
        )
        console.print(f"saved credentials to {saved_path} (mode 600)")
    else:
        detail = res.get("detail") or "check your email to verify your account, then sign in to continue"
        console.print(f"[green]signup submitted[/] for [bold]{res.get('email', email)}[/]: {detail}")
        console.print(f"Sign in with: video-studio login --url {url} --email {res.get('email', email)}")
    if res.get("pricing_url"):
        console.print(f"Next step — activate your subscription at: {res['pricing_url']}")
    return 0


def _logout(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import CONFIG_PATH, ClientError

    remote_ok = False
    try:
        cli._client().auth_logout()
        remote_ok = True
    except (ClientError, OSError):
        pass

    removed = False
    if CONFIG_PATH.exists():
        CONFIG_PATH.unlink()
        removed = True

    data = {"ok": True, "remote_logout": remote_ok, "config_removed": removed}
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print("[green]logged out[/]" if removed or remote_ok else "not logged in")
    return 0


def _auth_me(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().auth_me()
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    label = data.get("email") or data.get("name") or data.get("tenant_id")
    console.print(
        f"[bold]{label}[/]  plan [magenta]{data.get('plan', '')}[/]  "
        f"status [cyan]{data.get('status', '')}[/]  ({data.get('tenant_id', '')})"
    )
    if not data.get("active", True) and data.get("pricing_url"):
        console.print(f"Payment URL: {data['pricing_url']}")
    return 0


def _auth_verify_email(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = _unauth_client(_resolve_url(args)).auth_verify_email(args.token)
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print(f"[green]verified[/] {data.get('email', '')}")
    return 0


def _auth_reset_request(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = _unauth_client(_resolve_url(args)).auth_password_reset_request(args.email)
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print(data.get("detail", "password reset requested"))
    return 0


def _auth_reset_confirm(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    password = _read_password(args, prompt="New password: ")
    if not password:
        return _err("new password required (pass --password, --password-stdin, or set VS_PASSWORD)")
    try:
        data = _unauth_client(_resolve_url(args)).auth_password_reset_confirm(args.token, password)
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print("[green]password updated[/]")
    return 0


def _billing_status(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().billing_status()
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(
        f"[bold]{data.get('name', '')}[/]  plan [magenta]{data.get('plan', '')}[/]  "
        f"status [cyan]{data.get('status', '')}[/]  ({data.get('tenant_id', '')})"
    )
    if not data.get("active", True) and data.get("pricing_url"):
        console.print(f"Complete payment at: {data['pricing_url']}")
    return 0


def _billing_plans(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        plans = _unauth_client(_resolve_url(args)).billing_plans()
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(plans)
        return 0
    table = Table(title="Subscription plans")
    table.add_column("id")
    table.add_column("name")
    table.add_column("price")
    table.add_column("monthly render (s)")
    table.add_column("concurrency")
    for p in plans:
        limits = p.get("limits") or {}
        table.add_row(
            str(p.get("id", "")),
            str(p.get("name", "")),
            str(p.get("price_display") or p.get("lookup_key") or "Stripe"),
            str(limits.get("monthly_render_seconds", "")),
            str(limits.get("max_concurrent_jobs", "")),
        )
    cli._console().print(table)
    return 0


def _billing_checkout(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().billing_checkout(args.plan)
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print(f"Open checkout URL: {data.get('url', '')}")
    return 0


def _billing_portal(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().billing_portal()
    except (ClientError, OSError) as exc:
        return _err(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print(f"Open billing portal: {data.get('url', '')}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    p = sub.add_parser("signup", help="Create an account and get the payment URL")
    p.add_argument("--url", help="API base URL (default: VS_API_URL or http://localhost:8080)")
    p.add_argument("--email", help="Account email address")
    p.add_argument("--password", help="Account password (min 8 chars)")
    p.add_argument("--password-stdin", action="store_true", help="Read password from stdin")
    p.add_argument("--name", help="Workspace display name")
    p.add_argument("--yes", action="store_true", help="Non-interactive mode; never prompt")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_signup)

    p = sub.add_parser("logout", help="Log out and remove saved CLI credentials")
    p.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_logout)

    auth_sub = cli.subcommands(sub, "auth", help="Account authentication helpers (me, verify-email, password reset)")
    p = auth_sub.add_parser("me", help="Show the currently authenticated account and billing status")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_auth_me)

    p = auth_sub.add_parser("verify-email", help="Verify your email address with a token")
    p.add_argument("--token", required=True, help="Email verification token")
    p.add_argument("--url", help="API base URL")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_auth_verify_email)

    p = auth_sub.add_parser("reset-request", help="Request a password reset link")
    p.add_argument("--email", required=True, help="Account email address")
    p.add_argument("--url", help="API base URL")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_auth_reset_request)

    p = auth_sub.add_parser("reset-confirm", help="Confirm a password reset with a token")
    p.add_argument("--token", required=True, help="Password reset token")
    p.add_argument("--password", help="New password (min 8 chars)")
    p.add_argument("--password-stdin", action="store_true", help="Read new password from stdin")
    p.add_argument("--url", help="API base URL")
    p.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_auth_reset_confirm)

    bill_sub = cli.subcommands(sub, "billing", help="Subscription status, plans, Stripe checkout and billing portal")
    p = bill_sub.add_parser("status", help="Show subscription plan and billing status")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_billing_status)

    p = bill_sub.add_parser("plans", help="List available subscription plans")
    p.add_argument("--url", help="API base URL")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_billing_plans)
