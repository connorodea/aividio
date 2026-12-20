"""CLI coverage for Fish Agent API, Catalog API, Clips API, and GraphQL API.

Registers:
- `video-studio fish-agent api-status | session | action | webhook-inbound | webhook-events
  | preview-page | preview-session | preview-feed`
- `video-studio research <topic>`
- `video-studio catalog models | types | show | make-like`
- `video-studio clip-suggest`
- `video-studio graphql`
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_DEFAULT_WEBHOOK_SECRET_ENV = "VS_FISH_WEBHOOK_SECRET"  # noqa: S105  (env var name, not a secret)


def _redact_token(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return value
    if len(value) <= 8:
        return "****"
    return f"****{value[-4:]}"


def _session_rows(data: dict[str, Any], *, show_token: bool) -> list[tuple[str, Any]]:
    rows: list[tuple[str, Any]] = []
    for key, value in data.items():
        if not show_token and "token" in key.lower():
            rows.append((key, _redact_token(value)))
        else:
            rows.append((key, value))
    return rows


def _resolve_webhook_secret(args: argparse.Namespace) -> str | None:
    if getattr(args, "secret_stdin", False):
        if getattr(args, "payload_file", None) == "-":
            raise ValueError("cannot combine --secret-stdin with --payload-file -")
        secret = sys.stdin.read().strip()
        if not secret:
            raise ValueError("--secret-stdin received an empty secret")
        return secret
    env_name = getattr(args, "webhook_secret_env", None)
    if env_name is not None:
        var = env_name.strip()
        if not var:
            raise ValueError("--webhook-secret-env must name an environment variable")
        secret = os.environ.get(var, "").strip()
        if not secret:
            raise ValueError(f"environment variable {var} is not set or empty")
        return secret
    if getattr(args, "webhook_secret", None) is not None:
        print(
            "warning: passing --webhook-secret in argv exposes it in process listings and shell history; "
            f"prefer --secret-stdin, --webhook-secret-env, or {_DEFAULT_WEBHOOK_SECRET_ENV}",
            file=sys.stderr,
        )
        return args.webhook_secret
    if getattr(args, "signature", None):
        return None
    return os.environ.get(_DEFAULT_WEBHOOK_SECRET_ENV, "").strip() or None


def _emit_json(data: object) -> None:
    """Write one machine-readable JSON document to stdout and nothing else."""
    print(json.dumps(data, ensure_ascii=False))


def _fail(message: str, code: int = 1) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


def _read_text_source(path_str: str, label: str) -> str:
    if path_str == "-":
        return sys.stdin.read()
    path = Path(path_str).expanduser()
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read {label} {path}: {exc}") from exc


def _load_json_object(inline: str | None, file_path: str | None, label: str) -> dict[str, Any] | None:
    if inline is not None and file_path is not None:
        raise ValueError(f"give at most one of --{label} or --{label}-file")
    if inline is None and file_path is None:
        return None
    raw = inline if inline is not None else _read_text_source(file_path, f"{label} file")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} JSON must be an object")
    return parsed


def _load_json_list(inline: str | None, file_path: str | None, label: str) -> list[dict[str, Any]]:
    raw = inline if inline is not None else _read_text_source(file_path or "", f"{label} file")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON: {exc}") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        raise ValueError(f"{label} JSON must be an array of objects")
    return parsed


def _kv_table(title: str, rows: list[tuple[str, Any]]):
    from rich.table import Table

    table = Table(title=title, show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    for key, value in rows:
        table.add_row(str(key), "" if value is None else str(value))
    return table


# ---------- fish_agent_api.py ----------


def _fish_api_status(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().fish_agent_status()
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    meta_rows = [
        ("configured", data.get("configured")),
        ("agent_id", data.get("agent_id")),
        ("voice_id", data.get("voice_id")),
        ("tts_model", data.get("tts_model")),
        ("webhook_secret_configured", data.get("webhook_secret_configured")),
        ("studio_base_url", data.get("studio_base_url")),
        ("inbound_webhook_url", data.get("inbound_webhook_url")),
        ("events_webhook_url", data.get("events_webhook_url")),
        ("action_webhook_url", data.get("action_webhook_url")),
        ("whatsapp_webhook_callback_url", data.get("whatsapp_webhook_callback_url")),
    ]
    console.print(_kv_table("Fish Agent API Status", meta_rows))
    actions = data.get("actions") or []
    table = Table(title=f"Studio Voice Actions ({len(actions)})")
    for col in ("name", "paid", "confirm", "description"):
        table.add_column(col)
    for item in actions:
        table.add_row(
            str(item.get("name", "")),
            "yes" if item.get("paid") else "no",
            "yes" if item.get("needs_confirmation") else "no",
            str(item.get("description", "")),
        )
    console.print(table)
    return 0


def _fish_session(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().fish_agent_session(client_timezone=args.timezone, agent_id=args.agent_id)
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    rows = _session_rows(data, show_token=bool(getattr(args, "show_token", False)))
    cli._console().print(_kv_table("Fish Agent Session", rows))
    return 0


def _fish_action(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        arguments = _load_json_object(args.args, args.args_file, "args")
    except ValueError as exc:
        return _fail(str(exc), code=2)
    confirm = bool(args.confirm or args.yes)
    try:
        data = cli._client().fish_agent_action(args.action, arguments=arguments, confirm=confirm)
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(f"action [bold]{data.get('action', args.action)}[/] ok={data.get('ok')}")
    console.print_json(json.dumps(data.get("result"), ensure_ascii=False))
    return 0


def _research(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().research(args.topic, mode=args.mode)
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(f"[bold]{data.get('title', args.topic)}[/]  (mode: {data.get('mode_used', args.mode)})")
    if data.get("summary"):
        console.print(data["summary"], markup=False, highlight=False)
    for point in data.get("key_points") or []:
        console.print(f"  - {point}", markup=False, highlight=False)
    if angles := data.get("suggested_angles") or []:
        console.print("Suggested angles:")
        for angle in angles:
            console.print(f"  * {angle}", markup=False, highlight=False)
    if sources := data.get("sources") or []:
        table = Table(title="Sources")
        for col in ("id", "kind", "year", "title", "url"):
            table.add_column(col)
        for src in sources:
            table.add_row(
                str(src.get("id", "")),
                str(src.get("kind", "")),
                "" if src.get("year") is None else str(src.get("year")),
                str(src.get("title", "")),
                str(src.get("url", "")),
            )
        console.print(table)
    if data.get("disclaimer"):
        console.print(f"Disclaimer: {data['disclaimer']}", markup=False, highlight=False)
    return 0


def _fish_webhook_inbound(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        webhook_secret = _resolve_webhook_secret(args)
        payload = _load_json_object(args.payload, args.payload_file, "payload") or {}
    except ValueError as exc:
        return _fail(str(exc), code=2)
    for key, attr in (
        ("from_number", "from_number"),
        ("to_number", "to_number"),
        ("channel", "channel"),
        ("session_id", "session_id"),
    ):
        val = getattr(args, attr)
        if val is not None:
            payload[key] = val
    try:
        data = cli._client().fish_agent_webhook_inbound(
            payload,
            signature=args.signature,
            webhook_secret=webhook_secret,
        )
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    dyn = data.get("dynamic_variables") or {}
    cli._console().print(_kv_table("Inbound Webhook Response", list(dyn.items())))
    return 0


def _fish_webhook_events(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        webhook_secret = _resolve_webhook_secret(args)
        payload = _load_json_object(args.payload, args.payload_file, "payload") or {}
    except ValueError as exc:
        return _fail(str(exc), code=2)
    for key, attr in (
        ("event_id", "event_id"),
        ("event_type", "event_type"),
        ("session_id", "session_id"),
        ("channel", "channel"),
    ):
        val = getattr(args, attr)
        if val is not None:
            payload[key] = val
    try:
        data = cli._client().fish_agent_webhook_events(
            payload,
            signature=args.signature,
            webhook_secret=webhook_secret,
        )
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print(_kv_table("Events Webhook Response", list(data.items())))
    return 0


def _fish_preview_page(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().fish_agent_preview_page()
    except ClientError as exc:
        return _fail(str(exc))
    saved_to: str | None = None
    if args.out:
        dest = Path(args.out).expanduser()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(data.get("html", ""), encoding="utf-8")
        except OSError as exc:
            return _fail(f"cannot write {dest}: {exc}")
        saved_to = str(dest)
    if args.json:
        out = dict(data)
        if saved_to is not None:
            out["saved_to"] = saved_to
        _emit_json(out)
        return 0
    rows = [
        ("status_code", data.get("status_code")),
        ("content_type", data.get("content_type")),
        ("auto_connected", data.get("auto_connected")),
        ("csrf_token_present", bool(data.get("csrf_token"))),
        ("html_bytes", len((data.get("html") or "").encode("utf-8"))),
    ]
    if saved_to is not None:
        rows.append(("saved_to", saved_to))
    cli._console().print(_kv_table("Fish Agent Preview Page", rows))
    return 0


def _fish_preview_session(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().fish_agent_preview_session(
            client_timezone=args.timezone,
            agent_id=args.agent_id,
            csrf_token=args.csrf,
            cookie=args.cookie,
        )
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    rows = _session_rows(data, show_token=bool(getattr(args, "show_token", False)))
    cli._console().print(_kv_table("Fish Agent Preview Session", rows))
    return 0


def _fish_preview_feed(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().fish_agent_preview_feed(csrf_token=args.csrf, cookie=args.cookie)
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(f"mode: [bold]{data.get('mode', '')}[/]")
    jobs = data.get("jobs") or []
    jt = Table(title=f"Preview Jobs ({len(jobs)})")
    for col in ("id", "status", "template", "topic", "output_url"):
        jt.add_column(col)
    for j in jobs:
        jt.add_row(
            str(j.get("id", ""))[:8],
            str(j.get("status", "")),
            str(j.get("template", "")),
            str(j.get("topic", ""))[:40],
            str(j.get("output_url") or ""),
        )
    console.print(jt)
    drafts = data.get("drafts") or []
    dt = Table(title=f"Preview Drafts ({len(drafts)})")
    for col in ("id", "title", "job_id"):
        dt.add_column(col)
    for d in drafts:
        dt.add_row(str(d.get("id", ""))[:8], str(d.get("title", ""))[:50], str(d.get("job_id") or ""))
    console.print(dt)
    return 0


# ---------- catalog_api.py ----------


def _catalog_models(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        models = cli._client().catalog_models()
    except ClientError as exc:
        return _fail(str(exc))
    if args.wired_only:
        models = [m for m in models if m.get("wired")]
    if args.json:
        _emit_json(models)
        return 0
    table = Table(title=f"Catalog Models ({len(models)})")
    for col in ("id", "name", "vendor", "kind", "wired", "strengths"):
        table.add_column(col)
    for row in models:
        table.add_row(
            str(row.get("id", "")),
            str(row.get("name", "")),
            str(row.get("vendor", "")),
            str(row.get("kind", "")),
            "yes" if row.get("wired") else "no",
            str(row.get("strengths", "")),
        )
    cli._console().print(table)
    return 0


def _catalog_types(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        types = cli._client().catalog_types()
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(types)
        return 0
    table = Table(title=f"Catalog Video Types ({len(types)})")
    for col in ("id", "name", "default_template", "templates", "description"):
        table.add_column(col)
    for row in types:
        tpls = ", ".join(str(t) for t in (row.get("templates") or []))
        table.add_row(
            str(row.get("id", "")),
            str(row.get("name", "")),
            str(row.get("default_template", "")),
            tpls,
            str(row.get("description", "")),
        )
    cli._console().print(table)
    return 0


def _catalog_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        detail = cli._client().catalog_type(args.type_id)
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(detail)
        return 0
    console = cli._console()
    console.print(f"[bold]{detail.get('name', '')}[/]  ({detail.get('id', '')})")
    console.print(str(detail.get("description", "")), markup=False, highlight=False)
    templates = detail.get("templates") or []
    looks = ", ".join(
        f"{t.get('name', t.get('id', ''))}" + (" (default)" if t.get("id") == detail.get("default_template") else "")
        for t in templates
    )
    console.print(f"Templates: {looks}")
    for heading, key in (("References", "references"), ("More like this", "more_like_this")):
        rows = detail.get(key) or []
        if not rows:
            console.print(f"{heading}: none")
            continue
        table = Table(title=heading)
        for col in ("id", "model", "cost", "prompt", "link"):
            table.add_column(col)
        for item in rows:
            cost = item.get("cost_usd")
            table.add_row(
                str(item.get("id", "")),
                str(item.get("model", "")),
                f"${cost:.2f}" if isinstance(cost, int | float) else "",
                str(item.get("prompt", "")),
                str(item.get("url") or item.get("file") or ""),
            )
        console.print(table)
    return 0


def _catalog_make_like(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().make_like(args.type_id, args.topic)
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(str(data.get("prompt", "")), markup=False, highlight=False)
    console.print(f"type: {data.get('type', args.type_id)}  template: {data.get('template', '')}")
    return 0


# ---------- clips_api.py ----------


def _clip_suggest(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    if args.min_seconds > args.max_seconds:
        return _fail("--min-seconds cannot exceed --max-seconds", code=2)
    srt: str | None = None
    segments: list[dict[str, Any]] | None = None
    try:
        if args.srt is not None:
            srt = _read_text_source(args.srt, "SRT file")
        elif args.srt_text is not None:
            srt = args.srt_text
        elif args.segments_file is not None:
            segments = _load_json_list(None, args.segments_file, "segments")
        elif args.segments is not None:
            segments = _load_json_list(args.segments, None, "segments")
    except ValueError as exc:
        return _fail(str(exc), code=2)

    try:
        data = cli._client().suggest_clips(
            srt=srt,
            segments=segments,
            min_seconds=args.min_seconds,
            max_seconds=args.max_seconds,
            count=args.count,
        )
    except ClientError as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(data)
        return 0
    clips = data.get("clips") or []
    table = Table(title=f"Suggested Clips ({len(clips)})")
    for col in ("start", "end", "len", "score", "virality", "title", "reasons"):
        table.add_column(col, overflow="fold")
    for clip in clips:
        start_ms = clip.get("start_ms", 0)
        end_ms = clip.get("end_ms", 0)
        vir = (clip.get("virality") or {}).get("total")
        table.add_row(
            f"{start_ms / 1000:.1f}s",
            f"{end_ms / 1000:.1f}s",
            f"{(end_ms - start_ms) / 1000:.0f}s",
            f"{clip.get('score', 0):.2f}",
            "" if vir is None else str(vir),
            str(clip.get("title", "")),
            ", ".join(str(r) for r in (clip.get("reasons") or [])),
        )
    cli._console().print(table)
    return 0


# ---------- graphql_api.py ----------


def _graphql(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    sources = [args.query_pos, args.query, args.query_file]
    if sum(1 for item in sources if item is not None) != 1:
        return _fail("provide exactly one of QUERY, --query, or --query-file", code=2)
    try:
        if args.query_file is not None:
            query = _read_text_source(args.query_file, "GraphQL query file")
        else:
            query = args.query if args.query is not None else args.query_pos
        variables = _load_json_object(args.variables, args.variables_file, "variables")
    except ValueError as exc:
        return _fail(str(exc), code=2)

    try:
        data = cli._client().graphql(query, variables=variables, operation_name=args.operation_name)
    except ClientError as exc:
        return _fail(str(exc))
    has_errors = bool(data.get("errors"))
    if args.json:
        _emit_json(data)
        return 1 if has_errors else 0
    console = cli._console()
    if has_errors:
        for err in data["errors"]:
            msg = err.get("message") if isinstance(err, dict) else str(err)
            print(f"graphql error: {msg}", file=sys.stderr)
    if data.get("data") is not None:
        console.print_json(json.dumps(data["data"], ensure_ascii=False))
    return 1 if has_errors else 0


# ---------- argparse registration ----------


def _int_range(low: int, high: int):
    def _parse(value: str) -> int:
        try:
            n = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer between {low} and {high}") from exc
        if not low <= n <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return n

    return _parse


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    # 1. Extend `fish-agent` with HTTP API routes from fish_agent_api.py
    fa = subcommands(sub, "fish-agent")

    p = fa.add_parser("api-status", help="Fetch Fish Agent API status and supported Studio actions")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_api_status)

    p = fa.add_parser("session", help="Mint a Fish Agent LiveKit voice session token")
    p.add_argument("--agent-id", help="Override Fish Audio agent ID")
    p.add_argument("--timezone", help="Client IANA timezone (e.g. America/New_York)")
    p.add_argument(
        "--show-token",
        action="store_true",
        help="Show the unredacted session token in terminal output (redacted by default)",
    )
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_session)

    p = fa.add_parser("action", help="Invoke a Studio voice gateway action via POST /v1/fish-agent/action")
    p.add_argument("action", help="Studio action name (see `fish-agent api-status`)")
    p.add_argument("--args", help="JSON object of action arguments")
    p.add_argument("--args-file", help="Path to JSON file of action arguments (or - for stdin)")
    p.add_argument("--confirm", action="store_true", help="Confirm actions that require explicit caller confirmation")
    p.add_argument("--yes", action="store_true", help="Alias for --confirm")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_action)

    p = fa.add_parser("webhook-inbound", help="Send a call.inbound webhook payload to the API")
    p.add_argument("--payload", help="JSON object webhook payload")
    p.add_argument("--payload-file", help="Path to JSON file webhook payload (or - for stdin)")
    p.add_argument("--from-number", help="Caller phone number")
    p.add_argument("--to-number", help="Called phone number")
    p.add_argument("--channel", help="Channel name (e.g. whatsapp)")
    p.add_argument("--session-id", help="Call session ID")
    p.add_argument("--signature", help="Explicit X-Fish-Webhook-Signature header value")
    secret_grp = p.add_mutually_exclusive_group()
    secret_grp.add_argument(
        "--secret-stdin",
        action="store_true",
        help="Read HMAC webhook secret from stdin (preferred over --webhook-secret)",
    )
    secret_grp.add_argument(
        "--webhook-secret-env",
        metavar="VAR",
        help=f"Read HMAC webhook secret from env var VAR (fallback: {_DEFAULT_WEBHOOK_SECRET_ENV})",
    )
    secret_grp.add_argument(
        "--webhook-secret",
        help=f"HMAC secret in argv (deprecated; warns; prefer --secret-stdin or {_DEFAULT_WEBHOOK_SECRET_ENV})",
    )
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_webhook_inbound)

    p = fa.add_parser("webhook-events", help="Send a post-call webhook event payload to the API")
    p.add_argument("--payload", help="JSON object webhook payload")
    p.add_argument("--payload-file", help="Path to JSON file webhook payload (or - for stdin)")
    p.add_argument("--event-id", help="Idempotency event ID")
    p.add_argument("--event-type", help="Event type (e.g. call.ended, call.analyzed)")
    p.add_argument("--session-id", help="Call session ID")
    p.add_argument("--channel", help="Channel name (e.g. whatsapp)")
    p.add_argument("--signature", help="Explicit X-Fish-Webhook-Signature header value")
    secret_grp = p.add_mutually_exclusive_group()
    secret_grp.add_argument(
        "--secret-stdin",
        action="store_true",
        help="Read HMAC webhook secret from stdin (preferred over --webhook-secret)",
    )
    secret_grp.add_argument(
        "--webhook-secret-env",
        metavar="VAR",
        help=f"Read HMAC webhook secret from env var VAR (fallback: {_DEFAULT_WEBHOOK_SECRET_ENV})",
    )
    secret_grp.add_argument(
        "--webhook-secret",
        help=f"HMAC secret in argv (deprecated; warns; prefer --secret-stdin or {_DEFAULT_WEBHOOK_SECRET_ENV})",
    )
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_webhook_events)

    p = fa.add_parser("preview-page", help="Fetch the Fish Agent HTML preview page (GET /fish-agent/preview)")
    p.add_argument("--out", help="Write the returned HTML to this file")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_preview_page)

    p = fa.add_parser("preview-session", help="Mint a Fish Agent preview session (POST /fish-agent/preview/session)")
    p.add_argument("--agent-id", help="Override Fish Audio agent ID")
    p.add_argument("--timezone", help="Client IANA timezone")
    p.add_argument("--csrf", help="X-Preview-CSRF header value for loopback cookie auth")
    p.add_argument("--cookie", help="Cookie header value for loopback cookie auth")
    p.add_argument(
        "--show-token",
        action="store_true",
        help="Show the unredacted session token in terminal output (redacted by default)",
    )
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_preview_session)

    p = fa.add_parser("preview-feed", help="Fetch the Fish Agent preview feed (GET /fish-agent/preview/feed)")
    p.add_argument("--csrf", help="X-Preview-CSRF header value for loopback cookie auth")
    p.add_argument("--cookie", help="Cookie header value for loopback cookie auth")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_fish_preview_feed)

    # 2. Research route from fish_agent_api.py (POST /v1/research)
    p = sub.add_parser("research", help="Research a video topic or medical subject via POST /v1/research")
    p.add_argument("topic", help="Topic to research (3-500 characters)")
    p.add_argument("--mode", default="auto", choices=("auto", "general", "medical"), help="Research mode")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_research)

    # 3. Catalog API routes (catalog_api.py)
    cat = subcommands(sub, "catalog", help="Style & model catalog API: models, types, show, make-like")

    p = cat.add_parser("models", help="List AI video models and engines (GET /v1/catalog/models)")
    p.add_argument("--wired-only", action="store_true", help="Show only models wired on this server")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_catalog_models)

    p = cat.add_parser("types", help="List video types (GET /v1/catalog/types)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_catalog_types)

    p = cat.add_parser("show", help="Show one video type and its reference clips (GET /v1/catalog/types/{id})")
    p.add_argument("type_id", metavar="ID", help="Catalog video type ID")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_catalog_show)

    p = cat.add_parser(
        "make-like",
        help="Generate a ready-to-send prompt for a catalog video type (POST /v1/catalog/types/{id}/make-like)",
    )
    p.add_argument("type_id", metavar="ID", help="Catalog video type ID")
    p.add_argument("--topic", help="Topic to insert into the prompt (max 500 characters)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_catalog_make_like)

    # 4. Clips API route (clips_api.py: POST /v1/clips/suggest)
    p = sub.add_parser(
        "clip-suggest", help="Suggest scored highlight clips from a transcript via POST /v1/clips/suggest"
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--srt", metavar="FILE", help="Path to SRT transcript file (or - for stdin)")
    src.add_argument("--srt-text", help="Inline SRT transcript text")
    src.add_argument("--segments-file", metavar="FILE", help="Path to JSON array of {start_ms, end_ms, text} (or -)")
    src.add_argument("--segments", help="Inline JSON array of {start_ms, end_ms, text}")
    p.add_argument("--min-seconds", "--min", dest="min_seconds", type=_int_range(15, 300), default=20)
    p.add_argument("--max-seconds", "--max", dest="max_seconds", type=_int_range(15, 300), default=60)
    p.add_argument("--count", type=_int_range(1, 20), default=5)
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_clip_suggest)

    # 5. GraphQL API route (graphql_api.py: POST /v1/graphql)
    p = sub.add_parser("graphql", help="Run a GraphQL query or mutation via POST /v1/graphql")
    p.add_argument("query_pos", nargs="?", metavar="QUERY", help="Inline GraphQL query string")
    p.add_argument("--query", help="Inline GraphQL query string")
    p.add_argument("--query-file", metavar="FILE", help="Path to GraphQL query file (or - for stdin)")
    p.add_argument("--variables", help="JSON object of GraphQL variables")
    p.add_argument("--variables-file", metavar="FILE", help="Path to JSON file of GraphQL variables (or - for stdin)")
    p.add_argument("--operation-name", help="GraphQL operationName")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_graphql)
