"""`video-studio storyboard`: Storyboard / Production Timeline CLI over /v1/storyboards.

Subcommands:
  create     Create a storyboard from a JSON file (or `-` for stdin)
  draft      Draft a storyboard from a brief or script (zero paid calls; awaits approval)
  import     Import a 7-column Markdown or CSV production table into a storyboard
  list       List this tenant's storyboards
  show       Inspect one storyboard, its approval state, and scenes
  validate   Validate a stored storyboard ID or local JSON file (exits 7 if invalid)
  approve    Record human approval for the current storyboard revision
  compile    Compile an approved storyboard deterministically into RenderSpec v1
  render     Compile an approved storyboard and enqueue a RenderSpec v1 job
  export     Export a storyboard as 7-column Markdown, CSV, or JSON
  delete     Delete a storyboard
  schema     Fetch the published Draft 2020-12 JSON Schema (GET /v1/schemas/storyboard/1)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

EXIT_INVALID_SPEC = 7
MAX_LOCAL_BYTES = 1024 * 1024

CANVAS_PRESETS: dict[str, tuple[int, int]] = {
    "vertical": (1080, 1920),
    "landscape": (1920, 1080),
    "square": (1080, 1080),
}


def _read_text_input(path_arg: str) -> str:
    if path_arg == "-":
        raw = sys.stdin.buffer.read(MAX_LOCAL_BYTES + 1)
        if len(raw) > MAX_LOCAL_BYTES:
            raise ValueError(f"input on stdin exceeds {MAX_LOCAL_BYTES} bytes")
    else:
        path = Path(path_arg)
        if not path.is_file():
            raise FileNotFoundError(f"file not found: {path_arg}")
        if path.stat().st_size > MAX_LOCAL_BYTES:
            raise ValueError(f"file {path_arg} exceeds {MAX_LOCAL_BYTES} bytes")
        raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"input must be valid UTF-8: {exc}") from exc


def _read_json_input(path_arg: str) -> Any:
    text = _read_text_input(path_arg)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {path_arg}: {exc}") from exc


def _parse_canvas(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    low = raw.strip().lower()
    if low in CANVAS_PRESETS:
        return CANVAS_PRESETS[low]
    if "x" in low:
        parts = low.split("x", 1)
        return (int(parts[0]), int(parts[1]))
    raise ValueError(f"invalid canvas {raw!r}; use vertical, landscape, square, or WxH (e.g. 1080x1920)")


def _emit(data: Any, *, args: argparse.Namespace) -> None:
    from video_studio import cli, cli_output

    if cli_output.is_machine_output(args):
        cli_output.emit_json(data)
        return
    cli._console().print_json(json.dumps(data, ensure_ascii=False))


def _confirm_or_abort(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not cli_output.stdin_is_tty():
        return True
    ans = input(f"{prompt} [y/N]: ").strip().lower()
    return ans in ("y", "yes")


def _cmd_schema(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        schema = cli._client().storyboard_schema()
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    if args.out:
        dest = Path(args.out)
        if dest.is_symlink() or dest.is_dir():
            return cli_output.emit_error(ValueError(f"refusing to write to symlink or directory: {dest}"), args=args)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(schema, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if cli_output.is_machine_output(args):
            cli_output.emit_json({"schema_version": schema.get("schema_version", "1"), "path": str(dest)})
        else:
            cli._console().print(f"Wrote Storyboard v1 JSON Schema to [bold]{dest}[/]")
        return 0

    _emit(schema, args=args)
    return 0


def _cmd_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        spec = _read_json_input(args.spec)
        if not isinstance(spec, dict):
            raise ValueError("storyboard spec must be a JSON object")
        result = cli._client().storyboard_create(spec)
    except (FileNotFoundError, ValueError, ClientError) as exc:
        return cli_output.emit_error(exc, args=args)

    _emit(result, args=args)
    return 0


def _cmd_draft(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        script_val = args.script
        if args.script_file:
            script_val = _read_text_input(args.script_file)
        if not args.brief and not script_val:
            raise ValueError("provide --brief, --script, or --script-file")
        canvas = _parse_canvas(args.canvas)
        result = cli._client().storyboard_draft(
            title=args.title,
            brief=args.brief,
            script=script_val,
            canvas=canvas,
            fps=args.fps,
            target_duration_ms=args.duration_ms,
            speaker=args.speaker,
            caption_style=args.caption_style,
            music_bpm=args.music_bpm,
            duck_to_pct=args.duck_to_pct,
        )
    except (FileNotFoundError, ValueError, ClientError) as exc:
        return cli_output.emit_error(exc, args=args)

    _emit(result, args=args)
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        content = _read_text_input(args.file)
        fmt = args.import_format
        if fmt == "auto":
            fmt = "csv" if str(args.file).lower().endswith(".csv") else "md"
        canvas = _parse_canvas(args.canvas)
        result = cli._client().storyboard_import(
            content,
            fmt=fmt,
            title=args.title,
            canvas=canvas,
            fps=args.fps,
            dry_run=bool(args.dry_run),
        )
    except (FileNotFoundError, ValueError, ClientError) as exc:
        return cli_output.emit_error(exc, args=args)

    _emit(result, args=args)
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().storyboard_list(limit=args.limit)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit_table(
        rows,
        ("id", "title", "status", "rev", "approved", "scenes"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("title", "")),
            str(r.get("status", "")),
            str(r.get("revision", "")),
            "yes" if r.get("approved") else "no",
            str(len((r.get("storyboard") or {}).get("scenes") or [])),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        item = cli._client().storyboard_get(args.storyboard_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _render_human() -> None:
        from rich.table import Table

        console = cli._console()
        sb = item.get("storyboard") or {}
        t = Table(title=f"Storyboard {item.get('id', '')}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("title", str(item.get("title", "")))
        t.add_row("status", str(item.get("status", "")))
        t.add_row("revision", str(item.get("revision", "")))
        t.add_row("approved", "yes" if item.get("approved") else "no")
        t.add_row("content_hash", str(item.get("content_hash", "")))
        canvas = sb.get("canvas")
        if isinstance(canvas, list) and len(canvas) == 2:
            t.add_row("canvas", f"{canvas[0]}x{canvas[1]} @ {sb.get('fps', 30)}fps")
        if sb.get("target_duration_ms") is not None:
            t.add_row("target_duration", f"{sb['target_duration_ms'] / 1000:.2f}s")
        t.add_row("scenes", str(len(sb.get("scenes") or [])))
        if item.get("latest_render_job_id"):
            t.add_row("latest_render_job_id", str(item["latest_render_job_id"]))
        console.print(t)

    cli_output.emit(item, _render_human, args=args)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        if args.file:
            payload = _read_json_input(args.file)
            result = cli._client().storyboard_validate_payload(payload)
        elif args.storyboard_id:
            result = cli._client().storyboard_validate(args.storyboard_id)
        else:
            raise ValueError("provide either a storyboard_id or --file <spec.json>")
    except (FileNotFoundError, ValueError, ClientError) as exc:
        return cli_output.emit_error(exc, args=args)

    def _render_human() -> None:
        from rich.table import Table

        console = cli._console()
        if result.get("valid"):
            summary = result.get("summary") or {}
            console.print(
                f"[green]VALID[/] Storyboard v{result.get('schema_version', '1')} "
                f"({summary.get('scene_count', 0)} scenes, "
                f"{summary.get('target_duration_ms', 0) / 1000:.2f}s)"
            )
        else:
            t = Table(title="Storyboard Validation Errors")
            t.add_column("pointer", style="bold")
            t.add_column("code")
            t.add_column("message")
            for err in result.get("errors") or []:
                t.add_row(str(err.get("pointer", "")), str(err.get("code", "")), str(err.get("message", "")))
            console.print(t)

    cli_output.emit(result, _render_human, args=args)
    return 0 if result.get("valid") else EXIT_INVALID_SPEC


def _cmd_approve(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_or_abort(f"Approve storyboard {args.storyboard_id} for compile/render?", args):
        return cli_output.emit_error(ValueError("aborted"), args=args)

    try:
        result = cli._client().storyboard_approve(
            args.storyboard_id,
            notes=args.notes or "",
            content_hash=args.content_hash,
            approver=args.approver,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    _emit(result, args=args)
    return 0


def _cmd_compile(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        result = cli._client().storyboard_compile(
            args.storyboard_id,
            seed=args.seed,
            narration_mode=args.narration_mode,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    if args.out:
        dest = Path(args.out)
        if dest.is_symlink() or dest.is_dir():
            return cli_output.emit_error(ValueError(f"refusing to write to symlink or directory: {dest}"), args=args)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(result.get("render_spec") or {}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    _emit(result, args=args)
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_or_abort(f"Queue render job for approved storyboard {args.storyboard_id}?", args):
        return cli_output.emit_error(ValueError("aborted"), args=args)

    idem = getattr(args, "idempotency_key", None)
    try:
        result = cli._client().storyboard_render(
            args.storyboard_id,
            seed=args.seed,
            narration_mode=args.narration_mode,
            idempotency_key=idem,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    _emit(result, args=args)
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    fmt = args.export_format
    try:
        text = cli._client().storyboard_export(args.storyboard_id, fmt=fmt)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    if args.out:
        dest = Path(args.out)
        if dest.is_symlink() or dest.is_dir():
            return cli_output.emit_error(ValueError(f"refusing to write to symlink or directory: {dest}"), args=args)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        if cli_output.is_machine_output(args):
            cli_output.emit_json({"storyboard_id": args.storyboard_id, "format": fmt, "path": str(dest)})
        else:
            cli._console().print(f"Exported storyboard to [bold]{dest}[/] ({fmt})")
        return 0

    if cli_output.is_machine_output(args):
        if fmt == "json":
            cli_output.emit_json(json.loads(text))
        else:
            cli_output.emit_json({"storyboard_id": args.storyboard_id, "format": fmt, "content": text})
    else:
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    return 0


def _cmd_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_or_abort(f"Delete storyboard {args.storyboard_id}?", args):
        return cli_output.emit_error(ValueError("aborted"), args=args)

    try:
        cli._client().storyboard_delete(args.storyboard_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    _emit({"deleted": True, "id": args.storyboard_id}, args=args)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "storyboard",
        help="Storyboard / Production Timeline: plan, import/export tables, validate, approve, compile, render",
    )

    p = g.add_parser("create", help="Create a storyboard from a JSON spec file (or `-` for stdin)")
    p.add_argument("spec", help="Path to a Storyboard v1 JSON file, or `-` for stdin")
    p.set_defaults(func=_cmd_create)

    p = g.add_parser("draft", help="Draft a storyboard from a brief or script (draft tier, awaits approval)")
    p.add_argument("--title", required=True, help="Storyboard title")
    p.add_argument("--brief", help="Short production brief to split into scenes")
    p.add_argument("--script", help="Exact narration script (blank lines split scenes; [notes] steer visuals)")
    p.add_argument("--script-file", dest="script_file", help="Read script text from a file or `-`")
    p.add_argument("--canvas", default="vertical", help="Canvas preset (vertical|landscape|square) or WxH")
    p.add_argument("--fps", type=int, default=30, help="Frames per second (12..60)")
    p.add_argument("--duration-ms", dest="duration_ms", type=int, help="Target total duration in milliseconds")
    p.add_argument("--speaker", default="Narrator", help="Default speaker name")
    p.add_argument("--caption-style", dest="caption_style", default="bounce", help="Caption style id (default: bounce)")
    p.add_argument("--music-bpm", dest="music_bpm", type=float, default=116.0, help="Music bed BPM (default: 116)")
    p.add_argument("--duck-to-pct", dest="duck_to_pct", type=float, default=25.0, help="Duck music % under speech")
    p.set_defaults(func=_cmd_draft)

    p = g.add_parser("import", help="Import a 7-column Markdown or CSV production table into a storyboard")
    p.add_argument("file", help="Path to a Markdown (.md) or CSV (.csv) storyboard table, or `-` for stdin")
    p.add_argument(
        "-f",
        "--import-format",
        dest="import_format",
        choices=("auto", "md", "csv"),
        default="auto",
        help="Input table format (default: auto by extension)",
    )
    p.add_argument("--title", help="Optional title override")
    p.add_argument("--canvas", default="vertical", help="Canvas preset (vertical|landscape|square) or WxH")
    p.add_argument("--fps", type=int, default=30, help="Frames per second (12..60)")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="Parse and validate without saving")
    p.set_defaults(func=_cmd_import)

    p = g.add_parser("list", help="List saved storyboards for this tenant")
    p.add_argument("--limit", type=int, default=50, help="Maximum storyboards to return (1..100)")
    p.set_defaults(func=_cmd_list)

    p = g.add_parser("show", help="Show one storyboard, its approval state, and scenes")
    p.add_argument("storyboard_id", help="Storyboard UUID")
    p.set_defaults(func=_cmd_show)

    p = g.add_parser("validate", help="Validate a stored storyboard or local JSON file (exits 7 if invalid)")
    p.add_argument("storyboard_id", nargs="?", help="Stored storyboard UUID (omit when using --file)")
    p.add_argument("--file", help="Validate a local Storyboard JSON file (or `-` for stdin) statelessly")
    p.set_defaults(func=_cmd_validate)

    p = g.add_parser("approve", help="Approve the current storyboard revision so compile and render are unlocked")
    p.add_argument("storyboard_id", help="Storyboard UUID")
    p.add_argument("--hash", dest="content_hash", help="Expected content_hash (from `show`)")
    p.add_argument("--notes", default="", help="Optional approval notes")
    p.add_argument("--approver", help="Optional approver label")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_cmd_approve)

    p = g.add_parser("compile", help="Compile an approved storyboard deterministically into RenderSpec v1")
    p.add_argument("storyboard_id", help="Storyboard UUID (must be approved)")
    p.add_argument("--seed", type=int, default=0, help="Deterministic render seed")
    p.add_argument(
        "--narration-mode",
        dest="narration_mode",
        choices=("espeak", "tone", "silent"),
        default="espeak",
        help="Offline narration synthesis mode (default: espeak)",
    )
    p.add_argument("-o", "--out", help="Optional path to write the compiled RenderSpec v1 JSON")
    p.set_defaults(func=_cmd_compile)

    p = g.add_parser("render", help="Compile an approved storyboard and enqueue a RenderSpec v1 job")
    p.add_argument("storyboard_id", help="Storyboard UUID (must be approved)")
    p.add_argument("--seed", type=int, default=0, help="Deterministic render seed")
    p.add_argument(
        "--narration-mode",
        dest="narration_mode",
        choices=("espeak", "tone", "silent"),
        default="espeak",
        help="Offline narration synthesis mode (default: espeak)",
    )
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_cmd_render)

    p = g.add_parser("export", help="Export a storyboard as the 7-column Markdown table, CSV, or JSON")
    p.add_argument("storyboard_id", help="Storyboard UUID")
    p.add_argument(
        "-f",
        "--export-format",
        dest="export_format",
        choices=("md", "csv", "json"),
        default="md",
        help="Export format (default: md)",
    )
    p.add_argument("-o", "--out", help="Write exported output to a file instead of stdout")
    p.set_defaults(func=_cmd_export)

    p = g.add_parser("delete", help="Delete a storyboard")
    p.add_argument("storyboard_id", help="Storyboard UUID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_cmd_delete)

    p = g.add_parser("schema", help="Fetch the published Draft 2020-12 JSON Schema for Storyboard v1")
    p.add_argument("-o", "--out", help="Optional path to write the JSON Schema file")
    p.set_defaults(func=_cmd_schema)
