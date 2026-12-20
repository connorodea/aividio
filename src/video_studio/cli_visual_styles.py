"""`video-studio visual-styles`: manage per-job visual style presets and fal.ai quality tiers (VS-08-012).

video-studio visual-styles list [--origin builtin|tenant] [--json]
video-studio visual-styles tiers [--json]
video-studio visual-styles show <ID_OR_SLUG> [--json]
video-studio visual-styles create <SLUG> --name NAME --prompt-suffix TEXT [--description ...]
                                  [--negative-prompt ...] [--default-quality-tier standard|high|ultra] [--json]
video-studio visual-styles update <ID_OR_SLUG> [--name ...] [--description ...] [--prompt-suffix ...]
                                  [--negative-prompt ... | --clear-negative-prompt]
                                  [--default-quality-tier ... | --clear-default-quality-tier] [--json]
video-studio visual-styles delete <ID_OR_SLUG> [--yes] [--json]
"""

from __future__ import annotations

import argparse
from typing import Any

QUALITY_TIER_CHOICES = ("standard", "high", "ultra")


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    catalog = cli._client().visual_styles(origin=args.origin)

    def _render_human() -> None:
        console = cli._console()
        styles = Table(title="Visual styles")
        for col in ("slug", "origin", "name", "default tier", "prompt suffix"):
            styles.add_column(col, overflow="fold")
        for row in catalog.get("styles") or []:
            styles.add_row(
                str(row.get("slug") or ""),
                str(row.get("origin") or ""),
                str(row.get("name") or ""),
                str(row.get("default_quality_tier") or "-"),
                str(row.get("prompt_suffix") or ""),
            )
        console.print(styles)

        tiers = Table(title=f"fal.ai quality tiers (per-job cap: ${catalog.get('fal_max_usd_per_job', 0):.2f})")
        for col in ("tier", "image model", "video model", "max/job", "plan"):
            tiers.add_column(col, overflow="fold")
        for t in catalog.get("tiers") or []:
            mark = " (default)" if t.get("id") == catalog.get("default_quality_tier") else ""
            tiers.add_row(
                f"{t.get('id', '')}{mark}",
                str(t.get("image_model") or ""),
                str(t.get("video_model") or ""),
                f"${float(t.get('max_usd_per_job') or 0):.2f}",
                "allowed" if t.get("allowed_on_plan") else "upgrade",
            )
        console.print(tiers)

    cli_output.emit(catalog, _render_human, args=args)
    return 0


