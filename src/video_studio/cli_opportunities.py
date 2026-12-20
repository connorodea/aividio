"""`video-studio opportunities`: opportunity ranker and format cost envelopes (VS-15-008).

Every command calls the real HTTP API via ``Client`` — no local DB shortcuts. Supports ``--json``
(one valid JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY, and
exits non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_MODE_CHOICES = ("programmatic", "generative", "hybrid")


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


def _render_envelope(env: dict[str, Any]) -> None:
    from video_studio import cli

    console = cli._console()
    budget = f"  max_budget=${env['max_budget_usd']:.2f}" if env.get("max_budget_usd") is not None else ""
    pref = f"  preferred={env['preferred_mode']}" if env.get("preferred_mode") else ""
    p_min = float(env.get("programmatic_min_usd", 0))
    p_max = float(env.get("programmatic_max_usd", 0))
    g_min = float(env.get("generative_min_usd", 0))
    g_max = float(env.get("generative_max_usd", 0))
    console.print(
        f"[bold]{env.get('format', '?')}[/]  "
        f"programmatic=${p_min:.2f}-${p_max:.2f}  "
        f"generative=${g_min:.2f}-${g_max:.2f}"
        f"{pref}{budget}"
    )


def _render_opportunity_report(report: dict[str, Any]) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    ranked = report.get("ranked") or []
    unranked = report.get("unranked") or []
    console.print(
        f"opportunity report [bold]{report.get('id', '?')}[/]  "
        f"provider={report.get('provider', '?')}  "
        f"ranked={len(ranked)}  unranked={len(unranked)}  "
        f"input_hash={str(report.get('input_hash', ''))[:12]}"
    )
    if ranked:
        table = Table(title="Ranked opportunities", show_header=True)
        for col in ("rank", "score", "topic", "format", "outlier", "comp", "season", "suit", "effort", "confidence"):
            table.add_column(col)
        for item in ranked:
            effort = item.get("estimated_effort") or {}
            conf = item.get("confidence") or {}
            table.add_row(
                str(item.get("rank", "")),
                f"{float(item.get('overall_score', 0)):.1f}",
                str(item.get("topic", "")),
                str(item.get("format", "")),
                f"{float(item.get('outlier_score', 0)):.2f}x (n={item.get('comparable_count', 0)})",
                f"{float(item.get('competition_score', 0)):.2f}",
                f"{float(item.get('seasonality_score', 0)):.2f}",
                f"{float(item.get('production_suitability_score', 0)):.2f}",
                f"{effort.get('effort_tier', '?')} (${float(effort.get('estimated_total_cost_usd', 0)):.2f})",
                f"{conf.get('level', '?')} ({float(conf.get('score', 0)):.2f})",
            )
        console.print(table)
    else:
        console.print("no ranked opportunities")

    if unranked:
        ut = Table(title="Unranked candidates", show_header=True)
        for col in ("topic", "format", "reason", "outlier", "n"):
            ut.add_column(col)
        for item in unranked:
            osc = item.get("outlier_score")
            ut.add_row(
                str(item.get("topic", "")),
                str(item.get("format", "")),
                str(item.get("reason", "")),
                f"{osc:.2f}x" if isinstance(osc, int | float) else "-",
                str(item.get("comparable_count", 0)),
            )
        console.print(ut)


def _envelopes_set(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            env = cli._client().intel_format_envelope_upsert(
                args.format_name,
                programmatic_min_usd=args.prog_min,
                programmatic_max_usd=args.prog_max,
                generative_min_usd=args.gen_min,
                generative_max_usd=args.gen_max,
                preferred_mode=args.preferred_mode,
                max_budget_usd=args.max_budget,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(env)
        return 0
    _render_envelope(env)
    return 0


def _envelopes_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_format_envelopes_list()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("format", "programmatic", "generative", "preferred", "max_budget"),
        lambda row: (
            str(row.get("format", "")),
            f"${float(row.get('programmatic_min_usd', 0)):.2f}-${float(row.get('programmatic_max_usd', 0)):.2f}",
            f"${float(row.get('generative_min_usd', 0)):.2f}-${float(row.get('generative_max_usd', 0)):.2f}",
            str(row.get("preferred_mode") or "-"),
            f"${float(row['max_budget_usd']):.2f}" if row.get("max_budget_usd") is not None else "-",
        ),
        id_key="format",
        args=args,
    )
    return 0


def _envelopes_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            env = cli._client().intel_format_envelope_get(args.format_name)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(env)
        return 0
    _render_envelope(env)
    return 0


def _envelopes_delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete format cost envelope {args.format_name!r}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_format_envelope_delete(args.format_name)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "format": args.format_name}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted format cost envelope {args.format_name}"),
        args=args,
        quiet_value=args.format_name,
    )
    return 0


def _read_rank_payload(args: argparse.Namespace) -> dict[str, Any]:
    if args.input_stdin:
        raw_text = sys.stdin.read()
    elif args.input_file:
        raw_text = Path(args.input_file).read_text(encoding="utf-8")
    else:
        raise ValueError("pass --input FILE or --input-stdin with a JSON ranking payload")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("ranking input JSON must be an object containing a 'candidates' array")
    return parsed


def _rank(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    try:
        payload = _read_rank_payload(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return _failed(exc)

    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return _failed(ValueError("ranking input must include a non-empty 'candidates' list"))

    channel_id = args.channel_id if args.channel_id is not None else payload.get("channel_id")
    use_offline = bool(args.use_offline_provider or payload.get("use_offline_provider", False))

    with _quiet_http(as_json):
        try:
            report = cli._client().intel_opportunities_rank(
                candidates,
                comparable_videos=payload.get("comparable_videos") or [],
                format_envelopes=payload.get("format_envelopes") or [],
                channel_id=channel_id,
                use_offline_provider=use_offline,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_opportunity_report(report)
    return 0


def _list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_opportunities_list()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "provider", "ranked", "unranked", "input_hash", "created"),
        lambda row: (
            str(row.get("id", "")),
            str(row.get("provider", "")),
            str(row.get("ranked_count", 0)),
            str(row.get("unranked_count", 0)),
            str(row.get("input_hash", ""))[:12],
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_opportunities_get(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_opportunity_report(report)
    return 0


def _delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete opportunity report {args.report_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_opportunities_delete(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "report_id": args.report_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted opportunity report {args.report_id}"),
        args=args,
        quiet_value=args.report_id,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "opportunities",
        help="Rank video opportunities by outlier score, competition, seasonality, and format cost envelopes",
    )

    p = g.add_parser("rank", help="Score and rank candidates from a JSON payload (POST /v1/intel/opportunities/rank)")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", dest="input_file", metavar="FILE", help="path to JSON ranking payload file")
    src.add_argument("--input-stdin", action="store_true", help="read JSON ranking payload from stdin")
    p.add_argument("--channel-id", help="optional tenant channel profile UUID for default audience")
    p.add_argument(
        "--use-offline-provider",
        action="store_true",
        help="fill missing demand series / comparable videos with the deterministic offline hash provider",
    )
    p.set_defaults(func=_rank)

    p = g.add_parser("list", help="List saved opportunity ranking reports (GET /v1/intel/opportunities)")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Inspect one saved opportunity ranking report (GET /v1/intel/opportunities/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="opportunity report UUID")
    p.set_defaults(func=_show)

    p = g.add_parser("delete", help="Delete one saved opportunity ranking report (DELETE /v1/intel/opportunities/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="opportunity report UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_delete)

    env_group = g.add_parser("envelopes", help="Manage declared programmatic and generative cost envelopes per format")
    es = env_group.add_subparsers(dest="opportunities_envelopes_cmd", required=True)

    p = es.add_parser("set", help="Declare or update a format cost envelope (PUT /v1/intel/format-envelopes/{format})")
    p.add_argument("format_name", metavar="FORMAT", help="format identifier (e.g. illustrated-explainer)")
    p.add_argument("--prog-min", type=float, required=True, metavar="USD", help="minimum programmatic cost (USD)")
    p.add_argument("--prog-max", type=float, required=True, metavar="USD", help="maximum programmatic cost (USD)")
    p.add_argument("--gen-min", type=float, required=True, metavar="USD", help="minimum generative cost (USD)")
    p.add_argument("--gen-max", type=float, required=True, metavar="USD", help="maximum generative cost (USD)")
    p.add_argument("--preferred-mode", choices=_MODE_CHOICES, default=None, help="optional preferred production mode")
    p.add_argument("--max-budget", type=float, default=None, metavar="USD", help="optional per-video budget ceiling")
    p.set_defaults(func=_envelopes_set)

    p = es.add_parser("list", help="List declared format cost envelopes (GET /v1/intel/format-envelopes)")
    p.set_defaults(func=_envelopes_list)

    p = es.add_parser("show", help="Inspect one format cost envelope (GET /v1/intel/format-envelopes/{format})")
    p.add_argument("format_name", metavar="FORMAT", help="format identifier")
    p.set_defaults(func=_envelopes_show)

    p = es.add_parser("delete", help="Delete one format cost envelope (DELETE /v1/intel/format-envelopes/{format})")
    p.add_argument("format_name", metavar="FORMAT", help="format identifier")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_envelopes_delete)
