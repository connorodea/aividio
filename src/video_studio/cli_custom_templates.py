"""`video-studio custom-templates` and `video-studio presets save-from-job` CLI (VS-08-008).

Custom templates group (calls /v1/templates* over HTTP via Client):
  list     List built-in and tenant custom templates with preview metadata
  show     Show one built-in or custom template
  create   Create a tenant-owned custom template and generate its preview frame
  update   Update a tenant-owned custom template and regenerate its preview frame
  delete   Delete a tenant-owned custom template (never prompts on --yes/--json/--no-input/non-TTY)
  preview  Download a template's PNG preview frame

Presets subcommand (calls POST /v1/jobs/{job_id}/preset):
  presets save-from-job JOB_ID NAME   Save a job's creative settings as a named preset
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from video_studio.cli_core_extra import _add_preset_config_args, _build_preset_config, _confirm_action, _load_json_arg


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _err(msg: str, code: int = 2) -> int:
    print(msg, file=sys.stderr)
    return code


def _is_json(args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    return bool(getattr(args, "json", False) or cli_output.is_json(args))


def _build_template_payload(args: argparse.Namespace, *, is_create: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if getattr(args, "spec", None) is not None:
        loaded = _load_json_arg(args.spec, "--spec")
        if not isinstance(loaded, dict):
            raise ValueError("--spec must be a JSON object")
        payload.update(loaded)

    if is_create:
        payload["id"] = args.template_id
    for attr, key in (
        ("name", "name"),
        ("description", "description"),
        ("words_per_caption", "words_per_caption"),
        ("wpm", "tts_words_per_minute"),
        ("tail_ms", "tail_ms"),
        ("transition", "transition"),
        ("voice", "voice"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            payload[key] = val

    if getattr(args, "motion", None):
        payload["motion_pattern"] = [m.strip() for m in str(args.motion).split(",") if m.strip()]

    caption_style = dict(payload.get("caption_style") or {})
    caption_changed = False
    for attr, key in (
        ("font_size", "font_size"),
        ("text_color", "text_color"),
        ("stroke_color", "stroke_color"),
        ("stroke_width", "stroke_width"),
        ("box_color", "box_color"),
        ("y_ratio", "y_ratio"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            caption_style[key] = val
            caption_changed = True
    if getattr(args, "no_box", False):
        caption_style["box_color"] = None
        caption_changed = True
    if caption_changed:
        payload["caption_style"] = caption_style

    if getattr(args, "effects_spec", None) is not None:
        loaded_fx = _load_json_arg(args.effects_spec, "--effects-spec")
        if not isinstance(loaded_fx, dict):
            raise ValueError("--effects-spec must be a JSON object")
        payload["effects"] = loaded_fx

    return payload


def _custom_templates_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().templates()
    origin = getattr(args, "origin", None)
    if origin:
        rows = [r for r in rows if r.get("origin") == origin]
    if _is_json(args):
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("no templates found")
        return 0
    t = Table(title="Templates")
    for col in ("id", "origin", "name", "voice", "preview"):
        t.add_column(col, overflow="fold")
    for row in rows:
        dims = row.get("preview_dimensions") or []
        dim_str = f"{dims[0]}x{dims[1]}" if len(dims) == 2 else ""
        t.add_row(
            str(row.get("id") or ""),
            str(row.get("origin") or "builtin"),
            str(row.get("name") or ""),
            str(row.get("voice") or ""),
            dim_str or str(row.get("preview_url") or ""),
        )
    console.print(t)
    return 0


def _custom_templates_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    row = cli._client().template(args.template_id)
    if _is_json(args):
        _emit_json(row)
        return 0
    console = cli._console()
    t = Table(title=f"Template {row['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value", overflow="fold")
    for key in (
        "id",
        "origin",
        "name",
        "description",
        "voice",
        "transition",
        "motion_pattern",
        "words_per_caption",
        "tts_words_per_minute",
        "tail_ms",
        "preview_url",
        "preview_sha256",
        "preview_dimensions",
    ):
        if key in row and row[key] is not None:
            t.add_row(key, json.dumps(row[key]) if isinstance(row[key], (list, dict)) else str(row[key]))
    if "caption_style" in row:
        t.add_row("caption_style", json.dumps(row["caption_style"], indent=2))
    console.print(t)
    return 0


def _custom_templates_create(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        payload = _build_template_payload(args, is_create=True)
    except ValueError as exc:
        return _err(str(exc), 2)
    if not payload.get("name") or not payload.get("description"):
        return _err("create requires --name and --description (or pass them inside --spec)", 2)
    row = cli._client().create_template(payload)
    if _is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(
        f"created custom template [magenta]{row['id']}[/] ({row['name']}) preview={row.get('preview_url', '')}"
    )
    return 0


def _custom_templates_update(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        payload = _build_template_payload(args, is_create=False)
    except ValueError as exc:
        return _err(str(exc), 2)
    if not payload:
        return _err("nothing to update: pass --spec or at least one template field flag", 2)
    row = cli._client().update_template(args.template_id, payload)
    if _is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(f"updated custom template [magenta]{row['id']}[/] ({row['name']})")
    return 0


def _custom_templates_delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    question = f"Delete custom template {args.template_id}? Existing jobs keep their snapshot."
    skip_prompt = bool(getattr(args, "yes", False) or _is_json(args))
    if not _confirm_action(console, question, yes=skip_prompt, no_input=bool(getattr(args, "no_input", False))):
        return 1
    row = cli._client().delete_template(args.template_id)
    if _is_json(args):
        _emit_json(row)
        return 0
    console.print(f"deleted custom template {row['id']} ({row.get('name', '')})")
    return 0


def _custom_templates_preview(args: argparse.Namespace) -> int:
    from video_studio import cli

    out_arg = getattr(args, "out", None)
    dest = Path(out_arg) if out_arg else Path(f"template-{args.template_id}.png")
    saved = cli._client().template_preview(args.template_id, dest)
    payload = {"template_id": args.template_id, "path": str(saved), "size_bytes": saved.stat().st_size}
    if _is_json(args):
        _emit_json(payload)
        return 0
    cli._console().print(f"saved preview for [magenta]{args.template_id}[/] to {saved}")
    return 0


def _presets_save_from_job(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        overrides = _build_preset_config(args)
    except ValueError as exc:
        return _err(str(exc), 2)
    if getattr(args, "overrides", None) is not None:
        try:
            extra = _load_json_arg(args.overrides, "--overrides")
        except ValueError as exc:
            return _err(str(exc), 2)
        if not isinstance(extra, dict):
            return _err("--overrides must be a JSON object", 2)
        overrides = {**extra, **(overrides or {})}
    row = cli._client().save_preset_from_job(args.job_id, args.name, overrides=overrides)
    if _is_json(args):
        _emit_json(row)
        return 0
    cli._console().print(f"saved preset [magenta]{row['id']}[/] ({row['name']}) from job {args.job_id}")
    return 0


def _add_template_field_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--spec", help="JSON object or @FILE with custom template fields")
    p.add_argument("--name", help="display name (1-64 chars)")
    p.add_argument("--description", help="short description (1-280 chars)")
    p.add_argument("--font-size", type=int, help="caption font size in px")
    p.add_argument("--text-color", help="caption text hex color (e.g. #FFD166)")
    p.add_argument("--stroke-color", help="caption outline hex color (e.g. #000000)")
    p.add_argument("--stroke-width", type=int, help="caption outline width in px")
    p.add_argument("--box-color", help="caption box hex/hexa color (e.g. #1D1E4EE0)")
    p.add_argument("--no-box", action="store_true", help="disable caption background box")
    p.add_argument("--y-ratio", type=float, help="vertical caption center ratio (0.1-0.95)")
    p.add_argument("--motion", help="comma-separated motion pattern (e.g. zoom_in,zoom_out)")
    p.add_argument("--words-per-caption", type=int, help="words per caption cue (2-6)")
    p.add_argument("--wpm", type=int, help="narration pacing words per minute (130-200)")
    p.add_argument("--tail-ms", type=int, help="closing hold per caption in ms (300-1500)")
    p.add_argument("--transition", help="plain xfade transition name (e.g. fade, wipeleft)")
    p.add_argument("--voice", help="default Kokoro voice id (e.g. af_heart)")
    p.add_argument("--effects-spec", help="JSON object or @FILE with EffectsSpec")


def register(sub: argparse._SubParsersAction) -> None:
    """Register `custom-templates` group and `presets save-from-job` subcommand."""
    from video_studio import cli

    g_tpl = cli.subcommands(
        sub,
        "custom-templates",
        help="Built-in and tenant custom templates with preview frames: list, show, create, update, delete, preview",
    )

    p = g_tpl.add_parser("list", help="List built-in and tenant custom templates with preview metadata")
    p.add_argument("--origin", choices=("builtin", "tenant"), help="filter by template origin")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_custom_templates_list)

    p = g_tpl.add_parser("show", help="Show one built-in or tenant custom template")
    p.add_argument("template_id", help="template slug id")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_custom_templates_show)

    p = g_tpl.add_parser("create", help="Create a tenant-owned custom template and generate its preview frame")
    p.add_argument("template_id", help="lowercase hyphenated slug id (must not collide with built-ins)")
    _add_template_field_args(p)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_custom_templates_create)

    p = g_tpl.add_parser("update", help="Update a tenant-owned custom template and regenerate its preview frame")
    p.add_argument("template_id", help="tenant custom template slug id")
    _add_template_field_args(p)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_custom_templates_update)

    p = g_tpl.add_parser("delete", help="Delete a tenant-owned custom template")
    p.add_argument("template_id", help="tenant custom template slug id")
    p.add_argument("--yes", "-y", action="store_true", help="delete without prompting")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_custom_templates_delete)

    p = g_tpl.add_parser("preview", help="Download a template's PNG preview frame")
    p.add_argument("template_id", help="built-in or tenant custom template slug id")
    p.add_argument("--out", metavar="PATH", help="output PNG path (default: template-<id>.png)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_custom_templates_preview)

    g_presets = cli.subcommands(
        sub, "presets", help="Saved presets and brand kits: list, create, show, update, delete, save-from-job"
    )
    p = g_presets.add_parser("save-from-job", help="Save an existing job's settings as a named preset")
    p.add_argument("job_id", help="source video job UUID")
    p.add_argument("name", help="unique preset name")
    p.add_argument("--overrides", help="JSON object or @FILE with field overrides")
    _add_preset_config_args(p)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")
    p.set_defaults(func=_presets_save_from_job)
