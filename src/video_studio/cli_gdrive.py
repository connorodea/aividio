"""`video-studio gdrive`: manage least-privilege Google Drive folder automation (VS-09-004).

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document
on stdout, nothing else), never puts OAuth tokens in argv (reads from `--token-file` or
`--token-stdin`), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with semantic non-zero codes on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

LICENSE_BASIS_CHOICES: tuple[str, ...] = (
    "customer-owned",
    "cleared-commercial-license",
    "public-domain",
)


def _usage(message: str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    cli_output.emit_usage_error(message, json_mode=cli_output.is_json(args))
    return cli_output.EXIT_USAGE


def _read_secret_file(raw_path: str, label: str, args: argparse.Namespace) -> str | None:
    from video_studio import cli_channels, cli_output

    path = Path(raw_path).expanduser()
    if not path.is_file():
        _usage(f"{label} file not found: {path}", args)
        return None
    if cli_channels.too_open(path) and not cli_output.is_machine_output(args):
        print(f"warning: {path} can be read by other users; run `chmod 600 {path}`", file=sys.stderr)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        _usage(f"cannot read {label} file: {type(exc).__name__}", args)
        return None
    if not text:
        _usage(f"{label} is empty", args)
        return None
    return text


def _read_access_token(args: argparse.Namespace) -> str | None:
    if getattr(args, "token_stdin", False):
        text = sys.stdin.read().strip()
        if not text:
            _usage("access token from stdin is empty", args)
            return None
        return text
    token_file = getattr(args, "token_file", None)
    if not token_file:
        _usage("supply --token-file PATH or --token-stdin (tokens are never passed in argv)", args)
        return None
    return _read_secret_file(token_file, "access token", args)


def _confirm(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _emit_connection(conn: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Google Drive Connection {conn['connection_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("connection_id", str(conn["connection_id"]))
        t.add_row("account_email", str(conn.get("account_email") or "—"))
        t.add_row("granted_scopes", ", ".join(conn.get("granted_scopes") or []))
        t.add_row("has_refresh_token", "yes" if conn.get("has_refresh_token") else "no")
        t.add_row("updated_at", str(conn.get("updated_at") or ""))
        cli._console().print(t)

    cli_output.emit(conn, _human, args=args, quiet_value=str(conn["connection_id"]))


def _emit_watch(watch: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Drive Watch {watch['name']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("watch_id", str(watch["watch_id"]))
        t.add_row("name", str(watch["name"]))
        t.add_row("connection_id", str(watch["connection_id"]))
        t.add_row("input_folder_id", str(watch["input_folder_id"]))
        t.add_row("output_folder_id", str(watch["output_folder_id"]))
        t.add_row("template", str(watch["template"]))
        t.add_row("voice", str(watch.get("voice") or "default"))
        t.add_row("clips_count", str(watch["clips_count"]))
        t.add_row("plan_name", str(watch["plan_name"]))
        t.add_row("paused", "yes" if watch.get("paused") else "no")
        t.add_row("last_polled_at", str(watch.get("last_polled_at") or "never"))
        cli._console().print(t)

    cli_output.emit(watch, _human, args=args, quiet_value=str(watch["watch_id"]))


def _emit_item(item: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Drive Sync Item {item['item_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("item_id", str(item["item_id"]))
        t.add_row("watch_id", str(item["watch_id"]))
        t.add_row("drive_file_id", str(item["drive_file_id"]))
        t.add_row("drive_file_name", str(item["drive_file_name"]))
        t.add_row("state", str(item["state"]))
        t.add_row("job_id", str(item.get("job_id") or "—"))
        t.add_row("output_drive_file_id", str(item.get("output_drive_file_id") or "—"))
        t.add_row("caption_drive_file_id", str(item.get("caption_drive_file_id") or "—"))
        if item.get("error_message"):
            t.add_row("error_message", str(item["error_message"]))
        cli._console().print(t)

    cli_output.emit(item, _human, args=args, quiet_value=str(item["item_id"]))


def _authorize_url(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    res = cli._client().gdrive_authorize_url(
        client_id=args.client_id,
        redirect_uri=args.redirect_uri,
        state=args.state,
        code_challenge=args.code_challenge,
        scopes=args.scope or None,
        access_type=args.access_type,
        prompt=args.prompt,
    )
    cli_output.emit(
        res,
        lambda: cli._console().print(res["authorize_url"]),
        args=args,
        quiet_value=str(res["authorize_url"]),
    )
    return cli_output.EXIT_OK


def _connections_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().gdrive_connections()
    cli_output.emit_table(
        rows,
        ("connection_id", "email", "scopes", "refresh", "updated_at"),
        lambda r: (
            str(r["connection_id"]),
            str(r.get("account_email") or "—"),
            ", ".join(r.get("granted_scopes") or []),
            "yes" if r.get("has_refresh_token") else "no",
            str(r.get("updated_at") or ""),
        ),
        title="Google Drive Connections",
        empty_message="No Google Drive connections configured.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _connections_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    conn = cli._client().gdrive_connection(args.connection_id)
    _emit_connection(conn, args)
    return cli_output.EXIT_OK


def _connections_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    token = _read_access_token(args)
    if token is None:
        return cli_output.EXIT_USAGE
    refresh = None
    if args.refresh_token_file:
        refresh = _read_secret_file(args.refresh_token_file, "refresh token", args)
        if refresh is None:
            return cli_output.EXIT_USAGE
    conn = cli._client().create_gdrive_connection(
        access_token=token,
        refresh_token=refresh,
        granted_scopes=args.scope or None,
        account_email=args.email,
        connection_id=args.connection_id,
        verify_remote_scopes=args.verify_remote_scopes,
    )
    del token, refresh
    _emit_connection(conn, args, title=f"Saved Drive Connection {conn['connection_id']}")
    return cli_output.EXIT_OK


def _connections_update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    token = _read_access_token(args)
    if token is None:
        return cli_output.EXIT_USAGE
    refresh = None
    if args.refresh_token_file:
        refresh = _read_secret_file(args.refresh_token_file, "refresh token", args)
        if refresh is None:
            return cli_output.EXIT_USAGE
    conn = cli._client().update_gdrive_connection(
        args.connection_id,
        access_token=token,
        refresh_token=refresh,
        granted_scopes=args.scope or None,
        verify_remote_scopes=args.verify_remote_scopes,
    )
    del token, refresh
    _emit_connection(conn, args, title=f"Updated Drive Connection {conn['connection_id']}")
    return cli_output.EXIT_OK


def _connections_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm(f"Delete Google Drive connection {args.connection_id} and its watches?", args):
        return cli_output.EXIT_ERROR
    out = cli._client().delete_gdrive_connection(args.connection_id)
    cli_output.emit(
        out,
        lambda: cli._console().print(f"Deleted Google Drive connection {args.connection_id}"),
        args=args,
        quiet_value=str(args.connection_id),
    )
    return cli_output.EXIT_OK


def _watches_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().gdrive_watches()
    cli_output.emit_table(
        rows,
        ("watch_id", "name", "input", "output", "template", "paused"),
        lambda r: (
            str(r["watch_id"]),
            str(r["name"]),
            str(r["input_folder_id"]),
            str(r["output_folder_id"]),
            str(r["template"]),
            "yes" if r.get("paused") else "no",
        ),
        title="Google Drive Folder Watches",
        empty_message="No Google Drive folder watches configured.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _watches_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    watch = cli._client().gdrive_watch(args.watch_id)
    _emit_watch(watch, args)
    return cli_output.EXIT_OK


def _watches_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    watch = cli._client().create_gdrive_watch(
        connection_id=args.connection_id,
        input_folder_id=args.input_folder,
        output_folder_id=args.output_folder,
        name=args.name,
        template=args.template,
        voice=args.voice,
        clips_count=args.clips,
    )
    _emit_watch(watch, args, title=f"Created Drive Watch {watch['name']}")
    return cli_output.EXIT_OK


def _watches_update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if (
        args.name is None
        and args.template is None
        and args.voice is None
        and not args.clear_voice
        and args.clips is None
        and args.paused is None
    ):
        return _usage(
            "specify at least one field to update "
            "(--name, --template, --voice/--clear-voice, --clips, --pause/--resume)",
            args,
        )
    watch = cli._client().update_gdrive_watch(
        args.watch_id,
        name=args.name,
        template=args.template,
        voice=args.voice,
        clear_voice=args.clear_voice,
        clips_count=args.clips,
        paused=args.paused,
    )
    _emit_watch(watch, args, title=f"Updated Drive Watch {watch['name']}")
    return cli_output.EXIT_OK


def _watches_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm(f"Delete Google Drive watch {args.watch_id}?", args):
        return cli_output.EXIT_ERROR
    out = cli._client().delete_gdrive_watch(args.watch_id)
    cli_output.emit(
        out,
        lambda: cli._console().print(f"Deleted Google Drive watch {args.watch_id}"),
        args=args,
        quiet_value=str(args.watch_id),
    )
    return cli_output.EXIT_OK


def _watches_sync(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    summary = cli._client().sync_gdrive_watch(
        args.watch_id,
        verify_remote_scopes=args.verify_remote_scopes,
        rights_attested=not args.no_rights_attestation,
        license_basis=args.license_basis,
        attested_by=args.attested_by,
    )

    def _human() -> None:
        t = Table(title=f"Drive Sync Summary ({summary['watch_id']})", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("skipped_paused", "yes" if summary.get("skipped_paused") else "no")
        t.add_row("discovered", str(summary["discovered_count"]))
        t.add_row("downloaded", str(summary["downloaded_count"]))
        t.add_row("jobs_created", str(summary["jobs_created_count"]))
        t.add_row("duplicates_skipped", str(summary["duplicates_skipped"]))
        t.add_row("failed", str(summary["failed_count"]))
        t.add_row("created_job_ids", ", ".join(summary.get("created_job_ids") or []) or "—")
        cli._console().print(t)

    cli_output.emit(summary, _human, args=args, quiet_value=str(summary["jobs_created_count"]))
    return cli_output.EXIT_OK


def _items_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().gdrive_items(watch_id=args.watch_id)
    cli_output.emit_table(
        rows,
        ("item_id", "watch_id", "file", "state", "job_id", "output_file"),
        lambda r: (
            str(r["item_id"]),
            str(r["watch_id"]),
            str(r["drive_file_name"]),
            str(r["state"]),
            str(r.get("job_id") or "—"),
            str(r.get("output_drive_file_id") or "—"),
        ),
        title="Google Drive Sync Items",
        empty_message="No Google Drive sync items found.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _items_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    item = cli._client().gdrive_item(args.item_id)
    _emit_item(item, args)
    return cli_output.EXIT_OK


def _items_writeback(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    approved = bool(args.approve or args.yes)
    if not approved:
        if cli_output.is_machine_output(args) or cli_output.is_no_input(args) or not sys.stdin.isatty():
            return _usage("explicit approval is required for Drive writeback; pass --approve or --yes", args)
        answer = (
            input(f"Approve writing finished outputs for sync item {args.item_id} to Google Drive? [y/N] ")
            .strip()
            .lower()
        )
        if answer not in ("y", "yes"):
            return cli_output.EXIT_ERROR
        approved = True

    res = cli._client().writeback_gdrive_item(
        args.item_id,
        approved=approved,
        include_captions=not args.no_captions,
        include_manifest_json=args.include_manifest,
        verify_remote_scopes=args.verify_remote_scopes,
    )

    def _human() -> None:
        t = Table(title=f"Drive Writeback ({res['item_id']})", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("item_id", str(res["item_id"]))
        t.add_row("job_id", str(res["job_id"]))
        t.add_row("output_drive_file_id", str(res["output_drive_file_id"]))
        t.add_row("caption_drive_file_id", str(res.get("caption_drive_file_id") or "—"))
        t.add_row("manifest_drive_file_id", str(res.get("manifest_drive_file_id") or "—"))
        t.add_row("output_sha256", str(res["output_sha256"]))
        if res.get("web_view_link"):
            t.add_row("web_view_link", str(res["web_view_link"]))
        cli._console().print(t)

    cli_output.emit(res, _human, args=args, quiet_value=str(res["output_drive_file_id"]))
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "gdrive",
        help="Least-privilege Google Drive watched-folder automation (drive.file scope only)",
    )
    gs = p.add_subparsers(dest="gdrive_cmd", required=True)

    # gdrive authorize-url
    au = gs.add_parser(
        "authorize-url",
        help="Build a PKCE S256 Google OAuth authorize URL locked to drive.file",
    )
    au.add_argument("--client-id", required=True, help="Google OAuth client ID")
    au.add_argument("--redirect-uri", required=True, help="HTTPS OAuth redirect URI")
    au.add_argument("--state", required=True, help="CSRF state token")
    au.add_argument("--code-challenge", required=True, help="PKCE S256 code challenge")
    au.add_argument("--scope", action="append", help="OAuth scope (repeatable; must include drive.file only)")
    au.add_argument("--access-type", choices=("offline", "online"), default="offline", help="OAuth access_type")
    au.add_argument("--prompt", default="consent", help="OAuth prompt parameter")
    au.set_defaults(func=_authorize_url)

    # gdrive connections ...
    conns = gs.add_parser("connections", help="Manage tenant Google Drive OAuth connections")
    cs = conns.add_subparsers(dest="gdrive_conn_cmd", required=True)

    c_list = cs.add_parser("list", help="List this tenant's Google Drive connections (no tokens)")
    c_list.set_defaults(func=_connections_list)

    c_show = cs.add_parser("show", help="Show one Google Drive connection")
    c_show.add_argument("connection_id", help="Connection ID")
    c_show.set_defaults(func=_connections_show)

    c_create = cs.add_parser("create", help="Save a tenant-supplied Google Drive OAuth connection")
    tok_grp = c_create.add_mutually_exclusive_group(required=True)
    tok_grp.add_argument("--token-file", help="Path to file containing the OAuth access token")
    tok_grp.add_argument("--token-stdin", action="store_true", help="Read OAuth access token from stdin")
    c_create.add_argument("--refresh-token-file", help="Optional path to file containing the refresh token")
    c_create.add_argument("--email", help="Optional Google account email for display")
    c_create.add_argument("--scope", action="append", help="Granted OAuth scope (repeatable; drive.file only)")
    c_create.add_argument("--connection-id", help="Optional explicit connection ID")
    c_create.add_argument(
        "--verify-remote-scopes",
        action="store_true",
        help="Verify granted scopes live against Google OAuth tokeninfo before saving",
    )
    c_create.set_defaults(func=_connections_create)

    c_update = cs.add_parser("update", help="Rotate OAuth tokens for a Google Drive connection")
    c_update.add_argument("connection_id", help="Connection ID")
    utok_grp = c_update.add_mutually_exclusive_group(required=True)
    utok_grp.add_argument("--token-file", help="Path to file containing the new OAuth access token")
    utok_grp.add_argument("--token-stdin", action="store_true", help="Read new OAuth access token from stdin")
    c_update.add_argument("--refresh-token-file", help="Optional path to file containing a new refresh token")
    c_update.add_argument("--scope", action="append", help="Granted OAuth scope (repeatable; drive.file only)")
    c_update.add_argument(
        "--verify-remote-scopes",
        action="store_true",
        help="Verify granted scopes live against Google OAuth tokeninfo before updating",
    )
    c_update.set_defaults(func=_connections_update)

    c_del = cs.add_parser("delete", help="Delete a Google Drive connection and cascading watches")
    c_del.add_argument("connection_id", help="Connection ID")
    c_del.add_argument("--yes", "-y", action="store_true", help="Skip delete confirmation prompt")
    c_del.set_defaults(func=_connections_delete)

    # gdrive watches ...
    watches = gs.add_parser("watches", help="Manage watched Google Drive input/output folder pairs")
    ws = watches.add_subparsers(dest="gdrive_watch_cmd", required=True)

    w_list = ws.add_parser("list", help="List this tenant's watched Google Drive folder pairs")
    w_list.set_defaults(func=_watches_list)

    w_show = ws.add_parser("show", help="Show one watched Google Drive folder pair")
    w_show.add_argument("watch_id", help="Watch ID")
    w_show.set_defaults(func=_watches_show)

    w_create = ws.add_parser("create", help="Create a watched input/output Google Drive folder pair")
    w_create.add_argument("--connection-id", required=True, help="Owned Drive connection ID")
    w_create.add_argument("--input-folder", required=True, help="Input Google Drive folder ID")
    w_create.add_argument(
        "--output-folder", required=True, help="Output Google Drive folder ID (must differ from input)"
    )
    w_create.add_argument("--name", default="Drive Watch", help="Display name for the watch")
    w_create.add_argument("--template", default="bold", help="Render template name")
    w_create.add_argument("--voice", help="Optional voice ID")
    w_create.add_argument("--clips", type=int, default=3, help="Number of clips per video (1..10)")
    w_create.set_defaults(func=_watches_create)

    w_update = ws.add_parser("update", help="Update settings or paused state on a folder watch")
    w_update.add_argument("watch_id", help="Watch ID")
    w_update.add_argument("--name", help="New watch display name")
    w_update.add_argument("--template", help="New render template name")
    vgrp = w_update.add_mutually_exclusive_group()
    vgrp.add_argument("--voice", help="New voice ID")
    vgrp.add_argument("--clear-voice", action="store_true", help="Reset voice to default")
    w_update.add_argument("--clips", type=int, help="New clip count (1..10)")
    pgrp = w_update.add_mutually_exclusive_group()
    pgrp.add_argument("--pause", dest="paused", action="store_true", default=None, help="Pause polling")
    pgrp.add_argument("--resume", dest="paused", action="store_false", help="Resume polling")
    w_update.set_defaults(func=_watches_update)

    w_del = ws.add_parser("delete", help="Delete a watched Google Drive folder pair")
    w_del.add_argument("watch_id", help="Watch ID")
    w_del.add_argument("--yes", "-y", action="store_true", help="Skip delete confirmation prompt")
    w_del.set_defaults(func=_watches_delete)

    w_sync = ws.add_parser("sync", help="Poll a watched Drive input folder and queue jobs for new videos")
    w_sync.add_argument("watch_id", help="Watch ID")
    w_sync.add_argument(
        "--verify-remote-scopes",
        action="store_true",
        help="Verify granted scopes live against Google tokeninfo before polling",
    )
    w_sync.add_argument(
        "--license-basis",
        choices=LICENSE_BASIS_CHOICES,
        default="customer-owned",
        help="Rights basis attested for ingested videos",
    )
    w_sync.add_argument("--attested-by", help="Human or principal attesting rights")
    w_sync.add_argument(
        "--no-rights-attestation",
        action="store_true",
        help="Send rights_attested=false (rejected by the server with 422)",
    )
    w_sync.set_defaults(func=_watches_sync)

    # gdrive items ...
    items = gs.add_parser("items", help="Inspect Drive sync items and write finished jobs back to Drive")
    isub = items.add_subparsers(dest="gdrive_item_cmd", required=True)

    i_list = isub.add_parser("list", help="List Google Drive sync items")
    i_list.add_argument("--watch-id", help="Filter items by watch ID")
    i_list.set_defaults(func=_items_list)

    i_show = isub.add_parser("show", help="Show one Google Drive sync item")
    i_show.add_argument("item_id", help="Sync item ID")
    i_show.set_defaults(func=_items_show)

    i_wb = isub.add_parser("writeback", help="Upload a succeeded job's outputs into the watched Drive output folder")
    i_wb.add_argument("item_id", help="Sync item ID")
    i_wb.add_argument("--approve", action="store_true", help="Explicitly approve writing outputs to Google Drive")
    i_wb.add_argument("--yes", "-y", action="store_true", help="Non-interactive approval for Drive writeback")
    i_wb.add_argument("--no-captions", action="store_true", help="Skip uploading captions.srt alongside output.mp4")
    i_wb.add_argument("--include-manifest", action="store_true", help="Also upload a provenance manifest JSON file")
    i_wb.add_argument(
        "--verify-remote-scopes",
        action="store_true",
        help="Verify granted scopes live against Google tokeninfo before upload",
    )
    i_wb.set_defaults(func=_items_writeback)
