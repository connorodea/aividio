"""`video-studio youtube-analytics list | summary | job | show | ingest | definitions` (VS-12-007):
job-linked YouTube Analytics v2 ingestion, retention curves, and strictly separated Shorts vs long-form summaries.

Live external pulls require explicit `--yes` (or `--dry-run` to preview targets without calling YouTube).
Every subcommand supports `--json` / `--format json|jsonl`, never prompts in non-TTY mode, and returns
semantic non-zero exit codes on error.
"""

from __future__ import annotations

import argparse
from datetime import date

VIDEO_FORMATS = ("short", "long_form")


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


def _fmt_ctr(val: float | None) -> str:
    return "n/a" if val is None else f"{val:.2f}%"


def _fmt_opt_int(val: int | None) -> str:
    return "n/a" if val is None else str(val)


def _render_bucket_summary(console, summary: dict) -> None:
    from rich.table import Table

    t = Table(title="YouTube Analytics summary (Shorts vs long-form separated)")
    for col in (
        "format",
        "videos",
        "views",
        "watch min",
        "avg view s",
        "subs +",
        "net subs",
        "retention",
        "impr",
        "ctr",
    ):
        t.add_column(col)
    for key in ("shorts", "long_form"):
        b = summary.get(key) or {}
        t.add_row(
            str(b.get("video_format") or key),
            str(b.get("video_count", 0)),
            str(b.get("total_views", 0)),
            f"{float(b.get('total_watch_time_minutes', 0.0)):.1f}",
            f"{float(b.get('weighted_avg_view_duration_seconds', 0.0)):.1f}",
            str(b.get("total_subscribers_gained", 0)),
            str(b.get("net_subscribers_gained", 0)),
            str(b.get("videos_with_retention", 0)),
            _fmt_opt_int(b.get("total_impressions")),
            _fmt_ctr(b.get("weighted_impressions_ctr")),
        )
    console.print(t)


def _render_records_table(console, records: list[dict], *, title: str = "YouTube Analytics records") -> None:
    from rich.table import Table

    t = Table(title=title)
    for col in (
        "record",
        "video",
        "job",
        "format",
        "period",
        "views",
        "watch min",
        "avg s",
        "subs +",
        "retention",
        "ctr",
    ):
        t.add_column(col)
    for r in records:
        t.add_row(
            str(r.get("record_id", "")),
            str(r.get("external_video_id", "")),
            str(r.get("job_id") or ""),
            str(r.get("video_format", "")),
            f"{r.get('period_start', '')}..{r.get('period_end', '')}",
            str(r.get("views", 0)),
            f"{float(r.get('watch_time_minutes', 0.0)):.1f}",
            f"{float(r.get('avg_view_duration_seconds', 0.0)):.1f}",
            str(r.get("subscribers_gained", 0)),
            "yes" if r.get("retention_available") else "no",
            _fmt_ctr(r.get("impressions_ctr")),
        )
    console.print(t)


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().youtube_analytics(
            video_format=args.video_format,
            job_id=args.job_id,
            publication_id=args.publication_id,
            channel_profile_id=args.channel_id,
            period_start=args.start_date,
            period_end=args.end_date,
            limit=args.limit,
        )
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        _render_bucket_summary(console, out.get("summary") or {})
        _render_records_table(console, out.get("records") or [])

    cli_output.emit(out, _render_human, args=args)
    return 0


