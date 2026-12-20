"""`video-studio post-analytics stats | show | sync | bind | list-experiment | sync-experiment` (VS-09-002):
pull YouTube, TikTok, and Instagram post analytics into A/B experiments and per-post stats over the HTTP API.

Live external pulls require explicit `--yes` (or `--dry-run` to preview targets without calling platform APIs).
Every subcommand supports `--json` / `--format json|jsonl`, never prompts in non-TTY mode, and returns
semantic non-zero exit codes on error.
"""

from __future__ import annotations

import argparse
from datetime import date

PLATFORMS = ("youtube", "tiktok", "instagram")
VARIANTS = ("A", "B", "C", "D")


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


def _fmt_pct(val: float | None) -> str:
    return "n/a" if val is None else f"{val:.1%}"


def _fmt_watch(val: float | None) -> str:
    return "n/a" if val is None else f"{val:.1f}s"


def _stats(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().post_analytics(days=args.days, platform=args.platform)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        totals = out.get("totals") or {}
        console.print(
            f"Post analytics (last {out.get('window_days', args.days)}d): "
            f"{totals.get('views', 0)} views, {totals.get('watch_seconds', 0.0):.1f}s watch, "
            f"{totals.get('likes', 0)} likes, engagement {_fmt_pct(totals.get('engagement_rate'))}, "
            f"CTR {_fmt_pct(totals.get('ctr'))}"
        )
        t = Table(title="Published posts")
        for col in ("publication", "platform", "variant", "views", "watch s", "likes", "engagement", "ctr"):
            t.add_column(col)
        for p in out.get("posts") or []:
            t.add_row(
                str(p["publication_id"]),
                str(p["platform"]),
                str(p.get("variant_key") or ""),
                str(p.get("views", 0)),
                f"{float(p.get('watch_seconds', 0.0)):.1f}",
                str(p.get("likes", 0)),
                _fmt_pct(p.get("engagement_rate")),
                _fmt_pct(p.get("ctr")),
            )
        console.print(t)

    cli_output.emit(out, _render_human, args=args)
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().post_analytics_item(args.publication_id, days=args.days)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        totals = out.get("totals") or {}
        console.print(
            f"{out['platform']} post [magenta]{out['publication_id']}[/] "
            f"({out.get('external_post_id') or 'unlinked'}): "
            f"{totals.get('views', 0)} views, {totals.get('watch_seconds', 0.0):.1f}s watch, "
            f"avg {_fmt_watch(totals.get('avg_watch_s'))}, "
            f"engagement {_fmt_pct(totals.get('engagement_rate'))}, CTR {_fmt_pct(totals.get('ctr'))}"
        )
        t = Table(title="Daily metrics")
        for col in ("date", "views", "watch s", "likes", "comments", "shares", "impressions", "ctr"):
            t.add_column(col)
        for row in out.get("daily") or []:
            t.add_row(
                str(row["date"]),
                str(row.get("views", 0)),
                f"{float(row.get('watch_seconds', 0.0)):.1f}",
                str(row.get("likes", 0)),
                str(row.get("comments", 0)),
                str(row.get("shares", 0)),
                "" if row.get("impressions") is None else str(row["impressions"]),
                _fmt_pct(row.get("ctr")),
            )
        console.print(t)

    cli_output.emit(out, _render_human, args=args, quiet_value=str(out["publication_id"]))
    return 0


def _build_sync_body(args: argparse.Namespace, *, include_pub: bool = False) -> dict:
    body: dict[str, object] = {
        "days": args.days,
        "approve_live_pull": bool(args.yes and not args.dry_run),
        "dry_run": bool(args.dry_run),
        "partial_ok": not bool(args.fail_fast),
    }
    if args.start_date:
        body["start_date"] = args.start_date
    if args.end_date:
        body["end_date"] = args.end_date
    if args.platform:
        body["platform"] = args.platform
    if include_pub and args.publication_id:
        body["publication_id"] = args.publication_id
    return body


def _print_sync_result(out: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    mode = "dry-run preview" if out.get("dry_run") else "sync"
    console.print(
        f"Post analytics {mode} ({out.get('start_date')} .. {out.get('end_date')}): "
        f"targeted={out.get('targeted_count', 0)}, synced={out.get('synced_count', 0)}, "
        f"failed={out.get('failed_count', 0)}"
    )
    rows = out.get("targets") if out.get("dry_run") else out.get("outcomes")
    if rows:
        t = Table(title="Targets" if out.get("dry_run") else "Sync outcomes")
        if out.get("dry_run"):
            for col in ("publication", "platform", "external id", "variant", "credentials"):
                t.add_column(col)
            for item in rows:
                t.add_row(
                    str(item["publication_id"]),
                    str(item["platform"]),
                    str(item.get("external_post_id") or ""),
                    str(item.get("variant_key") or ""),
                    "ready" if item.get("credential_configured") else "missing",
                )
        else:
            for col in ("publication", "platform", "variant", "status", "days", "error"):
                t.add_column(col)
            for item in rows:
                t.add_row(
                    str(item["publication_id"]),
                    str(item["platform"]),
                    str(item.get("variant_key") or ""),
                    "ok" if item.get("ok") else "failed",
                    str(item.get("synced_days", 0)),
                    str(item.get("error") or ""),
                )
        console.print(t)


def _sync(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.dry_run and not args.yes:
        return _usage(
            "pass --yes to approve calling external platform analytics APIs, or --dry-run to preview targets",
            args,
        )
    body = _build_sync_body(args, include_pub=True)
    try:
        out = cli._client().sync_post_analytics(body)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(out, lambda: _print_sync_result(out), args=args)
    return 0


def _bind(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().bind_experiment_publication(
            args.experiment_id,
            {"publication_id": args.publication, "variant": args.variant},
        )
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(
        out,
        lambda: cli._console().print(
            f"Bound {out['platform']} publication [magenta]{out['publication_id']}[/] "
            f"to experiment [magenta]{out['experiment_id']}[/] variant {out['variant_key']}"
        ),
        args=args,
        quiet_value=str(out["publication_id"]),
    )
    return 0


def _list_experiment(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out = cli._client().experiment_publications(args.experiment_id)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        console = cli._console()
        t = Table(title=f"Experiment {out['experiment_id']} publications")
        for col in ("publication", "variant", "platform", "views", "watch s", "likes", "ctr", "last synced"):
            t.add_column(col)
        for p in out.get("publications") or []:
            t.add_row(
                str(p["publication_id"]),
                str(p.get("variant_key") or ""),
                str(p["platform"]),
                str(p.get("views", 0)),
                f"{float(p.get('watch_seconds', 0.0)):.1f}",
                str(p.get("likes", 0)),
                _fmt_pct(p.get("ctr")),
                str(p.get("last_synced_at") or ""),
            )
        console.print(t)

    cli_output.emit(out, _render_human, args=args, quiet_value=str(out["experiment_id"]))
    return 0


def _sync_experiment(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.dry_run and not args.yes:
        return _usage(
            "pass --yes to approve calling external platform analytics APIs for this experiment, "
            "or --dry-run to preview targets",
            args,
        )
    body = _build_sync_body(args, include_pub=False)
    try:
        out = cli._client().sync_experiment_analytics(args.experiment_id, body)
    except ClientError as exc:
        return _failed(exc, args)

    def _render_human() -> None:
        _print_sync_result(out)
        exp = out.get("experiment") or {}
        res = exp.get("results") or {}
        if res:
            from video_studio import cli

            winner = res.get("winner")
            msg = f"winner: {winner} (p={res.get('p', 0):.4f})" if winner else f"winner: none ({res.get('reason')})"
            cli._console().print(msg)

    cli_output.emit(out, _render_human, args=args, quiet_value=str(out.get("experiment_id", args.experiment_id)))
    return 0


def _add_sync_flags(p: argparse.ArgumentParser, *, include_pub: bool = False) -> None:
    p.add_argument("--days", type=int, default=30, help="lookback window in days when --start-date is omitted (1-365)")
    p.add_argument("--start-date", type=_iso_date, help="inclusive UTC start date (YYYY-MM-DD)")
    p.add_argument("--end-date", type=_iso_date, help="inclusive UTC end date (YYYY-MM-DD)")
    p.add_argument("--platform", choices=PLATFORMS, help="only sync posts on this platform")
    if include_pub:
        p.add_argument("--publication-id", help="only sync one publication UUID")
    p.add_argument("--dry-run", action="store_true", help="preview sync targets without calling external platform APIs")
    p.add_argument("--yes", action="store_true", help="approve live calls to external platform analytics APIs")
    p.add_argument("--fail-fast", action="store_true", help="abort immediately on the first platform error")


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "post-analytics",
        help="Pull YouTube, TikTok, and Instagram post metrics into A/B experiments and stats",
    )
    psub = p.add_subparsers(dest="pa_cmd", required=True)

    s = psub.add_parser("stats", help="Show per-post views, watch time, engagement, and honest CTR")
    s.add_argument("--days", type=int, default=30, help="lookback window in days (1-365)")
    s.add_argument("--platform", choices=PLATFORMS, help="filter to one platform")
    s.set_defaults(func=_stats)

    sh = psub.add_parser("show", help="Show aggregated and daily metrics for one published post")
    sh.add_argument("publication_id", help="publication UUID")
    sh.add_argument("--days", type=int, default=30, help="lookback window in days (1-365)")
    sh.set_defaults(func=_show)

    sy = psub.add_parser("sync", help="Pull daily post metrics from connected platforms (requires --yes or --dry-run)")
    _add_sync_flags(sy, include_pub=True)
    sy.set_defaults(func=_sync)

    bd = psub.add_parser("bind", help="Bind a published post to an A/B experiment variant")
    bd.add_argument("experiment_id", help="experiment UUID")
    bd.add_argument("--publication", required=True, help="publication UUID")
    bd.add_argument("--variant", required=True, choices=VARIANTS, help="experiment variant key (A-D)")
    bd.set_defaults(func=_bind)

    le = psub.add_parser("list-experiment", help="List published posts linked to an experiment and their metrics")
    le.add_argument("experiment_id", help="experiment UUID")
    le.set_defaults(func=_list_experiment)

    se = psub.add_parser(
        "sync-experiment",
        help="Pull platform metrics for an experiment's published variants into A/B observations",
    )
    se.add_argument("experiment_id", help="experiment UUID")
    _add_sync_flags(se, include_pub=False)
    se.set_defaults(func=_sync_experiment)
