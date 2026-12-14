"""`video-studio public-tools`: free public search-traffic tools and tenant artifact promotion (VS-09-005).

Calls the live HTTP API via `Client` (`/v1/public-tools/*`), supports `--json` (one valid JSON
document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY
is active, and exits with semantic non-zero codes on error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

PLATFORMS: tuple[str, ...] = ("tiktok", "youtube_shorts", "instagram_reels")
HOOK_ANGLES: tuple[str, ...] = (
    "curiosity_gap",
    "contrarian",
    "quantified_proof",
    "mistake_warning",
    "story_open",
)
TOOL_KINDS: tuple[str, ...] = ("script", "hooks", "safe_zone", "subtitles")
SUBTITLE_FORMATS: tuple[str, ...] = ("srt", "vtt")


def _public_client():
    """Return an HTTP Client; falls back to an unauthenticated client when only URL is set."""
    from video_studio import cli, cli_output
    from video_studio.client import Client, ClientConfig, ClientError

    try:
        return cli._client()
    except ClientError as exc:
        if exc.code != "not_logged_in":
            raise
        ctx = cli_output.current_context()
        url = ctx.url or os.environ.get("VS_API_URL")
        if not url:
            raise
        return Client(ClientConfig(url.rstrip("/"), ""), timeout=ctx.timeout)


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _parse_box_spec(raw: str) -> dict[str, Any]:
    parts = [p.strip() for p in raw.split(":")]
    if len(parts) == 4:
        label = "overlay"
        coords = parts
    elif len(parts) == 5:
        label = parts[0] or "overlay"
        coords = parts[1:]
    else:
        raise ValueError(f"invalid --box {raw!r}; expected 'label:x:y:width:height' or 'x:y:width:height'")
    try:
        x, y, width, height = (int(v) for v in coords)
    except ValueError as exc:
        raise ValueError(f"invalid integer coordinates in --box {raw!r}") from exc
    return {"label": label, "x": x, "y": y, "width": width, "height": height}


def _collect_boxes(args: argparse.Namespace) -> list[dict[str, Any]] | None:
    boxes: list[dict[str, Any]] = []
    if getattr(args, "boxes_file", None):
        path = Path(args.boxes_file)
        if not path.is_file():
            raise FileNotFoundError(f"boxes file not found: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("boxes file must contain a JSON array of overlay boxes")
        boxes.extend(raw)
    for spec in getattr(args, "box", None) or ():
        boxes.append(_parse_box_spec(spec))
    return boxes or None


def _require_file(raw: str, label: str) -> Path:
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    return path


def _catalog(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    data = _public_client().public_tools_catalog()
    tools = data.get("tools") or []

    def _human() -> None:
        cli_output.emit_table(
            tools,
            ("slug", "kind", "page", "api", "burst"),
            lambda r: (
                str(r.get("slug", "")),
                str(r.get("tool_kind", "")),
                str(r.get("page_path", "")),
                str(r.get("api_path", "")),
                str((r.get("rate_limit") or {}).get("capacity", "")),
            ),
            title="Free Public Tools (No Login Required)",
            empty_message="No public tools available.",
            args=args,
            raw_data=data,
        )

    if cli_output.is_machine_output(args):
        cli_output.emit(data, _human, args=args)
    else:
        _human()
    return cli_output.EXIT_OK


def _script(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    client = _public_client()
    res = client.public_tool_script(
        args.topic,
        target_duration_s=args.duration,
        tone=args.tone,
        template_id=args.template,
        audience=args.audience,
    )
    if args.save:
        saved = cli._client().save_public_tool_artifact(tool_kind="script", title=args.save, payload=res)
        res = {**res, "saved_artifact": saved}

    def _human() -> None:
        t = Table(title=f"Public Script ({res.get('mode')})", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("topic", str(res.get("topic", "")))
        t.add_row("template", str(res.get("template", "")))
        t.add_row("duration_s", str(res.get("estimated_duration_s", "")))
        t.add_row("words", str(res.get("word_count", "")))
        t.add_row("scenes", str(len(res.get("scenes") or [])))
        if "saved_artifact" in res:
            t.add_row("artifact_id", str(res["saved_artifact"].get("artifact_id", "")))
        cli._console().print(t)
        cli._console().print(str(res.get("formatted_script", "")))

    cli_output.emit(res, _human, args=args, quiet_value=str(res.get("formatted_script", "")))
    return cli_output.EXIT_OK


def _hooks(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    client = _public_client()
    res = client.public_tool_hooks(
        args.topic,
        count=args.count,
        angles=args.angle or None,
    )
    if args.save:
        saved = cli._client().save_public_tool_artifact(tool_kind="hooks", title=args.save, payload=res)
        res = {**res, "saved_artifact": saved}

    hooks = res.get("hooks") or []

    def _human() -> None:
        cli_output.emit_table(
            hooks,
            ("#", "angle", "spoken_s", "hook"),
            lambda h: (
                str(h.get("index", "")),
                str(h.get("angle", "")),
                str(h.get("estimated_spoken_s", "")),
                str(h.get("hook_text", "")),
            ),
            title=f"Viral Hooks ({res.get('mode')})",
            empty_message="No hooks generated.",
            args=args,
            raw_data=res,
        )

    if cli_output.is_machine_output(args):
        cli_output.emit(res, _human, args=args)
    else:
        _human()
    return cli_output.EXIT_OK


def _safe_zone(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        boxes = _collect_boxes(args)
        image_path = _require_file(args.image, "image") if args.image else None
        if not boxes and image_path is None:
            raise ValueError("specify at least one --box, --boxes-file, or --image")
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
        return cli_output.EXIT_USAGE

    client = _public_client()
    res = client.public_tool_safe_zone_check(
        overlay_boxes=boxes,
        image_path=image_path,
        platforms=args.platform or None,
        pixel_danger_threshold=args.threshold,
    )
    if args.guide_out:
        guide = client.public_tool_safe_zone_guide(
            Path(args.guide_out),
            overlay_boxes=boxes,
            image_path=image_path,
            platforms=args.platform or None,
        )
        res = {**res, "guide": guide}
    if args.save:
        saved = cli._client().save_public_tool_artifact(tool_kind="safe_zone", title=args.save, payload=res)
        res = {**res, "saved_artifact": saved}

    plat_rows = list((res.get("platforms") or {}).values())

    def _human() -> None:
        cli_output.emit_table(
            plat_rows,
            ("platform", "safe", "occluded_ratio", "image_energy", "encroachments"),
            lambda r: (
                str(r.get("platform", "")),
                "yes" if r.get("safe") else "NO",
                str(r.get("occluded_ratio", 0.0)),
                str(r.get("image_danger_energy_ratio", 0.0)),
                str(len(r.get("encroached_zones") or [])),
            ),
            title=f"9:16 Safe-Zone Audit (all_safe={res.get('all_platforms_safe')})",
            empty_message="No platforms audited.",
            args=args,
            raw_data=res,
        )

    if cli_output.is_machine_output(args):
        cli_output.emit(res, _human, args=args)
    else:
        _human()
    return cli_output.EXIT_OK


def _safe_zone_guide(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    try:
        boxes = _collect_boxes(args)
        image_path = _require_file(args.image, "image") if args.image else None
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
        return cli_output.EXIT_USAGE

    out = _public_client().public_tool_safe_zone_guide(
        Path(args.out),
        overlay_boxes=boxes,
        image_path=image_path,
        platforms=args.platform or None,
    )
    cli_output.emit(
        out,
        lambda: cli_output.emit_success(
            f"Saved safe-zone guide PNG to {out['path']} ({out['bytes']} bytes)", args=args
        ),
        args=args,
        quiet_value=str(out["path"]),
    )
    return cli_output.EXIT_OK


def _subtitles(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        if args.text is not None:
            payload = args.text
        elif args.file == "-":
            payload = sys.stdin.read()
        elif args.file:
            payload = _require_file(args.file, "subtitle").read_text(encoding="utf-8")
        else:
            raise ValueError("specify a subtitle file path, '-' for stdin, or --text")
    except (FileNotFoundError, ValueError, OSError) as exc:
        cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
        return cli_output.EXIT_USAGE

    client = _public_client()
    res = client.public_tool_convert_subtitles(
        payload,
        target_format=args.to,
        source_format=args.source_format,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(str(res.get("content", "")), encoding="utf-8")
        res = {**res, "output_path": str(out_path)}
    if args.save:
        saved = cli._client().save_public_tool_artifact(tool_kind="subtitles", title=args.save, payload=res)
        res = {**res, "saved_artifact": saved}

    def _human() -> None:
        if args.out:
            cli_output.emit_success(
                f"Converted {res.get('cue_count', 0)} cues ({res.get('source_format')} -> "
                f"{res.get('target_format')}) to {args.out}",
                args=args,
            )
        else:
            print(str(res.get("content", "")), end="")

    cli_output.emit(res, _human, args=args, quiet_value=str(res.get("content", "")))
    return cli_output.EXIT_OK


def _artifacts_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().list_public_tool_artifacts(tool_kind=args.kind)
    cli_output.emit_table(
        rows,
        ("artifact_id", "kind", "title", "created_at"),
        lambda r: (
            str(r.get("artifact_id", "")),
            str(r.get("tool_kind", "")),
            str(r.get("title", "")),
            str(r.get("created_at", "")),
        ),
        title="Saved Public-Tool Artifacts",
        empty_message="No saved public-tool artifacts.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _artifacts_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    art = cli._client().get_public_tool_artifact(args.artifact_id)

    def _human() -> None:
        t = Table(title=f"Artifact {art['artifact_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("artifact_id", str(art["artifact_id"]))
        t.add_row("tool_kind", str(art["tool_kind"]))
        t.add_row("title", str(art["title"]))
        t.add_row("created_at", str(art["created_at"]))
        cli._console().print(t)

    cli_output.emit(art, _human, args=args, quiet_value=str(art["artifact_id"]))
    return cli_output.EXIT_OK


def _artifacts_save(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        path = _require_file(args.payload_file, "payload")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload JSON file must contain a JSON object")
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
        return cli_output.EXIT_USAGE

    art = cli._client().save_public_tool_artifact(
        tool_kind=args.kind,
        title=args.title,
        payload=payload,
        artifact_id=args.artifact_id,
    )
    cli_output.emit(
        art,
        lambda: cli_output.emit_success(f"Saved artifact {art['artifact_id']} ({art['tool_kind']})", args=args),
        args=args,
        quiet_value=str(art["artifact_id"]),
    )
    return cli_output.EXIT_OK


def _artifacts_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete public-tool artifact {args.artifact_id}?", args):
        return cli_output.EXIT_USAGE
    out = cli._client().delete_public_tool_artifact(args.artifact_id)
    cli_output.emit(
        out,
        lambda: cli_output.emit_success(f"Deleted artifact {out['artifact_id']}", args=args),
        args=args,
        quiet_value=str(out["artifact_id"]),
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    root = sub.add_parser(
        "public-tools",
        help="Free public tools: script generator, hook generator, 9:16 safe-zone checker, SRT/VTT converter",
        description=(
            "Run free zero-login creator tools (script generator, viral hook generator, 9:16 safe-zone checker, "
            "lossless SRT/VTT converter) and promote outputs into your tenant workspace."
        ),
    )
    pt_sub = root.add_subparsers(dest="public_tools_cmd", required=True)

    p_cat = pt_sub.add_parser("catalog", help="List available free public tools, rate limits, and options")
    p_cat.set_defaults(func=_catalog)

    p_script = pt_sub.add_parser("script", help="Generate a structured 9:16 short-form script (offline fallback ready)")
    p_script.add_argument("topic", help="topic for the short-form video script (3-300 chars)")
    p_script.add_argument("--duration", type=int, default=45, help="target duration in seconds (15-180)")
    p_script.add_argument("--tone", default="bold", help="script tone (bold, cinematic, minimal, calm, ...)")
    p_script.add_argument("--template", help="explicit template id override (bold, cinematic, minimal, ...)")
    p_script.add_argument("--audience", default="general creators", help="intended audience description")
    p_script.add_argument("--save", metavar="TITLE", help="save output to authenticated tenant workspace under TITLE")
    p_script.set_defaults(func=_script)

    p_hooks = pt_sub.add_parser("hooks", help="Generate 1-10 multi-angle <=3s viral hooks")
    p_hooks.add_argument("topic", help="topic to generate opening hooks for")
    p_hooks.add_argument("--count", type=int, default=5, help="number of hooks to generate (1-10)")
    p_hooks.add_argument("--angle", action="append", choices=HOOK_ANGLES, help="restrict to hook angle(s); repeatable")
    p_hooks.add_argument("--save", metavar="TITLE", help="save output to authenticated tenant workspace under TITLE")
    p_hooks.set_defaults(func=_hooks)

    p_sz = pt_sub.add_parser(
        "safe-zone", help="Check 9:16 overlay boxes and/or frame pixels against platform UI chrome"
    )
    p_sz.add_argument(
        "--box",
        action="append",
        metavar="LABEL:X:Y:W:H",
        help="candidate overlay box on 1080x1920 canvas (repeatable)",
    )
    p_sz.add_argument("--boxes-file", help="JSON file containing an array of overlay box objects")
    p_sz.add_argument("--image", help="local PNG/JPEG frame image to scan for danger-zone edge energy")
    p_sz.add_argument("--platform", action="append", choices=PLATFORMS, help="platform(s) to check; repeatable")
    p_sz.add_argument("--threshold", type=float, default=0.025, help="pixel edge-energy danger threshold (0..1)")
    p_sz.add_argument("--guide-out", metavar="PNG", help="also render and save a 1080x1920 annotated guide PNG")
    p_sz.add_argument("--save", metavar="TITLE", help="save report to authenticated tenant workspace under TITLE")
    p_sz.set_defaults(func=_safe_zone)

    p_guide = pt_sub.add_parser("safe-zone-guide", help="Render an annotated 1080x1920 9:16 safe-zone guide PNG")
    p_guide.add_argument("-o", "--out", required=True, help="output PNG file path")
    p_guide.add_argument("--box", action="append", metavar="LABEL:X:Y:W:H", help="overlay box on 1080x1920 canvas")
    p_guide.add_argument("--boxes-file", help="JSON file containing an array of overlay box objects")
    p_guide.add_argument("--image", help="optional background PNG/JPEG frame image")
    p_guide.add_argument("--platform", action="append", choices=PLATFORMS, help="platform(s) to draw; repeatable")
    p_guide.set_defaults(func=_safe_zone_guide)

    p_sub = pt_sub.add_parser("subtitles", help="Validate and losslessly convert subtitles between SRT and WebVTT")
    p_sub.add_argument("file", nargs="?", help="input .srt or .vtt file path (or '-' for stdin)")
    p_sub.add_argument("--text", help="inline subtitle text instead of reading a file")
    p_sub.add_argument("--to", required=True, choices=SUBTITLE_FORMATS, help="target subtitle format (srt or vtt)")
    p_sub.add_argument(
        "--from",
        dest="source_format",
        choices=("auto", "srt", "vtt"),
        default="auto",
        help="source format (default: auto)",
    )
    p_sub.add_argument("-o", "--out", help="optional output file path for converted subtitles")
    p_sub.add_argument("--save", metavar="TITLE", help="save result to authenticated tenant workspace under TITLE")
    p_sub.set_defaults(func=_subtitles)

    p_art = pt_sub.add_parser("artifacts", help="Manage public-tool outputs saved to your tenant workspace")
    art_sub = p_art.add_subparsers(dest="public_tools_artifacts_cmd", required=True)

    p_art_list = art_sub.add_parser("list", help="List saved public-tool artifacts for this tenant")
    p_art_list.add_argument("--kind", choices=TOOL_KINDS, help="filter by tool kind")
    p_art_list.set_defaults(func=_artifacts_list)

    p_art_show = art_sub.add_parser("show", help="Show one tenant-saved public-tool artifact")
    p_art_show.add_argument("artifact_id", help="artifact id (e.g. pta_...)")
    p_art_show.set_defaults(func=_artifacts_show)

    p_art_save = art_sub.add_parser("save", help="Save a public-tool JSON payload into this tenant's workspace")
    p_art_save.add_argument("--kind", required=True, choices=TOOL_KINDS, help="tool kind")
    p_art_save.add_argument("--title", required=True, help="artifact title (1-160 chars)")
    p_art_save.add_argument("--payload-file", required=True, help="JSON file containing the tool output object")
    p_art_save.add_argument("--artifact-id", help="optional explicit artifact id")
    p_art_save.set_defaults(func=_artifacts_save)

    p_art_del = art_sub.add_parser("delete", help="Delete one tenant-saved public-tool artifact")
    p_art_del.add_argument("artifact_id", help="artifact id")
    p_art_del.add_argument("--yes", "-y", action="store_true", help="skip interactive confirmation")
    p_art_del.set_defaults(func=_artifacts_delete)