def _summary(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().youtube_analytics_summary(
            channel_profile_id=args.channel_id,
            period_start=args.start_date,
            period_end=args.end_date,
        )
    except ClientError as exc:
        return _failed(exc, args)

    cli_output.emit(out, lambda: _render_bucket_summary(cli._console(), out), args=args)
    return 0


def _job(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().youtube_job_analytics(args.job_id)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        console.print(f"Job [magenta]{out['job_id']}[/]: {out.get('count', 0)} YouTube Analytics snapshot(s)")
        _render_bucket_summary(console, out.get("summary") or {})
        _render_records_table(console, out.get("records") or [], title=f"Job {out['job_id']} analytics")

    cli_output.emit(out, _render_human, args=args, quiet_value=str(out["job_id"]))
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().youtube_analytics_record(args.record_id)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        console.print(
            f"YouTube {out['video_format']} [magenta]{out['external_video_id']}[/] "
            f"(record {out['record_id']}, job {out.get('job_id') or 'unlinked'}): "
            f"{out.get('views', 0)} views, {float(out.get('watch_time_minutes', 0.0)):.1f}m watch, "
            f"avg {float(out.get('avg_view_duration_seconds', 0.0)):.1f}s, "
            f"+{out.get('subscribers_gained', 0)}/-{out.get('subscribers_lost', 0)} subs, "
            f"CTR {_fmt_ctr(out.get('impressions_ctr'))} "
            f"(period {out.get('period_start')}..{out.get('period_end')}, retrieved {out.get('retrieved_at')})"
        )
        curve = out.get("retention_curve") or []
        if curve:
            t = Table(title="Retention curve")
            for col in ("elapsed_ratio", "audience_watch_ratio", "relative_retention_performance"):
                t.add_column(col)
            for pt in curve:
                rel = pt.get("relative_retention_performance")
                t.add_row(
                    f"{float(pt['elapsed_ratio']):.2f}",
                    f"{float(pt['audience_watch_ratio']):.3f}",
                    "n/a" if rel is None else f"{float(rel):.3f}",
                )
            console.print(t)

    cli_output.emit(out, _render_human, args=args, quiet_value=str(out["record_id"]))
    return 0


def _definitions(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().youtube_analytics_definitions()
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        console.print(f"Schema version: [cyan]{out.get('schema_version')}[/]")
        t = Table(title="YouTube Analytics metric definitions")
        for col in ("metric", "youtube_metric", "unit", "aggregation", "description"):
            t.add_column(col)
        for name, defn in (out.get("metric_definitions") or {}).items():
            t.add_row(
                str(name),
                str(defn.get("youtube_metric", "")),
                str(defn.get("unit", "")),
                str(defn.get("aggregation", "")),
                str(defn.get("description", "")),
            )
        console.print(t)

    cli_output.emit(out, _render_human, args=args)
    return 0


def _ingest(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.dry_run and not args.yes:
        return _usage(
            "pass --yes to approve calling YouTube Analytics API v2, or --dry-run to preview targets",
            args,
        )

    body: dict[str, object] = {
        "days": args.days,
        "include_retention": not bool(args.no_retention),
        "approve_live_pull": bool(args.yes and not args.dry_run),
        "dry_run": bool(args.dry_run),
        "partial_ok": not bool(args.fail_fast),
    }
    if args.start_date:
        body["start_date"] = args.start_date
    if args.end_date:
        body["end_date"] = args.end_date
    if args.publication_id:
        body["publication_id"] = args.publication_id
    if args.job_id:
        body["job_id"] = args.job_id
    if args.channel_id:
        body["channel_profile_id"] = args.channel_id

    try:
        out = cli._client().ingest_youtube_analytics(body)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        mode = "dry-run preview" if out.get("dry_run") else "ingestion"
        console.print(
            f"YouTube Analytics {mode} ({out.get('period_start')} .. {out.get('period_end')}): "
            f"targeted={out.get('targeted_count', 0)}, ingested={out.get('ingested_count', 0)}, "
            f"failed={out.get('failed_count', 0)}"
        )
        if out.get("dry_run"):
            targets = out.get("targets") or []
            if targets:
                t = Table(title="Ingestion targets")
                for col in ("publication", "job", "video", "format", "credentials"):
                    t.add_column(col)
                for item in targets:
                    t.add_row(
                        str(item.get("publication_id", "")),
                        str(item.get("job_id") or ""),
                        str(item.get("external_video_id", "")),
                        str(item.get("video_format", "")),
                        "ready" if item.get("credential_configured") else "missing",
                    )
                console.print(t)
        else:
            outcomes = out.get("outcomes") or []
            if outcomes:
                t = Table(title="Ingestion outcomes")
                for col in ("publication", "job", "video", "format", "status", "retention", "error"):
                    t.add_column(col)
                for item in outcomes:
                    t.add_row(
                        str(item.get("publication_id", "")),
                        str(item.get("job_id") or ""),
                        str(item.get("external_video_id", "")),
                        str(item.get("video_format", "")),
                        "ok" if item.get("ok") else "failed",
                        "yes" if item.get("retention_available") else "no",
                        str(item.get("error") or ""),
                    )
                console.print(t)
            if out.get("summary"):
                _render_bucket_summary(console, out["summary"])

    cli_output.emit(out, _render_human, args=args)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "youtube-analytics",
        help="Job-linked YouTube Analytics v2 ingestion, retention curves, and Shorts vs long-form summaries",
    )
    psub = p.add_subparsers(dest="yta_cmd", required=True)

    ls = psub.add_parser("list", help="List stored YouTube Analytics records and separated Shorts/long-form summary")
    ls.add_argument("--video-format", choices=VIDEO_FORMATS, help="filter to short or long_form videos")
    ls.add_argument("--job-id", help="filter to one production job UUID")
    ls.add_argument("--publication-id", help="filter to one publication UUID")
    ls.add_argument("--channel-id", help="filter to one channel profile UUID")
    ls.add_argument("--start-date", type=_iso_date, help="inclusive UTC period start filter (YYYY-MM-DD)")
    ls.add_argument("--end-date", type=_iso_date, help="inclusive UTC period end filter (YYYY-MM-DD)")
    ls.add_argument("--limit", type=int, default=100, help="maximum records to return (1-500)")
    ls.set_defaults(func=_list)

    sm = psub.add_parser("summary", help="Show strictly separated Shorts vs long-form YouTube Analytics rollups")
    sm.add_argument("--channel-id", help="filter to one channel profile UUID")
    sm.add_argument("--start-date", type=_iso_date, help="inclusive UTC period start filter (YYYY-MM-DD)")
    sm.add_argument("--end-date", type=_iso_date, help="inclusive UTC period end filter (YYYY-MM-DD)")
    sm.set_defaults(func=_summary)

    jb = psub.add_parser("job", help="Show YouTube Analytics snapshots tied to one production job")
    jb.add_argument("job_id", help="production job UUID")
    jb.set_defaults(func=_job)

    sh = psub.add_parser("show", help="Show one stored YouTube Analytics record and its retention curve")
    sh.add_argument("record_id", help="YouTube Analytics record UUID")
    sh.set_defaults(func=_show)

    ing = psub.add_parser(
        "ingest",
        help="Idempotently ingest YouTube Analytics v2 metrics and retention curves (requires --yes or --dry-run)",
    )
    ing.add_argument(
        "--days", type=int, default=28, help="lookback window in days when --start-date is omitted (1-365)"
    )
    ing.add_argument("--start-date", type=_iso_date, help="inclusive UTC period start date (YYYY-MM-DD)")
    ing.add_argument("--end-date", type=_iso_date, help="inclusive UTC period end date (YYYY-MM-DD)")
    ing.add_argument("--publication-id", help="only ingest one YouTube publication UUID")
    ing.add_argument("--job-id", help="only ingest publications tied to one production job UUID")
    ing.add_argument("--channel-id", help="only ingest publications for one channel profile UUID")
    ing.add_argument("--no-retention", action="store_true", help="skip elapsedVideoTimeRatio retention curve fetch")
    ing.add_argument("--dry-run", action="store_true", help="preview targets without calling YouTube Analytics API v2")
    ing.add_argument("--yes", action="store_true", help="approve live calls to YouTube Analytics API v2")
    ing.add_argument("--fail-fast", action="store_true", help="abort immediately on the first target failure")
    ing.set_defaults(func=_ingest)

    df = psub.add_parser("definitions", help="Show canonical YouTube Analytics metric definitions and schema version")
    df.set_defaults(func=_definitions)
