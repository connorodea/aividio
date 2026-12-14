"""`video-studio retention-timeline ...` (VS-15-011):
per-format hook/opening retention window specs and authorized retention curves deterministically mapped
to timeline events (scene or shot IDs).

Every subcommand calls the real HTTP API via `Client`, supports `--json` / `--format json|jsonl`,
never prompts when `--yes` / `--no-input` / non-TTY is active, and returns semantic non-zero exit codes.
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Any

RETENTION_STATUSES = ("available", "unavailable")


def _iso_date(value: str) -> str:
    try:
        date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD (ISO 8601 date), e.g. 2026-12-01") from None
    return value


def _failed(exc: Exception, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc, args=args)


def _usage(message: str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    cli_output.emit_usage_error(message, json_mode=cli_output.is_json(args))
    return cli_output.EXIT_USAGE


def _load_json_file(path_str: str, *, label: str) -> Any:
    path = Path(path_str)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"could not read {label} file {path_str!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {label} file {path_str!r}: {exc}") from exc


def _fmt_ratio(val: float | None) -> str:
    return "unavailable" if val is None else f"{val:.3f}"


def _render_specs_table(console, specs: list[dict[str, Any]]) -> None:
    from rich.table import Table

    t = Table(title="Per-format retention window specs")
    for col in ("format_key", "hook_window_s", "opening_window_s", "description"):
        t.add_column(col)
    for spec in specs:
        open_w = spec.get("opening_segment_window_s")
        t.add_row(
            str(spec.get("format_key", "")),
            f"{float(spec.get('hook_window_s', 0.0)):.2f}s",
            "from timeline" if open_w is None else f"{float(open_w):.2f}s",
            str(spec.get("description") or ""),
        )
    console.print(t)


def _render_snapshots_table(
    console,
    snapshots: list[dict[str, Any]],
    *,
    title: str = "Retention timeline snapshots",
) -> None:
    from rich.table import Table

    t = Table(title=title)
    for col in (
        "snapshot",
        "video",
        "job",
        "format",
        "status",
        "hook_win",
        "hook_ret",
        "opening_ret",
        "points",
        "retrieved_at",
    ):
        t.add_column(col)
    for s in snapshots:
        t.add_row(
            str(s.get("snapshot_id", "")),
            str(s.get("external_video_id", "")),
            str(s.get("job_id") or ""),
            str(s.get("format_key", "")),
            str(s.get("retention_status", "")),
            f"{float(s.get('effective_hook_window_s', 0.0)):.2f}s",
            _fmt_ratio(s.get("hook_retention_ratio")),
            _fmt_ratio(s.get("opening_segment_retention_ratio")),
            str(s.get("point_count", 0)),
            str(s.get("retrieved_at", "")),
        )
    console.print(t)


def _render_snapshot_detail(console, out: dict[str, Any]) -> None:
    from rich.table import Table

    console.print(
        f"Retention timeline [magenta]{out['snapshot_id']}[/] for video [cyan]{out['external_video_id']}[/] "
        f"(format={out['format_key']}, status={out['retention_status']}, "
        f"duration={float(out.get('video_duration_s', 0.0)):.2f}s, "
        f"hook_window={float(out.get('effective_hook_window_s', 0.0)):.2f}s, "
        f"opening_window={float(out.get('opening_segment_window_s', 0.0)):.2f}s, "
        f"hook_retention={_fmt_ratio(out.get('hook_retention_ratio'))}, "
        f"opening_retention={_fmt_ratio(out.get('opening_segment_retention_ratio'))}, "
        f"retrieved={out.get('retrieved_at')})"
    )
    events = out.get("event_summaries") or []
    if events:
        et = Table(title="Timeline events retention")
        for col in ("event_id", "kind", "window", "hook", "status", "points", "start", "end", "mean", "drop"):
            et.add_column(col)
        for ev in events:
            et.add_row(
                str(ev.get("event_id", "")),
                str(ev.get("event_kind", "")),
                f"{float(ev.get('start_s', 0.0)):.2f}s..{float(ev.get('end_s', 0.0)):.2f}s",
                "yes" if ev.get("in_hook_window") else "no",
                str(ev.get("retention_status", "")),
                str(ev.get("point_count", 0)),
                _fmt_ratio(ev.get("start_watch_ratio")),
                _fmt_ratio(ev.get("end_watch_ratio")),
                _fmt_ratio(ev.get("mean_watch_ratio")),
                _fmt_ratio(ev.get("drop_off_ratio")),
            )
        console.print(et)
    points = out.get("mapped_points") or []
    if points:
        pt_table = Table(title="Mapped retention points")
        for col in ("time_s", "ratio", "watch_ratio", "rel_perf", "event_id", "kind", "hook"):
            pt_table.add_column(col)
        for pt in points:
            pt_table.add_row(
                f"{float(pt.get('time_s', 0.0)):.3f}s",
                f"{float(pt.get('elapsed_ratio', 0.0)):.3f}",
                f"{float(pt.get('audience_watch_ratio', 0.0)):.3f}",
                _fmt_ratio(pt.get("relative_retention_performance")),
                str(pt.get("timeline_event_id") or "unmapped"),
                str(pt.get("timeline_event_kind") or "-"),
                "yes" if pt.get("in_hook_window") else "no",
            )
        console.print(pt_table)


def _definitions(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().retention_timeline_definitions()
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        console.print(f"Schema version: [cyan]{out.get('schema_version')}[/]")
        t = Table(title="Retention timeline metric definitions")
        for col in ("metric", "source_metric", "unit", "aggregation", "description"):
            t.add_column(col)
        for name, defn in (out.get("metric_definitions") or {}).items():
            t.add_row(
                str(name),
                str(defn.get("source_metric", "")),
                str(defn.get("unit", "")),
                str(defn.get("aggregation", "")),
                str(defn.get("description", "")),
            )
        console.print(t)

    cli_output.emit(out, _render_human, args=args)
    return 0


def _specs_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().list_retention_format_specs()
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(out, lambda: _render_specs_table(cli._console(), out.get("format_specs") or []), args=args)
    return 0


def _specs_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().get_retention_format_spec(args.format_key)
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(
        out,
        lambda: _render_specs_table(cli._console(), [out]),
        args=args,
        quiet_value=str(out["format_key"]),
    )
    return 0


def _specs_set(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    body: dict[str, Any] = {"hook_window_s": args.hook_window_s}
    if args.opening_window_s is not None:
        body["opening_segment_window_s"] = args.opening_window_s
    if args.description is not None:
        body["description"] = args.description

    try:
        out = cli._client().upsert_retention_format_spec(args.format_key, body)
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(
        out,
        lambda: _render_specs_table(cli._console(), [out]),
        args=args,
        quiet_value=str(out["format_key"]),
    )
    return 0


def _specs_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes:
        return _usage("pass --yes to delete a per-format retention spec without prompting", args)

    try:
        cli._client().delete_retention_format_spec(args.format_key)
    except ClientError as exc:
        return _failed(exc, args)

    out = {"deleted": True, "format_key": args.format_key}
    cli_output.emit(
        out,
        lambda: cli._console().print(f"Deleted retention format spec [cyan]{args.format_key}[/]"),
        args=args,
        quiet_value=args.format_key,
    )
    return 0


def _map(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    body: dict[str, Any] = {}
    if args.record_id:
        body["youtube_analytics_record_id"] = args.record_id
    if args.job_id:
        body["job_id"] = args.job_id
    if args.publication_id:
        body["publication_id"] = args.publication_id
    if args.external_video_id:
        body["external_video_id"] = args.external_video_id
    if args.format_key:
        body["format_key"] = args.format_key
    if args.intel_format_spec_id:
        body["intel_format_spec_id"] = args.intel_format_spec_id
    if args.duration_ms is not None:
        body["video_duration_ms"] = args.duration_ms
    if args.retrieved_at:
        body["retrieved_at"] = args.retrieved_at
    if args.start_date:
        body["period_start"] = args.start_date
    if args.end_date:
        body["period_end"] = args.end_date
    if args.source:
        body["source"] = args.source

    try:
        if args.format_spec_file:
            raw_spec = _load_json_file(args.format_spec_file, label="format spec")
            if not isinstance(raw_spec, dict):
                return _usage("format spec JSON file must contain a JSON object", args)
            body["format_spec"] = raw_spec
        if args.timeline_file:
            raw_tl = _load_json_file(args.timeline_file, label="timeline")
            if not isinstance(raw_tl, dict):
                return _usage("timeline JSON file must contain a JSON object", args)
            body["timeline"] = raw_tl
        if args.events_file:
            raw_events = _load_json_file(args.events_file, label="events")
            if not isinstance(raw_events, list):
                return _usage("events JSON file must contain a JSON array of timeline events", args)
            body["timeline_events"] = raw_events
        if args.retention_unavailable:
            body["retention_curve"] = None
        elif args.retention_file:
            raw_curve = _load_json_file(args.retention_file, label="retention")
            if raw_curve is not None and not isinstance(raw_curve, list):
                return _usage("retention JSON file must contain a JSON array (or null)", args)
            body["retention_curve"] = raw_curve
    except ValueError as exc:
        return _usage(str(exc), args)

    try:
        out = cli._client().map_retention_timeline(body)
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(
        out,
        lambda: _render_snapshot_detail(cli._console(), out),
        args=args,
        quiet_value=str(out["snapshot_id"]),
    )
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().list_retention_timeline_snapshots(
            job_id=args.job_id,
            publication_id=args.publication_id,
            format_key=args.format_key,
            retention_status=args.retention_status,
            external_video_id=args.external_video_id,
            limit=args.limit,
        )
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(out, lambda: _render_snapshots_table(cli._console(), out.get("snapshots") or []), args=args)
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().get_retention_timeline_snapshot(args.snapshot_id)
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(
        out,
        lambda: _render_snapshot_detail(cli._console(), out),
        args=args,
        quiet_value=str(out["snapshot_id"]),
    )
    return 0


def _job(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().get_job_retention_timeline(args.job_id)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        console.print(f"Job [magenta]{out['job_id']}[/]: {out.get('count', 0)} retention timeline snapshot(s)")
        _render_snapshots_table(
            console,
            out.get("snapshots") or [],
            title=f"Job {out['job_id']} retention timeline",
        )

    cli_output.emit(out, _render_human, args=args, quiet_value=str(out["job_id"]))
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes:
        return _usage("pass --yes to delete a retention timeline snapshot without prompting", args)

    try:
        cli._client().delete_retention_timeline_snapshot(args.snapshot_id)
    except ClientError as exc:
        return _failed(exc, args)

    out = {"deleted": True, "snapshot_id": args.snapshot_id}
    cli_output.emit(
        out,
        lambda: cli._console().print(f"Deleted retention timeline snapshot [magenta]{args.snapshot_id}[/]"),
        args=args,
        quiet_value=args.snapshot_id,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "retention-timeline",
        help="Map authorized retention curves to timeline events with per-format hook windows",
    )
    psub = p.add_subparsers(dest="rt_cmd", required=True)

    df = psub.add_parser("definitions", help="Show canonical retention timeline metric definitions and schema version")
    df.set_defaults(func=_definitions)

    fs = psub.add_parser("format-specs", help="Manage per-format hook and opening-segment retention window specs")
    fsub = fs.add_subparsers(dest="rt_spec_cmd", required=True)

    fs_list = fsub.add_parser("list", help="List configured per-format retention window specs")
    fs_list.set_defaults(func=_specs_list)

    fs_show = fsub.add_parser("show", help="Show one per-format retention window spec")
    fs_show.add_argument("format_key", help="format key slug (e.g. short, long_form)")
    fs_show.set_defaults(func=_specs_show)

    fs_set = fsub.add_parser("set", help="Create or update a per-format retention window spec")
    fs_set.add_argument("format_key", help="format key slug (e.g. short, long_form)")
    fs_set.add_argument("--hook-window-s", type=float, required=True, help="per-format hook window in seconds (> 0)")
    fs_set.add_argument(
        "--opening-window-s",
        type=float,
        default=None,
        help="optional opening-segment window in seconds (>= hook-window-s)",
    )
    fs_set.add_argument("--description", default=None, help="optional format description")
    fs_set.set_defaults(func=_specs_set)

    fs_del = fsub.add_parser("delete", help="Delete one per-format retention window spec (requires --yes)")
    fs_del.add_argument("format_key", help="format key slug")
    fs_del.add_argument("--yes", action="store_true", help="confirm deletion without prompting")
    fs_del.set_defaults(func=_specs_delete)

    mp = psub.add_parser(
        "map",
        help="Map authorized retention points onto timeline events and store snapshot + points",
    )
    mp.add_argument("--record-id", help="stored VS-12-007 YouTube Analytics record UUID")
    mp.add_argument("--job-id", help="production job UUID (loads timeline.json/shots when timeline file omitted)")
    mp.add_argument("--publication-id", help="publication UUID")
    mp.add_argument("--external-video-id", help="published platform video ID")
    mp.add_argument("--format-key", help="saved per-format retention spec key")
    mp.add_argument("--format-spec-file", help="path to JSON format spec (direct or intel.format_spec shape)")
    mp.add_argument("--intel-format-spec-id", help="saved tenant intel format spec video ID")
    mp.add_argument("--timeline-file", help="path to canonical Timeline JSON file")
    mp.add_argument("--events-file", help="path to JSON array of timeline scene/shot events")
    mp.add_argument("--retention-file", help="path to JSON array of authorized retention points")
    mp.add_argument(
        "--retention-unavailable",
        action="store_true",
        help="explicitly record a missing retention curve as unavailable (never zero)",
    )
    mp.add_argument("--duration-ms", type=int, default=None, help="video duration in milliseconds")
    mp.add_argument("--retrieved-at", help="timezone-aware ISO-8601 retrieval timestamp")
    mp.add_argument("--start-date", type=_iso_date, help="inclusive UTC analytics period start (YYYY-MM-DD)")
    mp.add_argument("--end-date", type=_iso_date, help="inclusive UTC analytics period end (YYYY-MM-DD)")
    mp.add_argument("--source", help="authorized analytics source identifier")
    mp.set_defaults(func=_map)

    ls = psub.add_parser("list", help="List stored retention-at-timeline-events snapshots")
    ls.add_argument("--job-id", help="filter to one production job UUID")
    ls.add_argument("--publication-id", help="filter to one publication UUID")
    ls.add_argument("--format-key", help="filter to one format key")
    ls.add_argument("--retention-status", choices=RETENTION_STATUSES, help="filter by available or unavailable")
    ls.add_argument("--external-video-id", help="filter to one external video ID")
    ls.add_argument("--limit", type=int, default=100, help="maximum snapshots to return (1-500)")
    ls.set_defaults(func=_list)

    sh = psub.add_parser("show", help="Show one stored retention timeline snapshot and its mapped points")
    sh.add_argument("snapshot_id", help="retention timeline snapshot UUID")
    sh.set_defaults(func=_show)

    jb = psub.add_parser("job", help="Show retention timeline snapshots tied to one production job")
    jb.add_argument("job_id", help="production job UUID")
    jb.set_defaults(func=_job)

    dl = psub.add_parser("delete", help="Delete one stored retention timeline snapshot (requires --yes)")
    dl.add_argument("snapshot_id", help="retention timeline snapshot UUID")
    dl.add_argument("--yes", action="store_true", help="confirm deletion without prompting")
    dl.set_defaults(func=_delete)
