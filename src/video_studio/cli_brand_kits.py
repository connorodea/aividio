"""`video-studio brand-kits`: manage tenant brand kits (logo watermark, colors, fonts, intro/outro).

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document
on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with semantic non-zero codes on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

WATERMARK_POSITIONS: tuple[str, ...] = ("top-left", "top-right", "bottom-left", "bottom-right", "top-center")


def _build_colors(args: argparse.Namespace) -> dict[str, Any] | None:
    colors: dict[str, Any] = {}
    if getattr(args, "primary_color", None) is not None:
        colors["primary_text_color"] = args.primary_color
    if getattr(args, "stroke_color", None) is not None:
        colors["stroke_color"] = args.stroke_color
    if getattr(args, "no_box", False):
        colors["box_color"] = None
    elif getattr(args, "box_color", None) is not None:
        colors["box_color"] = args.box_color
    if getattr(args, "highlight_color", None) is not None:
        colors["highlight_color"] = args.highlight_color
    if getattr(args, "font_size", None) is not None:
        colors["font_size"] = args.font_size
    if getattr(args, "stroke_width", None) is not None:
        colors["stroke_width"] = args.stroke_width
    if getattr(args, "y_ratio", None) is not None:
        colors["y_ratio"] = args.y_ratio
    return colors or None


def _require_file(raw: str, label: str) -> Path:
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    return path


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _emit_kit(kit: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Brand Kit {kit['name']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("id", str(kit["id"]))
        t.add_row("name", str(kit["name"]))
        t.add_row("slug", str(kit.get("slug") or ""))
        t.add_row("is_default", "yes" if kit.get("is_default") else "no")
        colors = kit.get("colors") or {}
        t.add_row(
            "colors",
            f"text={colors.get('primary_text_color')} stroke={colors.get('stroke_color')} "
            f"box={colors.get('box_color')} highlight={colors.get('highlight_color')}",
        )
        logo = kit.get("logo")
        t.add_row(
            "logo",
            f"{logo['position']} opacity={logo['opacity']} ({logo['width']}x{logo['height']})" if logo else "—",
        )
        font = kit.get("font")
        t.add_row("font", f"{font['family']} (.{font['format']})" if font else "—")
        intro = kit.get("intro_clip")
        t.add_row("intro_clip", f"{intro['duration_ms']}ms ({intro['width']}x{intro['height']})" if intro else "—")
        outro = kit.get("outro_clip")
        t.add_row("outro_clip", f"{outro['duration_ms']}ms ({outro['width']}x{outro['height']})" if outro else "—")
        cli._console().print(t)

    cli_output.emit(kit, _human, args=args, quiet_value=str(kit["id"]))


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().brand_kits()
    cli_output.emit_table(
        rows,
        ("id", "name", "default", "logo", "font", "intro", "outro"),
        lambda r: (
            str(r["id"]),
            str(r["name"]),
            "yes" if r.get("is_default") else "",
            str((r.get("logo") or {}).get("position") or "—"),
            str((r.get("font") or {}).get("family") or "—"),
            f"{r['intro_clip']['duration_ms']}ms" if r.get("intro_clip") else "—",
            f"{r['outro_clip']['duration_ms']}ms" if r.get("outro_clip") else "—",
        ),
        title="Brand Kits",
        empty_message="No brand kits configured.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    c = cli._client()
    kit = c.default_brand_kit() if args.kit_id == "default" else c.brand_kit(args.kit_id)
    _emit_kit(kit, args)
    return cli_output.EXIT_OK


def _default(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    kit = cli._client().default_brand_kit()
    _emit_kit(kit, args)
    return cli_output.EXIT_OK


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        logo_path = _require_file(args.logo, "logo") if args.logo else None
        font_path = _require_file(args.font, "font") if args.font else None
        intro_path = _require_file(args.intro, "intro") if args.intro else None
        outro_path = _require_file(args.outro, "outro") if args.outro else None
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")

    c = cli._client()
    kit = c.create_brand_kit(
        args.name,
        slug=args.slug,
        is_default=args.is_default,
        colors=_build_colors(args),
    )
    kit_id = str(kit["id"])
    if logo_path is not None:
        kit = c.upload_brand_kit_logo(
            kit_id,
            logo_path,
            position=args.logo_position,
            opacity=args.logo_opacity,
            scale_width_ratio=args.logo_scale,
            margin_px=args.logo_margin,
        )
    if font_path is not None:
        kit = c.upload_brand_kit_font(kit_id, font_path)
    if intro_path is not None:
        kit = c.upload_brand_kit_intro(kit_id, intro_path)
    if outro_path is not None:
        kit = c.upload_brand_kit_outro(kit_id, outro_path)

    _emit_kit(kit, args, title=f"Created Brand Kit {kit['name']}")
    return cli_output.EXIT_OK


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    colors = _build_colors(args)
    if (
        args.name is None
        and args.slug is None
        and args.is_default is None
        and colors is None
        and args.logo_position is None
        and args.logo_opacity is None
        and args.logo_scale is None
        and args.logo_margin is None
        and not args.clear_logo
        and not args.clear_font
        and not args.clear_intro
        and not args.clear_outro
    ):
        return cli_output.emit_error(
            ValueError(
                "specify at least one field to update "
                "(--name, --slug, --default/--no-default, color, logo, or --clear-*)"
            ),
            args=args,
            code="usage_error",
        )
    kit = cli._client().update_brand_kit(
        args.kit_id,
        name=args.name,
        slug=args.slug,
        is_default=args.is_default,
        colors=colors,
        logo_position=args.logo_position,
        logo_opacity=args.logo_opacity,
        logo_scale_width_ratio=args.logo_scale,
        logo_margin_px=args.logo_margin,
        clear_logo=args.clear_logo,
        clear_font=args.clear_font,
        clear_intro=args.clear_intro,
        clear_outro=args.clear_outro,
    )
    _emit_kit(kit, args, title=f"Updated Brand Kit {kit['name']}")
    return cli_output.EXIT_OK


def _set_logo(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        path = _require_file(args.file, "logo")
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")
    kit = cli._client().upload_brand_kit_logo(
        args.kit_id,
        path,
        position=args.position,
        opacity=args.opacity,
        scale_width_ratio=args.scale,
        margin_px=args.margin,
    )
    _emit_kit(kit, args, title=f"Updated Logo for {kit['name']}")
    return cli_output.EXIT_OK


def _set_font(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        path = _require_file(args.file, "font")
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")
    kit = cli._client().upload_brand_kit_font(args.kit_id, path)
    _emit_kit(kit, args, title=f"Updated Font for {kit['name']}")
    return cli_output.EXIT_OK


def _set_intro(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        path = _require_file(args.file, "intro")
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")
    kit = cli._client().upload_brand_kit_intro(args.kit_id, path)
    _emit_kit(kit, args, title=f"Updated Intro for {kit['name']}")
    return cli_output.EXIT_OK


def _set_outro(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        path = _require_file(args.file, "outro")
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")
    kit = cli._client().upload_brand_kit_outro(args.kit_id, path)
    _emit_kit(kit, args, title=f"Updated Outro for {kit['name']}")
    return cli_output.EXIT_OK


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete brand kit {args.kit_id}?", args):
        return cli_output.EXIT_USAGE
    out = cli._client().delete_brand_kit(args.kit_id)
    cli_output.emit(
        out,
        lambda: cli_output.emit_success(f"Deleted brand kit {out['deleted']}", args=args),
        args=args,
        quiet_value=str(out["deleted"]),
    )
    return cli_output.EXIT_OK


def _add_color_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--primary-color", help="primary caption text hex color, e.g. #00F5D4")
    parser.add_argument("--stroke-color", help="caption stroke hex color, e.g. #050816")
    parser.add_argument("--box-color", help="caption background box hex color (#RRGGBB or #RRGGBBAA)")
    parser.add_argument("--no-box", action="store_true", help="disable caption background box (sets box_color=null)")
    parser.add_argument("--highlight-color", help="caption highlight hex color, e.g. #FFE14D")
    parser.add_argument("--font-size", type=int, help="caption font size in pixels (16..200)")
    parser.add_argument("--stroke-width", type=int, help="caption stroke width in pixels (0..20)")
    parser.add_argument("--y-ratio", type=float, help="vertical caption placement ratio (0.0..1.0)")


def register(sub: argparse._SubParsersAction) -> None:
    root = sub.add_parser(
        "brand-kits",
        help="Manage tenant brand kits: logo watermarks, caption colors/fonts, and intro/outro clips",
        description="Manage tenant brand kits (logo watermark, caption colors & custom font, intro/outro clips).",
    )
    bk_sub = root.add_subparsers(dest="brand_kits_cmd", required=True)

    p_list = bk_sub.add_parser("list", help="List this tenant's brand kits (default first)")
    p_list.set_defaults(func=_list)

    p_default = bk_sub.add_parser("default", help="Show this tenant's default brand kit")
    p_default.set_defaults(func=_default)

    p_show = bk_sub.add_parser("show", help="Show one brand kit by id (or 'default')")
    p_show.add_argument("kit_id", help="brand kit UUID, or 'default'")
    p_show.set_defaults(func=_show)

    p_create = bk_sub.add_parser("create", help="Create a brand kit (and optionally upload logo/font/intro/outro)")
    p_create.add_argument("name", help="display name for the brand kit")
    p_create.add_argument("--slug", help="optional URL-safe slug")
    p_create.add_argument("--default", dest="is_default", action="store_true", help="mark as this tenant's default kit")
    _add_color_flags(p_create)
    p_create.add_argument("--logo", help="optional local PNG/WebP/JPEG logo file to upload")
    p_create.add_argument(
        "--logo-position",
        choices=WATERMARK_POSITIONS,
        default="top-right",
        help="watermark corner/position when --logo is given",
    )
    p_create.add_argument("--logo-opacity", type=float, default=0.85, help="watermark opacity (0.05..1.0)")
    p_create.add_argument("--logo-scale", type=float, default=0.18, help="watermark width ratio (0.05..0.40)")
    p_create.add_argument("--logo-margin", type=int, default=48, help="watermark margin in pixels (0..240)")
    p_create.add_argument("--font", help="optional local .ttf/.otf caption font file to upload")
    p_create.add_argument("--intro", help="optional local intro video clip (0.5s..15s) to upload")
    p_create.add_argument("--outro", help="optional local outro video clip (0.5s..15s) to upload")
    p_create.set_defaults(func=_create)

    p_upd = bk_sub.add_parser(
        "update", help="Update brand kit metadata, caption colors, logo placement, or clear assets"
    )
    p_upd.add_argument("kit_id", help="brand kit UUID")
    p_upd.add_argument("--name", help="new brand kit name")
    p_upd.add_argument("--slug", help="new slug")
    p_upd.add_argument(
        "--default",
        dest="is_default",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="set or unset this kit as the tenant default",
    )
    _add_color_flags(p_upd)
    p_upd.add_argument("--logo-position", choices=WATERMARK_POSITIONS, help="update stored logo position")
    p_upd.add_argument("--logo-opacity", type=float, help="update stored logo opacity (0.05..1.0)")
    p_upd.add_argument("--logo-scale", type=float, help="update stored logo width ratio (0.05..0.40)")
    p_upd.add_argument("--logo-margin", type=int, help="update stored logo margin in pixels (0..240)")
    p_upd.add_argument("--clear-logo", action="store_true", help="remove stored logo watermark")
    p_upd.add_argument("--clear-font", action="store_true", help="remove stored custom font")
    p_upd.add_argument("--clear-intro", action="store_true", help="remove stored intro clip")
    p_upd.add_argument("--clear-outro", action="store_true", help="remove stored outro clip")
    p_upd.set_defaults(func=_update)

    p_logo = bk_sub.add_parser("set-logo", help="Upload or replace a brand kit's RGBA logo watermark")
    p_logo.add_argument("kit_id", help="brand kit UUID")
    p_logo.add_argument("file", help="local PNG, WebP, or JPEG logo file")
    p_logo.add_argument("--position", choices=WATERMARK_POSITIONS, default="top-right", help="watermark position")
    p_logo.add_argument("--opacity", type=float, default=0.85, help="watermark opacity (0.05..1.0)")
    p_logo.add_argument("--scale", type=float, default=0.18, help="watermark width ratio (0.05..0.40)")
    p_logo.add_argument("--margin", type=int, default=48, help="watermark margin in pixels (0..240)")
    p_logo.set_defaults(func=_set_logo)

    p_font = bk_sub.add_parser("set-font", help="Upload or replace a brand kit's custom TTF/OTF caption font")
    p_font.add_argument("kit_id", help="brand kit UUID")
    p_font.add_argument("file", help="local .ttf or .otf font file")
    p_font.set_defaults(func=_set_font)

    p_intro = bk_sub.add_parser("set-intro", help="Upload or replace a brand kit's intro bumper video clip")
    p_intro.add_argument("kit_id", help="brand kit UUID")
    p_intro.add_argument("file", help="local MP4/MOV/WebM/MKV intro clip (0.5s..15s)")
    p_intro.set_defaults(func=_set_intro)

    p_outro = bk_sub.add_parser("set-outro", help="Upload or replace a brand kit's outro bumper video clip")
    p_outro.add_argument("kit_id", help="brand kit UUID")
    p_outro.add_argument("file", help="local MP4/MOV/WebM/MKV outro clip (0.5s..15s)")
    p_outro.set_defaults(func=_set_outro)

    p_del = bk_sub.add_parser("delete", help="Delete a brand kit and its stored assets")
    p_del.add_argument("kit_id", help="brand kit UUID")
    p_del.add_argument("--yes", "-y", action="store_true", help="skip interactive confirmation")
    p_del.set_defaults(func=_delete)
