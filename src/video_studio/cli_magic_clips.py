"""`video-studio magic-clips create | list | show`: Magic Clips long-video-to-shorts over /v1/clips."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from video_studio.cli import subcommands


def _load_segments_arg(raw: str) -> list[dict]:
    """Read a JSON array of {start_ms, end_ms, text} segments from a file path or inline JSON."""
    text = raw.strip()
    if text.startswith("["):
        data = json.loads(text)
    else:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise ValueError(f"segments file not found: {path}")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list):
        raise ValueError("--segments-file must contain a JSON array of {start_ms, end_ms, text} objects")
    return data


def _render_clips_table(clips: list[dict], *, title: str) -> None:
    from rich.table import Table

    from video_studio import cli

    table = Table(title=title)
    for col in ("#", "job_id", "status", "window", "len", "score", "virality", "title", "reasons"):
        table.add_column(col, overflow="fold")
    for item in clips:
        vir = (item.get("virality") or {}).get("total")
        start_s = int(item.get("start_ms") or 0) / 1000.0
        end_s = int(item.get("end_ms") or 0) / 1000.0
        table.add_row(
            str(item.get("clip_index", "")),
            str(item.get("job_id", "")),
            str(item.get("status", "")),
            f"{start_s:.1f}s-{end_s:.1f}s",
            f"{item.get('render_seconds', 0)}s",
            f"{float(item.get('score') or 0.0):.2f}",
            "" if vir is None else str(vir),
            str(item.get("title") or "")[:60],
            ", ".join(item.get("reasons") or []),
        )
    cli._console().print(table)


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    sources = sum(x is not None for x in (args.srt_file, args.srt, args.segments_file))
    if sources > 1:
        cli_output.emit_usage_error(
            "pass at most one of --srt-file, --srt, or --segments-file",
            json_mode=cli_output.is_machine_output(args),
        )
        return cli_output.EXIT_USAGE

    srt_text: str | None = None
    segments: list[dict] | None = None
    if args.srt_file is not None:
        path = Path(args.srt_file).expanduser()
        try:
            srt_text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            return cli_output.emit_error(exc, args=args)
    elif args.srt is not None:
        srt_text = args.srt
    elif args.segments_file is not None:
        try:
            segments = _load_segments_arg(args.segments_file)
        except (OSError, ValueError) as exc:
            cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
            return cli_output.EXIT_USAGE

    res = cli._client().create_magic_clips(
        args.upload_id,
        count=args.count,
        min_seconds=args.min,
        max_seconds=args.max,
        srt=srt_text,
        segments=segments,
        caption_style=args.caption_style,
        language=args.language,
        name=args.name,
    )
    fmt = cli_output.get_output_format(args)
    if fmt == "json":
        cli_output.emit_json(res)
        return 0
    if fmt == "jsonl":
        for item in res.get("clips") or []:
            cli_output.emit_jsonl_line(item)
        return 0
    clips = res.get("clips") or []
    cli._console().print(
        f"Batch {res.get('batch_id')} queued {len(clips)} clip(s) "
        f"({res.get('planned_render_seconds', 0)}s billed render time)"
    )
    _render_clips_table(clips, title=f"Magic Clips — {res.get('name') or res.get('batch_id')} ({len(clips)})")
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    res = cli._client().list_magic_clips(
        upload_id=args.upload_id,
        batch_id=args.batch_id,
        limit=args.limit,
    )
    fmt = cli_output.get_output_format(args)
    if fmt == "json":
        cli_output.emit_json(res)
        return 0
    clips = res.get("clips") or []
    if fmt == "jsonl":
        for item in clips:
            cli_output.emit_jsonl_line(item)
        return 0
    _render_clips_table(clips, title=f"Magic Clips ({len(clips)} of {res.get('total', len(clips))})")
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    res = cli._client().get_magic_clips_batch(args.batch_id)
    fmt = cli_output.get_output_format(args)
    if fmt == "json":
        cli_output.emit_json(res)
        return 0
    clips = res.get("clips") or []
    if fmt == "jsonl":
        for item in clips:
            cli_output.emit_jsonl_line(item)
        return 0
    cli._console().print(
        f"Batch {res.get('batch_id')} — {res.get('name')} "
        f"(upload={res.get('upload_id')}, billed={res.get('planned_render_seconds', 0)}s, "
        f"progress={float(res.get('progress') or 0.0):.0%})"
    )
    _render_clips_table(clips, title=f"Clips sorted by score ({len(clips)})")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    g = subcommands(
        sub,
        "magic-clips",
        help="Turn an uploaded long video into scored vertical captioned Shorts (POST/GET /v1/clips)",
    )

    p = g.add_parser("create", help="Create N vertical captioned Short child jobs from an uploaded long video")
    p.add_argument("upload_id", help="Ready video upload UUID from `video-studio uploads`")
    p.add_argument("--count", type=int, default=5, help="Number of Shorts to generate (1-20, default 5)")
    p.add_argument("--min", type=int, default=15, help="Minimum clip length in seconds (15-300, default 15)")
    p.add_argument("--max", type=int, default=60, help="Maximum clip length in seconds (15-300, default 60)")
    p.add_argument("--srt-file", help="Optional SRT transcript file path")
    p.add_argument("--srt", help="Optional inline SRT transcript text")
    p.add_argument("--segments-file", help="Optional JSON file or inline JSON array of {start_ms, end_ms, text}")
    p.add_argument("--caption-style", help="Optional caption style ID from `video-studio caption-styles`")
    p.add_argument("--language", help="Optional ISO 639-1 speech language code (e.g. en)")
    p.add_argument("--name", help="Optional display name for this clip batch")
    p.add_argument("--yes", action="store_true", help="Non-interactive mode; never prompt")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="List produced Magic Clips sorted by score descending")
    p.add_argument("--upload-id", help="Filter clips to one parent upload UUID")
    p.add_argument("--batch-id", help="Filter clips to one Magic Clips batch UUID")
    p.add_argument("--limit", type=int, default=50, help="Maximum clips to return (1-200, default 50)")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show one Magic Clips batch and its scored child Short jobs")
    p.add_argument("batch_id", help="Magic Clips batch UUID")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_show)