def _tiers(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    catalog = cli._client().visual_styles()
    tiers = catalog.get("tiers") or []
    cli_output.emit_table(
        tiers,
        ("tier", "name", "image model", "video model", "max/job", "allowed"),
        lambda t: (
            str(t.get("id") or ""),
            str(t.get("name") or ""),
            str(t.get("image_model") or ""),
            str(t.get("video_model") or ""),
            f"${float(t.get('max_usd_per_job') or 0):.2f}",
            "yes" if t.get("allowed_on_plan") else "no",
        ),
        id_key="id",
        title="fal.ai quality tiers",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().visual_style(args.style_id)

    def _render_human() -> None:
        t = Table(title=f"Visual style {row['slug']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value", overflow="fold")
        for key in (
            "id",
            "slug",
            "origin",
            "name",
            "description",
            "prompt_suffix",
            "negative_prompt",
            "default_quality_tier",
            "created_at",
            "updated_at",
        ):
            val = row.get(key)
            if val is not None and val != "":
                t.add_row(key, str(val))
        cli._console().print(t)

    cli_output.emit(row, _render_human, args=args, quiet_value=str(row.get("id") or row.get("slug") or ""))
    return 0


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    row = cli._client().create_visual_style(
        slug=args.slug,
        name=args.name,
        prompt_suffix=args.prompt_suffix,
        description=args.description,
        negative_prompt=args.negative_prompt,
        default_quality_tier=args.default_quality_tier,
    )
    cli_output.emit(
        row,
        lambda: cli._console().print(f"✓ created visual style [bold]{row['slug']}[/] ([magenta]{row['id']}[/])"),
        args=args,
        quiet_value=str(row["id"]),
    )
    return 0


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    fields: dict[str, Any] = {}
    if args.name is not None:
        fields["name"] = args.name
    if args.description is not None:
        fields["description"] = args.description
    if args.prompt_suffix is not None:
        fields["prompt_suffix"] = args.prompt_suffix
    if args.clear_negative_prompt:
        fields["negative_prompt"] = None
    elif args.negative_prompt is not None:
        fields["negative_prompt"] = args.negative_prompt
    if args.clear_default_quality_tier:
        fields["default_quality_tier"] = None
    elif args.default_quality_tier is not None:
        fields["default_quality_tier"] = args.default_quality_tier

    if not fields:
        return cli_output.emit_error(
            ValueError(
                "nothing to update: pass --name, --description, --prompt-suffix, "
                "--negative-prompt, or --default-quality-tier"
            ),
            args=args,
            code="usage_error",
        )
    row = cli._client().update_visual_style(args.style_id, **fields)
    cli_output.emit(
        row,
        lambda: cli._console().print(f"✓ updated visual style [bold]{row['slug']}[/] ([magenta]{row['id']}[/])"),
        args=args,
        quiet_value=str(row["id"]),
    )
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    question = f"Delete visual style {args.style_id}? Existing jobs keep their copied style prompt."
    if not cli.confirm_delete(console, question, args.yes):
        return 1
    row = cli._client().delete_visual_style(args.style_id)
    cli_output.emit(
        row,
        lambda: console.print(f"✓ deleted visual style [bold]{row['slug']}[/] ({row['id']})"),
        args=args,
        quiet_value=str(row["id"]),
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "visual-styles",
        help="Per-job visual style presets and fal.ai model quality tiers: list, tiers, show, create, update, delete",
    )
    p.set_defaults(func=_list, origin=None)
    ss = p.add_subparsers(dest="visual_styles_cmd", metavar="COMMAND")

    p_list = ss.add_parser("list", help="List built-in and custom visual styles plus fal.ai quality tiers")
    p_list.add_argument("--origin", choices=("builtin", "tenant"), help="filter styles by origin")
    p_list.set_defaults(func=_list)

    p_tiers = ss.add_parser("tiers", help="List fal.ai quality tiers, mapped models, per-job caps, and plan access")
    p_tiers.set_defaults(func=_tiers)

    p_show = ss.add_parser("show", help="Inspect one built-in or tenant custom visual style by slug or UUID")
    p_show.add_argument("style_id", metavar="ID_OR_SLUG")
    p_show.set_defaults(func=_show)

    p_create = ss.add_parser("create", help="Create a tenant-owned custom visual style preset for fal.ai")
    p_create.add_argument("slug", help="unique lowercase slug, e.g. studio-noir")
    p_create.add_argument("--name", required=True, help="display name")
    p_create.add_argument("--prompt-suffix", required=True, help="prompt style directives appended for fal.ai")
    p_create.add_argument("--description", default="", help="short description")
    p_create.add_argument("--negative-prompt", help="optional negative prompt tokens")
    p_create.add_argument(
        "--default-quality-tier",
        choices=QUALITY_TIER_CHOICES,
        help="optional default fal.ai quality tier when using this style",
    )
    p_create.set_defaults(func=_create)

    p_update = ss.add_parser("update", help="Update a tenant-owned custom visual style preset")
    p_update.add_argument("style_id", metavar="ID_OR_SLUG")
    p_update.add_argument("--name", help="new display name")
    p_update.add_argument("--description", help="new description")
    p_update.add_argument("--prompt-suffix", help="new prompt directives")
    neg = p_update.add_mutually_exclusive_group()
    neg.add_argument("--negative-prompt", help="new negative prompt tokens")
    neg.add_argument("--clear-negative-prompt", action="store_true", help="remove negative prompt")
    tier = p_update.add_mutually_exclusive_group()
    tier.add_argument("--default-quality-tier", choices=QUALITY_TIER_CHOICES, help="new default quality tier")
    tier.add_argument("--clear-default-quality-tier", action="store_true", help="remove default quality tier")
    p_update.set_defaults(func=_update)

    p_delete = ss.add_parser("delete", help="Delete a tenant-owned custom visual style preset")
    p_delete.add_argument("style_id", metavar="ID_OR_SLUG")
    p_delete.add_argument("--yes", action="store_true", help="delete without prompting")
    p_delete.set_defaults(func=_delete)
