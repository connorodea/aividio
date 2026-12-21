"""`video-studio clips search | fetch | list | takedown | policy | plan`: internet clip sourcing & fair-use guardrails.

Extends the built-in `video-studio clips` command without breaking `video-studio clips <srt>`
or `video-studio clips suggest`. Every command calls the live HTTP API via ``Client``, supports
``--json`` (one JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY,
and returns non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import logging
from contextlib import contextmanager

import httpx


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


def _emit(data: object, args: argparse.Namespace) -> None:
    from video_studio import cli, cli_output

    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return
    cli._console().print_json(json.dumps(data))


# ---------- Handlers ----------


def _search(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    sources = [s.strip() for s in args.sources.split(",") if s.strip()] if args.sources else None
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_sources_search(
                args.query,
                sources=sources,
                web_urls=args.web_url or None,
                cc_only=args.cc_only,
                limit=args.limit,
                include_blocked=args.include_blocked,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    candidates = data.get("candidates") or []
    t = Table(title=f"Clip candidates for {args.query!r} ({len(candidates)})")
    for col in ("score", "mode", "license", "platform", "channel", "title", "url"):
        t.add_column(col, overflow="fold")
    for c in candidates:
        t.add_row(
            f"{float(c.get('total_score') or 0.0):.2f}",
            str(c.get("use_mode") or ""),
            str(c.get("license_detected") or ""),
            str(c.get("platform") or ""),
            str(c.get("channel_owner") or ""),
            str(c.get("title") or "")[:60],
            str(c.get("source_url") or ""),
        )
    cli._console().print(t)
    return 0


def _fetch(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    in_ms = args.in_ms if args.in_ms is not None else round((args.in_s or 0.0) * 1000)
    out_ms = args.out_ms if args.out_ms is not None else round((args.out_s if args.out_s is not None else 8.0) * 1000)
    if out_ms <= in_ms:
        cli_output.emit_usage_error("segment out must be greater than segment in", json_mode=as_json)
        return cli_output.EXIT_USAGE

    with _quiet_http(as_json):
        try:
            data = cli._client().clip_sources_fetch(
                args.url,
                segment_in_ms=in_ms,
                segment_out_ms=out_ms,
                platform=args.platform,
                channel_owner=args.channel,
                title=args.title,
                license_detected=args.license,
                source_duration_ms=args.source_duration_ms,
                has_real_person=args.has_real_person,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_sources_list(
                use_mode=args.use_mode,
                platform=args.platform,
                include_taken_down=args.include_taken_down,
                limit=args.limit,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    clips = data.get("clips") or []
    t = Table(title=f"Sourced Clips ({len(clips)})")
    for col in ("id", "mode", "license", "len", "platform", "channel", "taken_down", "title"):
        t.add_column(col, overflow="fold")
    for c in clips:
        t.add_row(
            str(c.get("id") or ""),
            str(c.get("use_mode") or ""),
            str(c.get("license_detected") or ""),
            f"{int(c.get('duration_ms') or 0) / 1000:.1f}s",
            str(c.get("platform") or ""),
            str(c.get("channel_owner") or ""),
            "yes" if c.get("taken_down") else "no",
            str(c.get("title") or "")[:50],
        )
    cli._console().print(t)
    return 0


def _takedown(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not any((args.clip_id, args.url, args.domain, args.channel)):
        cli_output.emit_usage_error(
            "pass at least one of --clip-id, --url, --domain, or --channel",
            json_mode=as_json,
        )
        return cli_output.EXIT_USAGE
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_sources_takedown(
                reason=args.reason,
                clip_id=args.clip_id,
                source_url=args.url,
                domain=args.domain,
                channel_owner=args.channel,
                claimant=args.claimant,
                block_future=not args.no_block_future,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _policy_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_policy_get()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _policy_set(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    patch: dict[str, object] = {}
    if args.max_excerpt_seconds is not None:
        patch["max_excerpt_seconds"] = args.max_excerpt_seconds
    if args.max_unlicensed_ratio is not None:
        patch["max_unlicensed_ratio"] = args.max_unlicensed_ratio
    if args.max_source_coverage_ratio is not None:
        patch["max_source_coverage_ratio"] = args.max_source_coverage_ratio
    if args.require_commentary is not None:
        patch["require_commentary_overlay"] = args.require_commentary
    if args.require_attribution is not None:
        patch["require_attribution_overlay"] = args.require_attribution
    if args.block_full_reposts is not None:
        patch["block_full_length_reposts"] = args.block_full_reposts
    if args.block_music_only is not None:
        patch["block_music_only"] = args.block_music_only
    if args.allow_web_fallback is not None:
        patch["allow_web_video_fallback"] = args.allow_web_fallback
    if args.human_approval_required is not None:
        patch["human_approval_required"] = args.human_approval_required
    if not patch:
        cli_output.emit_usage_error("pass at least one policy setting flag to update", json_mode=as_json)
        return cli_output.EXIT_USAGE
    if args.reason:
        patch["reason"] = args.reason
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_policy_update(patch)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _policy_audit(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_policy_audit(limit=args.limit)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _plan_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    sources = [s.strip() for s in args.sources.split(",") if s.strip()] if args.sources else None
    with _quiet_http(as_json):
        try:
            if args.trend_report_id or args.realtime:
                data = cli._client().clip_plan_realtime(
                    trend_report_id=args.trend_report_id,
                    breaking_topic=args.topic,
                    suggestion_index=args.suggestion_index,
                    clip_ids=args.clip_id or None,
                    search_sources=sources,
                )
            else:
                if not args.topic:
                    cli_output.emit_usage_error("topic is required unless --trend-report-id is set", json_mode=as_json)
                    return cli_output.EXIT_USAGE
                data = cli._client().clip_plan_create(
                    topic=args.topic,
                    brief=args.brief or f"Transformative commentary video on {args.topic}",
                    clip_ids=args.clip_id or None,
                    search_sources=sources,
                    target_duration_ms=args.target_duration_ms,
                )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _plan_approve(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_plan_approve(
                args.plan_id,
                content_hash=args.content_hash,
                notes=args.notes or "",
                queue_render=args.queue_render,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


def _plan_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().clip_plans_list(limit=args.limit)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    _emit(data, args)
    return 0


# ---------- Subparser Builders ----------


def _build_subparsers() -> dict[str, argparse.ArgumentParser]:
    p_search = argparse.ArgumentParser(
        prog="video-studio clips search",
        description="Search official APIs and web sources for ranked clip candidates (POST /v1/clips/sources/search).",
    )
    p_search.add_argument("query", help="Topic, event, or keyword query")
    p_search.add_argument(
        "--sources",
        help="Comma-separated source adapters (youtube_cc,wikimedia,public_domain,internet_archive,pexels,pixabay,...)",
    )
    p_search.add_argument("--web-url", action="append", help="Optional public HTTPS web video page URL (repeatable)")
    p_search.add_argument("--cc-only", action="store_true", help="Only return licensed / Creative Commons / PD clips")
    p_search.add_argument("--limit", type=int, default=15, help="Maximum candidates (1-50, default 15)")
    p_search.add_argument("--include-blocked", action="store_true", help="Include blocked sources marked as blocked")
    p_search.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p_search.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_search.set_defaults(func=_search)

    p_fetch = argparse.ArgumentParser(
        prog="video-studio clips fetch",
        description="Fetch a bounded clip segment under SSRF, DRM, and fair-use guardrails (/v1/clips/sources/fetch).",
    )
    p_fetch.add_argument("url", help="Public HTTPS source video URL")
    p_fetch.add_argument("--in-s", type=float, default=None, help="Segment start in seconds (default 0)")
    p_fetch.add_argument("--out-s", type=float, default=None, help="Segment end in seconds (default 8)")
    p_fetch.add_argument("--in-ms", type=int, default=None, help="Segment start in milliseconds")
    p_fetch.add_argument("--out-ms", type=int, default=None, help="Segment end in milliseconds")
    p_fetch.add_argument("--platform", help="Source platform label (youtube, wikimedia_commons, nasa_gov, ...)")
    p_fetch.add_argument("--channel", help="Channel or rights-holder name for provenance and attribution")
    p_fetch.add_argument("--title", help="Clip title")
    p_fetch.add_argument(
        "--license",
        help="Detected license (cc-by, cc0, public_domain, licensed_stock, standard, unknown)",
    )
    p_fetch.add_argument("--source-duration-ms", type=int, help="Optional total source video duration in ms")
    p_fetch.add_argument("--has-real-person", action="store_true", help="Flag that clip depicts a real person")
    p_fetch.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p_fetch.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_fetch.set_defaults(func=_fetch)

    p_list = argparse.ArgumentParser(
        prog="video-studio clips list",
        description="List sourced internet clips in this tenant's library (GET /v1/clips/sources).",
    )
    p_list.add_argument("--use-mode", choices=("licensed", "fair_use_excerpt"), help="Filter by use mode")
    p_list.add_argument("--platform", help="Filter by platform")
    p_list.add_argument("--include-taken-down", action="store_true", help="Include clips removed by takedowns")
    p_list.add_argument("--limit", type=int, default=50, help="Maximum clips to return (1-200)")
    p_list.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p_list.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_list.set_defaults(func=_list)

    p_takedown = argparse.ArgumentParser(
        prog="video-studio clips takedown",
        description="Record a takedown, block future sourcing, and flag affected videos (/v1/clips/sources/takedown).",
    )
    p_takedown.add_argument("--clip-id", help="Sourced clip UUID to take down")
    p_takedown.add_argument("--url", help="Exact source URL to take down")
    p_takedown.add_argument("--domain", help="Source domain to take down")
    p_takedown.add_argument("--channel", help="Channel/owner name to take down")
    p_takedown.add_argument("--reason", required=True, help="Takedown reason (min 3 chars)")
    p_takedown.add_argument("--claimant", help="Optional claimant name or reference")
    p_takedown.add_argument("--no-block-future", action="store_true", help="Do not add source to blocked-source list")
    p_takedown.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p_takedown.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_takedown.set_defaults(func=_takedown)

    p_policy = argparse.ArgumentParser(
        prog="video-studio clips policy",
        description="Inspect or update tenant fair-use guardrail policy and audit log (/v1/clips/policy).",
    )
    p_policy.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p_policy.add_argument("--yes", action="store_true", help="Non-interactive mode")
    p_policy.set_defaults(func=_policy_show)
    pol_sub = p_policy.add_subparsers(dest="policy_action")

    ps_show = pol_sub.add_parser("show", help="Show current tenant fair-use guardrail policy")
    ps_show.add_argument("--yes", action="store_true")
    ps_show.add_argument("--json", action="store_true")
    ps_show.set_defaults(func=_policy_show)

    ps_set = pol_sub.add_parser("set", help="Update tenant fair-use guardrail limits (logged in audit trail)")
    ps_set.add_argument(
        "--max-excerpt-seconds", type=float, help="Max unlicensed excerpt duration in seconds (default 10)"
    )
    ps_set.add_argument(
        "--max-unlicensed-ratio", type=float, help="Max total unlicensed footage fraction 0..1 (default 0.30)"
    )
    ps_set.add_argument(
        "--max-source-coverage-ratio", type=float, help="Max fraction of source video 0.05..0.95 (default 0.50)"
    )
    ps_set.add_argument("--require-commentary", action=argparse.BooleanOptionalAction, default=None)
    ps_set.add_argument("--require-attribution", action=argparse.BooleanOptionalAction, default=None)
    ps_set.add_argument("--block-full-reposts", action=argparse.BooleanOptionalAction, default=None)
    ps_set.add_argument("--block-music-only", action=argparse.BooleanOptionalAction, default=None)
    ps_set.add_argument("--allow-web-fallback", action=argparse.BooleanOptionalAction, default=None)
    ps_set.add_argument("--human-approval-required", action=argparse.BooleanOptionalAction, default=None)
    ps_set.add_argument("--reason", default="", help="Audit reason for the policy change")
    ps_set.add_argument("--yes", action="store_true")
    ps_set.add_argument("--json", action="store_true")
    ps_set.set_defaults(func=_policy_set)

    ps_audit = pol_sub.add_parser("audit", help="Show immutable guardrail policy change audit log")
    ps_audit.add_argument("--limit", type=int, default=50)
    ps_audit.add_argument("--yes", action="store_true")
    ps_audit.add_argument("--json", action="store_true")
    ps_audit.set_defaults(func=_policy_audit)

    p_plan = argparse.ArgumentParser(
        prog="video-studio clips plan",
        description="Build, list, or approve clip-sourced commentary storyboard drafts (/v1/clips/plans).",
    )
    plan_sub = p_plan.add_subparsers(dest="plan_action", required=True)

    pl_create = plan_sub.add_parser("create", help="Create a storyboard draft from brief/topic or trend report")
    pl_create.add_argument("topic", nargs="?", help="Topic or breaking event title")
    pl_create.add_argument("--brief", help="Commentary brief")
    pl_create.add_argument("--clip-id", action="append", help="Sourced clip UUID to include (repeatable)")
    pl_create.add_argument("--sources", help="Comma-separated source adapters for clip search")
    pl_create.add_argument("--target-duration-ms", type=int, default=30_000)
    pl_create.add_argument("--trend-report-id", help="Trigger real-time draft from a saved trend report UUID")
    pl_create.add_argument("--realtime", action="store_true", help="Use real-time breaking-topic mode")
    pl_create.add_argument("--suggestion-index", type=int, default=0)
    pl_create.add_argument("--yes", action="store_true")
    pl_create.add_argument("--json", action="store_true")
    pl_create.set_defaults(func=_plan_create)

    pl_list = plan_sub.add_parser("list", help="List clip-sourced storyboard drafts")
    pl_list.add_argument("--limit", type=int, default=50)
    pl_list.add_argument("--yes", action="store_true")
    pl_list.add_argument("--json", action="store_true")
    pl_list.set_defaults(func=_plan_list)

    pl_approve = plan_sub.add_parser("approve", help="Approve a storyboard draft at the human approval gate")
    pl_approve.add_argument("plan_id", help="Storyboard plan UUID")
    pl_approve.add_argument("--hash", dest="content_hash", required=True, help="Draft content_hash")
    pl_approve.add_argument("--notes", default="")
    pl_approve.add_argument("--queue-render", action="store_true", help="Queue render job upon approval")
    pl_approve.add_argument("--yes", action="store_true")
    pl_approve.add_argument("--json", action="store_true")
    pl_approve.set_defaults(func=_plan_approve)

    return {
        "search": p_search,
        "fetch": p_fetch,
        "list": p_list,
        "takedown": p_takedown,
        "policy": p_policy,
        "plan": p_plan,
    }


def register(sub: argparse._SubParsersAction) -> None:
    """Attach `search | fetch | list | takedown | policy | plan` onto the existing `clips` command."""
    clips_parser = sub.choices.get("clips")
    if clips_parser is None:
        return
    sub_parsers = _build_subparsers()
    orig_parse_known = clips_parser.parse_known_args

    def _patched_parse_known(args=None, namespace=None):
        if args and args[0] in sub_parsers:
            return sub_parsers[args[0]].parse_known_args(args[1:], namespace)
        return orig_parse_known(args, namespace)

    clips_parser.parse_known_args = _patched_parse_known  # type: ignore[method-assign]
    clips_parser.epilog = (
        "HTTP API subcommands: video-studio clips search|fetch|list|takedown|policy|plan|suggest --help"
    )
