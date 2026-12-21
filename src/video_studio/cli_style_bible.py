"""`video-studio style-bible create | list | show | edit | use | delete`

Manage per-tenant, versioned style bible documents over the HTTP API (`/v1/style-bibles`).
Every command supports `--json` (one JSON document on stdout), never prompts when `--yes` or non-TTY,
and exits non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _err(exc: Exception | str) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)))


def _parse_scalar(raw: str) -> Any:
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _apply_dot_overrides(config: dict[str, Any], pairs: list[str]) -> dict[str, Any]:
    out = dict(config)
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"--set expects KEY=VALUE (dot paths like text_rules.narrator_max_words=6), got {item!r}")
        key_path, raw_val = item.split("=", 1)
        parts = [p for p in key_path.strip().split(".") if p]
        if not parts:
            raise ValueError(f"empty key in --set {item!r}")
        cursor = out
        for part in parts[:-1]:
            nxt = cursor.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[parts[-1]] = _parse_scalar(raw_val)
    return out


def _load_config(file_path: Path | None, notes: str | None, sets: list[str]) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if file_path is not None:
        raw = json.loads(file_path.expanduser().read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("style bible JSON file must contain a JSON object")
        cfg = raw
    if notes is not None:
        cfg["notes"] = notes
    if sets:
        cfg = _apply_dot_overrides(cfg, sets)
    return cfg


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        cfg = _load_config(args.file, args.notes, args.set or [])
    except (OSError, ValueError) as exc:
        return _err(str(exc))
    try:
        row = cli._client().create_style_bible(
            args.name,
            style_id=args.style,
            config=cfg,
            activate=args.activate,
        )
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(row)
        return 0
    active_tag = " [active]" if row.get("active") else ""
    cli._console().print(f"Created style bible [bold]{row['name']}[/] (v{row['version']}, id {row['id']}){active_tag}")
    return 0


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().style_bibles()
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("No style bibles yet. Create one with `video-studio style-bible create <name>`.")
        return 0
    table = Table(title="Style Bibles")
    for col in ("active", "name", "version", "style", "id"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            "*" if r.get("active") else "",
            str(r["name"]),
            f"v{r['version']}",
            str(r.get("style_id") or "-"),
            str(r["id"]),
        )
    cli._console().print(table)
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        if args.active or not args.bible_ref:
            row = client.active_style_bible()
        else:
            row = client.style_bible(args.bible_ref, version=args.version)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(row)
        return 0
    cfg = row.get("config") or {}
    active_tag = " [active]" if row.get("active") else ""
    cli._console().print(f"[bold]{row['name']}[/] (v{row['version']}, id {row['id']}){active_tag}")
    if row.get("style_id"):
        cli._console().print(f"Style: {row['style_id']}")
    for section in (
        "format",
        "look",
        "character_design",
        "text_rules",
        "pacing",
        "camera_rules",
        "sound_rules",
        "title_card",
        "game_feel",
    ):
        if section in cfg:
            cli._console().print(f"[bold]{section}[/]: {json.dumps(cfg[section], ensure_ascii=False)}")
    if cfg.get("notes"):
        cli._console().print(f"[bold]notes[/]: {cfg['notes']}")
    return 0


def _edit(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        cfg = _load_config(args.file, args.notes, args.set or [])
    except (OSError, ValueError) as exc:
        return _err(str(exc))
    if not cfg and args.name is None and args.style is None and not args.replace:
        return _err("provide at least one edit (--file, --set, --notes, --name, or --style)")
    try:
        row = cli._client().edit_style_bible(
            args.bible_ref,
            name=args.name,
            config=cfg,
            replace=args.replace,
            rewrite_for_style=args.style,
        )
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(f"Updated style bible [bold]{row['name']}[/] -> v{row['version']} (id {row['id']})")
    return 0


def _use(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        row = cli._client().use_style_bible(args.bible_ref)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(f"Active style bible set to [bold]{row['name']}[/] (v{row['version']}, id {row['id']})")
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if not args.yes and sys.stdin.isatty() and not args.json:
        answer = input(f"Delete style bible {args.bible_ref!r}? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("cancelled", file=sys.stderr)
            return 1
    try:
        row = cli._client().delete_style_bible(args.bible_ref)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(f"Deleted style bible [bold]{row['name']}[/] (id {row['id']})")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "style-bible", help="Per-tenant versioned style bibles (create, list, show, edit, use)")

    p = g.add_parser("create", help="Create a new versioned style bible")
    p.add_argument("name", help="unique name for this style bible")
    p.add_argument("--style", help="seed palette and look from a built-in animation style id")
    p.add_argument("--file", type=Path, help="JSON file with style bible rules")
    p.add_argument("--notes", help="extra direction notes")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="override a rule field (dot paths allowed)")
    p.add_argument("--activate", action="store_true", help="set this bible active immediately")
    p.add_argument("--yes", action="store_true", help="non-interactive mode")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="List this tenant's style bibles")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show a style bible (or the active one)")
    p.add_argument("bible_ref", nargs="?", help="style bible id or name (omit to show active)")
    p.add_argument("--active", action="store_true", help="show the currently active style bible")
    p.add_argument("--version", type=int, help="inspect a specific historical version number")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_show)

    p = g.add_parser("edit", help="Edit a style bible (bumps version and saves previous revision)")
    p.add_argument("bible_ref", help="style bible id or name")
    p.add_argument("--name", help="rename the style bible")
    p.add_argument("--style", help="adapt/rewrite the rules around a chosen built-in animation style")
    p.add_argument("--file", type=Path, help="JSON file with rule updates")
    p.add_argument("--replace", action="store_true", help="replace entire rule config instead of merging")
    p.add_argument("--notes", help="update direction notes")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="override a rule field (dot paths allowed)")
    p.add_argument("--yes", action="store_true", help="non-interactive mode")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_edit)

    p = g.add_parser("use", help="Activate a style bible for director and film runs")
    p.add_argument("bible_ref", help="style bible id or name")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_use)

    p = g.add_parser("delete", help="Delete a style bible")
    p.add_argument("bible_ref", help="style bible id or name")
    p.add_argument("--yes", action="store_true", help="skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_delete)
