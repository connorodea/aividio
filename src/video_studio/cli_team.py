"""`video-studio team`: manage team workspaces, member roles, email invites, server-side sessions, and OIDC SSO.

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document on stdout),
never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits non-zero on error.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

ROLES: tuple[str, ...] = ("owner", "editor", "viewer")
INVITE_STATUSES: tuple[str, ...] = ("pending", "accepted", "revoked", "expired")


def _confirm_destructive(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _resolve_url(args: argparse.Namespace) -> str:
    from video_studio import cli_output

    url = getattr(args, "url", None) or cli_output.current_context().url or os.environ.get("VS_API_URL")
    return (url or "http://localhost:8080").rstrip("/")


def _unauth_client(args: argparse.Namespace):
    from video_studio.client import Client, ClientConfig

    return Client(ClientConfig(_resolve_url(args), ""))


def _read_optional_password(args: argparse.Namespace) -> str | None:
    if getattr(args, "password", None):
        return str(args.password)
    if getattr(args, "password_stdin", False):
        return sys.stdin.read().rstrip("\r\n")
    if env_pw := os.environ.get("VS_PASSWORD"):
        return env_pw
    from video_studio import cli_output

    if not getattr(args, "yes", False) and not cli_output.is_no_input(args) and sys.stdin.isatty():
        pw = getpass.getpass("Password (leave blank if already signed in): ")
        return pw or None
    return None


def _workspace(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().team_workspace()
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        c = cli._console()
        c.print(
            f"[bold]{data['name']}[/]  plan [magenta]{data['plan']}[/]  "
            f"role [cyan]{data['role']}[/]  status [green]{data['billing_status']}[/]"
        )
        oidc_label = f"enabled ({data['oidc_slug']})" if data.get("oidc_enabled") else "off"
        c.print(
            f"members: {data['member_count']}  pending invites: {data['pending_invite_count']}  "
            f"active sessions: {data['active_session_count']}  OIDC SSO: {oidc_label}"
        )

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("tenant_id", "")))
    return 0


def _workspaces(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().auth_workspaces()
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit_table(
        rows,
        ("tenant_id", "name", "plan", "role", "status", "current"),
        lambda r: (
            str(r["tenant_id"]),
            str(r["name"]),
            str(r["plan"]),
            str(r["role"]),
            str(r["billing_status"]),
            "yes" if r.get("current") else "",
        ),
        title="Workspaces",
        empty_message="No workspaces found.",
        id_key="tenant_id",
        args=args,
    )
    return 0


def _members_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().team_members()
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit_table(
        rows,
        ("user_id", "email", "role", "display_name", "verified"),
        lambda r: (
            str(r["user_id"]),
            str(r["email"]),
            str(r["role"]),
            str(r.get("display_name") or ""),
            "yes" if r.get("email_verified") else "no",
        ),
        title="Team members",
        empty_message="No workspace members.",
        id_key="user_id",
        args=args,
    )
    return 0


def _members_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().team_member(args.user_id)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        cli._console().print(
            f"[bold]{data['email']}[/]  role [cyan]{data['role']}[/]  "
            f"user_id {data['user_id']}  verified={data['email_verified']}"
        )

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("user_id", "")))
    return 0


def _members_set_role(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().update_team_member(args.user_id, role=args.role, display_name=args.display_name)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(f"updated {data['email']} to role {data['role']}", args=args),
        args=args,
        quiet_value=str(data.get("user_id", "")),
    )
    return 0


def _members_remove(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_destructive(f"Remove member {args.user_id} and revoke their sessions?", args):
        return 1
    try:
        data = cli._client().remove_team_member(args.user_id)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(f"removed {data['email']} from workspace", args=args),
        args=args,
        quiet_value=str(data.get("user_id", "")),
    )
    return 0


def _invites_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().create_team_invite(args.email, role=args.role, expires_in_hours=args.expires_hours)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        cli_output.emit_success(f"invited {data['email']} as {data['role']} (id {data['id']})", args=args)
        cli._console().print(f"invite URL: {data['invite_url']}")

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("id", "")))
    return 0


def _invites_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().team_invites(status=args.status)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit_table(
        rows,
        ("id", "email", "role", "status", "expires_at"),
        lambda r: (
            str(r["id"]),
            str(r["email"]),
            str(r["role"]),
            str(r["status"]),
            str(r["expires_at"]),
        ),
        title="Team invites",
        empty_message="No invites found.",
        id_key="id",
        args=args,
    )
    return 0


def _invites_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().team_invite(args.invite_id)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        cli._console().print(
            f"[bold]{data['email']}[/]  role [cyan]{data['role']}[/]  "
            f"status [magenta]{data['status']}[/]  expires {data['expires_at']}"
        )

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("id", "")))
    return 0


def _invites_revoke(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_destructive(f"Revoke invite {args.invite_id}?", args):
        return 1
    try:
        data = cli._client().revoke_team_invite(args.invite_id)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(f"revoked invite {data['id']} ({data['email']})", args=args),
        args=args,
        quiet_value=str(data.get("id", "")),
    )
    return 0


def _invites_accept(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.client import ClientConfig, ClientError

    password = _read_optional_password(args)
    try:
        data = _unauth_client(args).accept_team_invite(
            args.token,
            password=password,
            display_name=args.display_name,
            mint_api_key=args.mint_api_key,
        )
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    saved_path = None
    if args.mint_api_key and isinstance(data.get("api_key"), str) and data["api_key"]:
        saved_path = str(ClientConfig(_resolve_url(args), data["api_key"]).save())
    out = {**data, **({"config_path": saved_path} if saved_path else {})}

    def _human() -> None:
        msg = f"joined {data.get('name', data.get('tenant_id', ''))} as {data.get('role', '')}"
        hint = f"saved credentials to {saved_path}" if saved_path else None
        cli_output.emit_success(msg, next_hint=hint, args=args)

    cli_output.emit(out, _human, args=args, quiet_value=str(data.get("tenant_id", "")))
    return 0


def _sessions_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().create_auth_session()
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(
            f"created server-side session {data['id']} (role={data['role']}, expires={data['expires_at']})",
            args=args,
        ),
        args=args,
        quiet_value=str(data.get("id", "")),
    )
    return 0


def _sessions_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().auth_sessions(user_id=args.user_id, include_revoked=args.include_revoked)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit_table(
        rows,
        ("id", "email", "role", "auth_method", "active", "expires_at"),
        lambda r: (
            str(r["id"]),
            str(r.get("email") or "(api-key)"),
            str(r["role"]),
            str(r["auth_method"]),
            "yes" if r.get("active") else "no",
            str(r["expires_at"]),
        ),
        title="Server-side sessions",
        empty_message="No sessions found.",
        id_key="id",
        args=args,
    )
    return 0


def _sessions_revoke(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_destructive(f"Revoke session {args.session_id}?", args):
        return 1
    try:
        data = cli._client().revoke_auth_session(args.session_id)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(f"revoked session {data['id']}", args=args),
        args=args,
        quiet_value=str(data.get("id", "")),
    )
    return 0


def _sessions_revoke_all(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    scope = "all workspace sessions" if args.all_tenant else "all matching sessions"
    if not _confirm_destructive(f"Revoke {scope}?", args):
        return 1
    try:
        data = cli._client().revoke_all_auth_sessions(user_id=args.user_id, all_tenant=args.all_tenant)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(f"revoked {data.get('revoked', 0)} session(s)", args=args),
        args=args,
        quiet_value=str(data.get("revoked", 0)),
    )
    return 0


def _sso_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().team_oidc_config()
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        c = cli._console()
        c.print(f"[bold]OIDC SSO[/]  slug [cyan]{data['slug']}[/]  enabled={data['enabled']}")
        c.print(f"issuer: {data['issuer']}  client_id: {data['client_id']}  secret_set={data['has_client_secret']}")
        c.print(
            f"default_role: {data['default_role']}  auto_provision: {data['auto_provision']}  "
            f"domains: {', '.join(data.get('allowed_domains') or []) or '(any)'}"
        )
        c.print(f"callback_url: {data['callback_url']}")

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("slug", "")))
    return 0


def _sso_set(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    client_secret = args.client_secret
    if args.client_secret_stdin:
        client_secret = sys.stdin.read().rstrip("\r\n")
    body: dict = {
        "slug": args.slug,
        "issuer": args.issuer,
        "client_id": args.client_id,
        "scopes": args.scopes,
        "allowed_domains": list(args.allowed_domain or []),
        "default_role": args.default_role,
        "auto_provision": args.auto_provision,
        "enabled": args.enabled,
    }
    if client_secret is not None:
        body["client_secret"] = client_secret
    if args.authorization_endpoint is not None:
        body["authorization_endpoint"] = args.authorization_endpoint
    if args.token_endpoint is not None:
        body["token_endpoint"] = args.token_endpoint
    if args.jwks_uri is not None:
        body["jwks_uri"] = args.jwks_uri
    if args.userinfo_endpoint is not None:
        body["userinfo_endpoint"] = args.userinfo_endpoint

    try:
        data = cli._client().set_team_oidc_config(body)
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(
            f"configured OIDC SSO slug {data['slug']} (callback: {data['callback_url']})",
            args=args,
        ),
        args=args,
        quiet_value=str(data.get("slug", "")),
    )
    return 0


def _sso_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_destructive("Delete OIDC SSO configuration for this workspace?", args):
        return 1
    try:
        cli._client().delete_team_oidc_config()
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    data = {"deleted": True}
    cli_output.emit(
        data,
        lambda: cli_output.emit_success("deleted OIDC SSO configuration", args=args),
        args=args,
        quiet_value="deleted",
    )
    return 0


def _sso_start(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = _unauth_client(args).start_oidc_login(
            args.slug,
            return_to=args.return_to,
            redirect_uri=args.redirect_uri,
        )
    except (ClientError, OSError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        cli._console().print(f"Open OIDC authorization URL:\n{data['authorization_url']}")

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("authorization_url", "")))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    team_sub = subcommands(sub, "team", help="Team workspaces: members, roles, invites, sessions, and OIDC SSO")

    p = team_sub.add_parser("workspace", help="Show workspace summary, member counts, and OIDC status")
    p.set_defaults(func=_workspace)

    p = team_sub.add_parser("workspaces", help="List all workspaces the authenticated user belongs to")
    p.set_defaults(func=_workspaces)

    # --- members ---
    members_sub = subcommands(team_sub, "members", help="List, inspect, update roles, or remove workspace members")
    p = members_sub.add_parser("list", help="List all members and roles in this workspace")
    p.set_defaults(func=_members_list)

    p = members_sub.add_parser("show", help="Show one workspace member by user UUID")
    p.add_argument("user_id", help="Member user UUID")
    p.set_defaults(func=_members_show)

    p = members_sub.add_parser("set-role", help="Update a member's role or display name (owner only)")
    p.add_argument("user_id", help="Member user UUID")
    p.add_argument("--role", required=True, choices=ROLES, help="New workspace role")
    p.add_argument("--display-name", dest="display_name", help="Optional display name")
    p.set_defaults(func=_members_set_role)

    p = members_sub.add_parser("remove", help="Remove a member and revoke their sessions (owner only)")
    p.add_argument("user_id", help="Member user UUID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_members_remove)

    # --- invites ---
    invites_sub = subcommands(team_sub, "invites", help="Create, list, inspect, revoke, or accept email invites")
    p = invites_sub.add_parser("create", help="Invite a user by email with an owner, editor, or viewer role")
    p.add_argument("--email", required=True, help="Invitee email address")
    p.add_argument("--role", default="editor", choices=ROLES, help="Workspace role (default: editor)")
    p.add_argument("--expires-hours", dest="expires_hours", type=int, default=168, help="Expiry in hours (1-336)")
    p.set_defaults(func=_invites_create)

    p = invites_sub.add_parser("list", help="List workspace invitations (owner only)")
    p.add_argument("--status", choices=INVITE_STATUSES, help="Filter by invite status")
    p.set_defaults(func=_invites_list)

    p = invites_sub.add_parser("show", help="Inspect one workspace invite by UUID")
    p.add_argument("invite_id", help="Invite UUID")
    p.set_defaults(func=_invites_show)

    p = invites_sub.add_parser("revoke", help="Revoke a pending workspace invite (owner only)")
    p.add_argument("invite_id", help="Invite UUID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_invites_revoke)

    p = invites_sub.add_parser("accept", help="Accept a workspace email invite token")
    p.add_argument("--token", required=True, help="One-time invite token (vsi_...)")
    p.add_argument("--password", help="Account password (required for new accounts)")
    p.add_argument("--password-stdin", dest="password_stdin", action="store_true", help="Read password from stdin")
    p.add_argument("--display-name", dest="display_name", help="Optional display name")
    p.add_argument("--mint-api-key", dest="mint_api_key", action="store_true", help="Mint and save a CLI API key")
    p.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p.set_defaults(func=_invites_accept)

    # --- sessions ---
    sessions_sub = subcommands(team_sub, "sessions", help="Create, list, and revoke server-side sessions")
    p = sessions_sub.add_parser("create", help="Exchange current credentials for a server-side session")
    p.set_defaults(func=_sessions_create)

    p = sessions_sub.add_parser("list", help="List server-side sessions in this workspace")
    p.add_argument("--user-id", dest="user_id", help="Filter sessions by user UUID (owner only)")
    p.add_argument("--include-revoked", dest="include_revoked", action="store_true", help="Include revoked sessions")
    p.set_defaults(func=_sessions_list)

    p = sessions_sub.add_parser("revoke", help="Revoke one server-side session by UUID")
    p.add_argument("session_id", help="Session UUID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_sessions_revoke)

    p = sessions_sub.add_parser("revoke-all", help="Revoke all sessions for yourself, a user, or the workspace")
    p.add_argument("--user-id", dest="user_id", help="Target user UUID (owner only)")
    p.add_argument("--all-tenant", dest="all_tenant", action="store_true", help="Revoke all tenant sessions (owner)")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_sessions_revoke_all)

    # --- sso ---
    sso_sub = subcommands(team_sub, "sso", help="Configure and initiate business-plan OIDC SSO")
    p = sso_sub.add_parser("show", help="Show this workspace's OIDC SSO configuration (owner only)")
    p.set_defaults(func=_sso_show)

    p = sso_sub.add_parser("set", help="Configure OIDC SSO for a business-plan workspace (owner only)")
    p.add_argument("--slug", required=True, help="Workspace SSO slug (3-64 lowercase chars/digits/hyphens)")
    p.add_argument("--issuer", required=True, help="Public HTTPS OIDC issuer URL")
    p.add_argument("--client-id", dest="client_id", required=True, help="OIDC client ID")
    p.add_argument("--client-secret", dest="client_secret", help="Optional OIDC client secret (sealed at rest)")
    p.add_argument(
        "--client-secret-stdin", dest="client_secret_stdin", action="store_true", help="Read secret from stdin"
    )
    p.add_argument("--scopes", default="openid email profile", help="Space-separated OIDC scopes")
    p.add_argument("--allowed-domain", dest="allowed_domain", action="append", help="Allowed email domain (repeatable)")
    p.add_argument("--default-role", dest="default_role", default="viewer", choices=ROLES, help="Auto-provisioned role")
    p.add_argument(
        "--auto-provision",
        dest="auto_provision",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically provision workspace members on first OIDC login",
    )
    p.add_argument(
        "--enabled",
        dest="enabled",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable or disable OIDC login for this workspace",
    )
    p.add_argument("--authorization-endpoint", dest="authorization_endpoint", help="Override authorization endpoint")
    p.add_argument("--token-endpoint", dest="token_endpoint", help="Override token endpoint")
    p.add_argument("--jwks-uri", dest="jwks_uri", help="Override JWKS URI")
    p.add_argument("--userinfo-endpoint", dest="userinfo_endpoint", help="Override userinfo endpoint")
    p.set_defaults(func=_sso_set)

    p = sso_sub.add_parser("delete", help="Delete this workspace's OIDC SSO configuration (owner only)")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_sso_delete)

    p = sso_sub.add_parser("start", help="Start an OIDC PKCE login flow and print the authorization URL")
    p.add_argument("--slug", required=True, help="Workspace SSO slug")
    p.add_argument("--return-to", dest="return_to", help="Relative return path after login (e.g. /)")
    p.add_argument("--redirect-uri", dest="redirect_uri", help="Override public HTTPS redirect URI")
    p.set_defaults(func=_sso_start)
