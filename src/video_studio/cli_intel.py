"""`video-studio intel`: trend & idea research, YouTube outliers, reference, quota, and keys (VS-09-008).

Every command talks to the HTTP API via ``Client`` — no local DB shortcuts. Supports ``--json``
(one valid JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY, and
exits non-zero on error.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path

_SHORTS_CHOICES = ("include", "exclude", "only")


@contextmanager
def _quiet_http(enabled: bool):
    http_logger = logging.getLogger("httpx")
    previous = http_logger.level
    if enabled:
        http_logger.setLevel(max(http_logger.getEffectiveLevel(), logging.WARNING))
    try:
        yield
    finally:
        http_logger.setLevel(previous)


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _render_trend_report(report: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    console.print(
        f"trend report [bold]{report.get('id', '?')}[/]  "
        f"source={report.get('source_provider', '?')} ({report.get('source_license', '?')})  "
        f"quota_units={report.get('quota_units_used', 0)}"
    )
    suggestions = report.get("suggestions") or []
    if not suggestions:
        console.print("no topic suggestions matched the filters")
        return
    table = Table(title="Suggested topics", show_header=True)
    for col in ("score", "topic", "angle", "source", "views"):
        table.add_column(col)
    for item in suggestions:
        src = item.get("source") or {}
        src_label = f"{src.get('provider', '?')}: {src.get('channel_title', '?')} ({src.get('video_id', '?')})"
        table.add_row(
            f"{item.get('score', 0):.1f}",
            str(item.get("topic", "")),
            str(item.get("angle", "")),
            src_label,
            f"{int(src.get('views', 0)):,}",
        )
    console.print(table)


def _render_outlier_report(report: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    console.print(f"outlier report [bold]{report.get('id', '?')}[/]  quota_units={report.get('quota_units_used', 0)}")
    candidates = report.get("candidates") or []
    if not candidates:
        console.print("no outlier videos matched the filters")
        return
    table = Table(title="YouTube outlier candidates", show_header=True)
    for col in ("outlier", "views", "channel", "title", "video_id"):
        table.add_column(col)
    for cand in candidates:
        score = cand.get("outlier_score")
        table.add_row(
            f"{score:.1f}x" if isinstance(score, int | float) else "-",
            f"{int(cand.get('views', 0)):,}",
            str(cand.get("channel_title", "")),
            str(cand.get("title", "")),
            str(cand.get("video_id", "")),
        )
    console.print(table)


def _trends_suggest(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_trends_create(
                args.queries,
                per_query=args.per_query,
                min_views=args.min_views,
                shorts=args.shorts,
                max_topics=args.max_topics,
                channel_id=args.channel_id,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_trend_report(report)
    return 0


def _trends_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_trends_list()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "source", "queries", "suggestions", "quota", "created"),
        lambda row: (
            str(row.get("id", "")),
            str(row.get("source_provider", "")),
            ", ".join(row.get("queries") or []),
            str(row.get("suggestion_count", 0)),
            str(row.get("quota_units_used", 0)),
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _trends_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_trends_get(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_trend_report(report)
    return 0


def _trends_delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete trend report {args.report_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_trends_delete(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "report_id": args.report_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted trend report {args.report_id}"),
        args=args,
        quiet_value=args.report_id,
    )
    return 0


def _outliers_discover(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_outliers_create(
                args.queries,
                per_query=args.per_query,
                min_views=args.min_views,
                shorts=args.shorts,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_outlier_report(report)
    return 0


def _outliers_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_outliers_list()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "queries", "candidates", "quota", "created"),
        lambda row: (
            str(row.get("id", "")),
            ", ".join(row.get("queries") or []),
            str(row.get("candidate_count", 0)),
            str(row.get("quota_units_used", 0)),
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _outliers_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_outliers_get(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_outlier_report(report)
    return 0


def _outliers_delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete outlier report {args.report_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_outliers_delete(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "report_id": args.report_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted outlier report {args.report_id}"),
        args=args,
        quiet_value=args.report_id,
    )
    return 0


def _reference(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            meta = cli._client().intel_reference(args.video_url)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(meta)
        return 0
    console = cli._console()
    console.print(f"[bold]{meta.get('title', '?')}[/] ({meta.get('video_id', '?')})")
    console.print(
        f"channel: {meta.get('channel_title', '?')}  views={meta.get('views')}  "
        f"duration_s={meta.get('duration_s')}  quota_units={meta.get('quota_units_used')}"
    )
    for chapter in meta.get("chapters") or []:
        console.print(f"  {chapter.get('start_s', 0):>5}s  {chapter.get('title', '')}")
    return 0


def _quota(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().intel_quota()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    console = cli._console()
    console.print(
        f"day={data.get('utc_day')}  key_source={data.get('key_source') or 'unconfigured'}  "
        f"used={data.get('units_used')}  reserved={data.get('units_reserved')}  "
        f"left={data.get('units_left')}  daily_limit={data.get('daily_limit')}"
    )
    return 0


def _youtube_key_set(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    raw_key: str | None = None
    if args.key_file:
        try:
            raw_key = Path(args.key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            return _failed(ValueError(f"could not read key file: {exc}"))
    elif args.key_stdin:
        raw_key = sys.stdin.read().strip()
    elif args.from_env:
        raw_key = os.environ.get("VS_YOUTUBE_DATA_API_KEY", "").strip()
    elif cli_rails.is_interactive_tty(args):
        raw_key = getpass.getpass("YouTube Data API key: ").strip()
    else:
        return _failed(ValueError("pass --key-file, --key-stdin, or --from-env when running non-interactively"))

    if not raw_key:
        return _failed(ValueError("YouTube Data API key must not be empty"))

    with _quiet_http(as_json):
        try:
            cli._client().intel_youtube_key_set(raw_key)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"configured": True, "key_source": "tenant"}
    cli_output.emit(
        payload,
        lambda: cli._console().print("stored sealed tenant YouTube Data API key"),
        args=args,
    )
    return 0


def _youtube_key_clear(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm("Clear the stored tenant YouTube Data API key?", "clear"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_youtube_key_set(None)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"configured": False}
    cli_output.emit(
        payload,
        lambda: cli._console().print("cleared tenant YouTube Data API key"),
        args=args,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "intel",
        help="Trend and idea research from official APIs: trends, outliers, reference, quota, youtube-key",
    )

    trends = g.add_parser("trends", help="Suggest topics from official YouTube Data API search with source attribution")
    ts = trends.add_subparsers(dest="intel_trends_cmd", required=True)

    p = ts.add_parser("suggest", help="Run official-source topic and trend research (POST /v1/intel/trends)")
    p.add_argument("queries", nargs="+", metavar="QUERY", help="1-5 search queries")
    p.add_argument("--per-query", type=int, default=25, help="results per query (1-50, default 25)")
    p.add_argument("--min-views", type=int, default=10_000, help="minimum view count filter (default 10000)")
    p.add_argument("--shorts", default="include", choices=_SHORTS_CHOICES, help="Shorts filter (include|exclude|only)")
    p.add_argument("--max-topics", type=int, default=10, help="maximum topic suggestions returned (1-50, default 10)")
    p.add_argument("--channel-id", help="optional tenant channel profile UUID for forbidden/used topic filtering")
    p.set_defaults(func=_trends_suggest)

    p = ts.add_parser("list", help="List saved trend research reports (GET /v1/intel/trends)")
    p.set_defaults(func=_trends_list)

    p = ts.add_parser("show", help="Inspect one saved trend research report (GET /v1/intel/trends/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="trend report UUID")
    p.set_defaults(func=_trends_show)

    p = ts.add_parser("delete", help="Delete one saved trend research report (DELETE /v1/intel/trends/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="trend report UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_trends_delete)

    outliers = g.add_parser("outliers", help="Discover YouTube videos outperforming their channel median")
    osub = outliers.add_subparsers(dest="intel_outliers_cmd", required=True)

    p = osub.add_parser("discover", help="Run YouTube outlier discovery (POST /v1/intel/outliers)")
    p.add_argument("queries", nargs="+", metavar="QUERY", help="1-5 search queries")
    p.add_argument("--per-query", type=int, default=25, help="results per query (1-50, default 25)")
    p.add_argument("--min-views", type=int, default=100_000, help="minimum view count filter (default 100000)")
    p.add_argument("--shorts", default="include", choices=_SHORTS_CHOICES, help="Shorts filter (include|exclude|only)")
    p.set_defaults(func=_outliers_discover)

    p = osub.add_parser("list", help="List saved outlier reports (GET /v1/intel/outliers)")
    p.set_defaults(func=_outliers_list)

    p = osub.add_parser("show", help="Inspect one saved outlier report (GET /v1/intel/outliers/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="outlier report UUID")
    p.set_defaults(func=_outliers_show)

    p = osub.add_parser("delete", help="Delete one saved outlier report (DELETE /v1/intel/outliers/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="outlier report UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_outliers_delete)

    p = g.add_parser("reference", help="Inspect one YouTube reference video's metadata and chapters")
    p.add_argument("video_url", metavar="URL_OR_ID", help="YouTube watch/youtu.be/Shorts URL or 11-character video ID")
    p.set_defaults(func=_reference)

    p = g.add_parser("quota", help="Show this tenant's daily YouTube Data API quota usage")
    p.set_defaults(func=_quota)

    yk = g.add_parser("youtube-key", help="Store or clear this tenant's sealed YouTube Data API key")
    yks = yk.add_subparsers(dest="intel_youtube_key_cmd", required=True)

    p = yks.add_parser("set", help="Store a tenant-owned YouTube Data API key (sealed at rest)")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--key-file", metavar="FILE", help="read the API key from a file")
    src.add_argument("--key-stdin", action="store_true", help="read the API key from stdin")
    src.add_argument("--from-env", action="store_true", help="read the API key from VS_YOUTUBE_DATA_API_KEY")
    p.set_defaults(func=_youtube_key_set)

    p = yks.add_parser("clear", help="Clear the stored tenant YouTube Data API key")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_youtube_key_clear)
