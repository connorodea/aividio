"""`video-studio broll layouts | plan | compose | manifest` (VS-08-003):
Auto B-roll planning, multi-layout compositing over uploaded footage, and timeline provenance inspection.

Every command calls the real HTTP API via `Client`, supports `--json` (one JSON document on stdout,
nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits
non-zero on error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load_json_list(raw: str | None, file_path: str | None, label: str) -> list[dict[str, Any]] | None:
    if raw is not None and file_path is not None:
        raise ValueError(f"pass either --{label} or --{label}-file, not both")
    if file_path is not None:
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"{label} file not found: {path}")
        raw = path.read_text(encoding="utf-8-sig")
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"invalid JSON for --{label}: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError(f"--{label} must be a JSON array")
    return parsed


def _parse_layout_cycle(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("--layout-cycle must list at least one layout")
    return parts


def _frequency_0_100(value: str) -> int:
    try:
        num = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("frequency must be an integer from 0 to 100") from exc
    if not 0 <= num <= 100:
        raise argparse.ArgumentTypeError("frequency must be between 0 and 100")
    return num


def _layouts(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().broll_layouts()
    cli_output.emit_table(
        rows,
        ("id", "aliases", "description"),
        lambda r: (
            str(r["id"]),
            ", ".join(r.get("aliases") or ()),
            str(r.get("description") or ""),
        ),
        title="B-roll layouts",
        empty_message="No B-roll layouts available.",
        id_key="id",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _plan(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    try:
        manual = _load_json_list(args.manual, args.manual_file, "manual")
        words = _load_json_list(args.words, args.words_file, "words")
        cycle = _parse_layout_cycle(args.layout_cycle)
    except (ValueError, FileNotFoundError) as exc:
        cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
        return cli_output.EXIT_USAGE

    plan = cli._client().plan_broll(
        args.upload_id,
        frequency=args.frequency,
        default_layout=args.layout,
        layout_cycle=cycle,
        slot_ms=args.slot_ms,
        manual_inserts=manual,
        words=words,
    )

    def _render() -> None:
        console = cli._console()
        planned = plan.get("planned") or []
        if not planned:
            console.print(
                f"No B-roll inserts planned for upload {plan['upload_id']} "
                f"(duration {plan['duration_ms']} ms, frequency {plan['frequency']}%)."
            )
            return
        t = Table(
            title=(
                f"B-roll plan ({plan['insert_count']} inserts, "
                f"{plan['coverage_pct']}% of {plan['duration_ms'] / 1000:.1f}s)"
            )
        )
        for col in ("start_ms", "end_ms", "layout", "requested", "mode", "query", "asset_upload_id"):
            t.add_column(col)
        for item in planned:
            t.add_row(
                str(item["start_ms"]),
                str(item["end_ms"]),
                str(item["layout"]),
                str(item.get("requested_layout") or item["layout"]),
                str(item.get("source_mode") or ""),
                str(item.get("query") or ""),
                str(item.get("asset_upload_id") or ""),
            )
        console.print(t)

    cli_output.emit(plan, _render, args=args, quiet_value=str(plan.get("insert_count", 0)))
    return cli_output.EXIT_OK


def _compose(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        manual = _load_json_list(args.manual, args.manual_file, "manual")
        words = _load_json_list(args.words, args.words_file, "words")
        captions = _load_json_list(None, args.captions_file, "captions")
        cycle = _parse_layout_cycle(args.layout_cycle)
    except (ValueError, FileNotFoundError) as exc:
        cli_output.emit_usage_error(str(exc), json_mode=cli_output.is_machine_output(args))
        return cli_output.EXIT_USAGE

    client = cli._client()
    idem = getattr(args, "idempotency_key", None)
    job = client.create_broll_job(
        args.upload_id,
        frequency=args.frequency,
        default_layout=args.layout,
        layout_cycle=cycle,
        slot_ms=args.slot_ms,
        manual_inserts=manual,
        words=words,
        captions=captions,
        burn_captions=not args.no_captions,
        enable_procedural_fallback=not args.no_procedural_fallback,
        width=args.width,
        height=args.height,
        fps=args.fps,
        idempotency_key=idem,
    )

    if args.wait:
        job = (
            cli._poll_quiet(client, job["id"])
            if cli_output.is_machine_output(args)
            else cli._watch(client, job["id"], cli._console())
        )
        if job.get("status") != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"job {job.get('status')}: {job.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        if args.download:
            files = cli._download_files(client, job, Path(args.download))
            job = {**job, "files": {name: str(path) for name, path in files.items()}}

    cli_output.emit(
        job,
        lambda: cli._console().print(
            f"B-roll job [magenta]{job['id']}[/] [bold]{job['status']}[/] "
            f"(upload={args.upload_id}, frequency={args.frequency}%, layout={args.layout})"
        ),
        args=args,
        quiet_value=str(job["id"]),
    )
    return cli_output.EXIT_OK


def _manifest(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    manifest = cli._client().broll_manifest(args.job_id)

    def _render() -> None:
        console = cli._console()
        inserts = manifest.get("inserts") or []
        if not inserts:
            console.print(f"No B-roll inserts recorded for job {manifest['job_id']}.")
            return
        t = Table(
            title=(
                f"B-roll manifest for {str(manifest['job_id'])[:8]} "
                f"({manifest['insert_count']} inserts, frequency {manifest['frequency']}%)"
            )
        )
        for col in ("asset_id", "window_ms", "layout", "mode", "source", "license", "sha256"):
            t.add_column(col)
        for ins in inserts:
            prov = ins.get("provenance") or {}
            t.add_row(
                str(ins.get("asset_id") or ""),
                f"{ins['start_ms']}-{ins['end_ms']}",
                str(ins.get("layout") or ""),
                str(ins.get("source_mode") or ""),
                str(prov.get("source") or ""),
                str(prov.get("license") or ""),
                str(ins.get("sha256") or "")[:12],
            )
        console.print(t)

    cli_output.emit(manifest, _render, args=args, quiet_value=str(manifest.get("job_id", args.job_id)))
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "broll",
        help="Auto B-roll for uploaded footage: layouts, dry-run plan, compose job, and timeline provenance manifest",
    )

    p = g.add_parser("layouts", help="List supported B-roll layouts and aliases (cover, split-50, pip, ...)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output one JSON document on stdout")
    p.set_defaults(func=_layouts)

    p = g.add_parser("plan", help="Dry-run B-roll planner (0-100% frequency and per-insert layouts) without queuing")
    p.add_argument("upload_id", help="ready video upload UUID")
    p.add_argument("--frequency", type=_frequency_0_100, default=40, help="B-roll coverage target 0-100 (default 40)")
    p.add_argument(
        "--layout",
        default="cover",
        help="default layout: cover/full, split/split_50_50/split-50, split-35, pip/pip-br, pip-tr, rounded",
    )
    p.add_argument(
        "--layout-cycle",
        metavar="LIST",
        help="comma-separated per-insert layout cycle (e.g. cover,split_50_50,pip)",
    )
    p.add_argument("--slot-ms", type=int, default=2400, help="target auto slot length in ms (1000-4000, default 2400)")
    p.add_argument("--manual", metavar="JSON", help="JSON array of manual B-roll insert objects")
    p.add_argument("--manual-file", metavar="PATH", help="path to JSON file of manual B-roll insert objects")
    p.add_argument("--words", metavar="JSON", help="JSON array of {text, start_ms, end_ms} transcript words")
    p.add_argument("--words-file", metavar="PATH", help="path to JSON file of transcript words")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output one JSON document on stdout")
    p.set_defaults(func=_plan)

    p = g.add_parser("compose", help="Queue an uploaded-footage B-roll compositing job (cover, split 50/50, PiP)")
    p.add_argument("upload_id", help="ready video upload UUID")
    p.add_argument("--frequency", type=_frequency_0_100, default=40, help="B-roll coverage target 0-100 (default 40)")
    p.add_argument(
        "--layout",
        default="cover",
        help="default layout: cover/full, split/split_50_50/split-50, split-35, pip/pip-br, pip-tr, rounded",
    )
    p.add_argument(
        "--layout-cycle",
        metavar="LIST",
        help="comma-separated per-insert layout cycle (e.g. cover,split_50_50,pip)",
    )
    p.add_argument("--slot-ms", type=int, default=2400, help="target auto slot length in ms (1000-4000, default 2400)")
    p.add_argument("--manual", metavar="JSON", help="JSON array of manual B-roll insert objects")
    p.add_argument("--manual-file", metavar="PATH", help="path to JSON file of manual B-roll insert objects")
    p.add_argument("--words", metavar="JSON", help="JSON array of {text, start_ms, end_ms} transcript words")
    p.add_argument("--words-file", metavar="PATH", help="path to JSON file of transcript words")
    p.add_argument("--captions-file", metavar="PATH", help="path to JSON file of canonical Caption objects")
    p.add_argument("--no-captions", action="store_true", help="skip burning word-timed captions over the composite")
    p.add_argument(
        "--no-procedural-fallback",
        action="store_true",
        help="do not synthesize offline procedural B-roll when library and stock have no match",
    )
    p.add_argument("--width", type=int, default=1080, help="output width in pixels (default 1080)")
    p.add_argument("--height", type=int, default=1920, help="output height in pixels (default 1920)")
    p.add_argument("--fps", type=int, default=30, help="output frame rate (default 30)")
    p.add_argument("--wait", action=argparse.BooleanOptionalAction, default=False, help="wait for job completion")
    p.add_argument("--download", metavar="DIR", help="download output files to DIR when --wait finishes")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output one JSON document on stdout")
    p.set_defaults(func=_compose)

    p = g.add_parser("manifest", help="Inspect inserted B-roll assets, hashes, and timeline provenance for a job")
    p.add_argument("job_id", help="succeeded job UUID")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output one JSON document on stdout")
    p.set_defaults(func=_manifest)
