"""`video-studio destinations`, `video-studio serve`, and `video-studio ingest`:
CLI groups for tenant delivery destinations, durable Serve assets, and Ingest transforms.

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document
on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

DESTINATION_KINDS: tuple[str, ...] = ("s3", "r2", "gcs", "azure_blob", "mux", "vimeo", "http_push")


def _parse_json_object(raw: str | None, file_path: Path | None, label: str) -> dict[str, Any]:
    if raw is not None and file_path is not None:
        raise ValueError(f"pass either --{label} or --{label}-file, not both")
    if file_path is not None:
        if not file_path.is_file():
            raise FileNotFoundError(f"{label} file not found: {file_path}")
        raw = file_path.read_text(encoding="utf-8-sig")
    if raw is None:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"invalid JSON for --{label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"--{label} must be a JSON object")
    return parsed


def _parse_transforms_arg(args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.transforms is not None:
        try:
            parsed = json.loads(args.transforms)
        except ValueError as exc:
            raise ValueError(f"invalid JSON for --transforms: {exc}") from exc
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("--transforms must be a non-empty JSON array")
        return parsed

    specs: list[dict[str, Any]] = []
    if args.cfr_proxy:
        proxy: dict[str, Any] = {"kind": "cfr_proxy", "fps": args.fps}
        if args.max_width is not None:
            proxy["max_width"] = args.max_width
        if args.max_height is not None:
            proxy["max_height"] = args.max_height
        specs.append(proxy)
    if args.extract_audio:
        audio: dict[str, Any] = {
            "kind": "extract_audio",
            "sample_rate": args.sample_rate,
            "channels": args.channels,
        }
        if args.normalize_lufs is not None:
            audio["normalize_lufs"] = args.normalize_lufs
        specs.append(audio)
    if args.thumbnail:
        thumb: dict[str, Any] = {
            "kind": "thumbnail",
            "at_s": args.at_s,
            "format": args.image_format,
        }
        if args.thumb_width is not None:
            thumb["width"] = args.thumb_width
        specs.append(thumb)
    if args.contact_sheet:
        specs.append(
            {
                "kind": "contact_sheet",
                "columns": args.columns,
                "rows": args.rows,
                "tile_width": args.tile_width,
                "format": args.image_format,
            }
        )
    if not specs:
        raise ValueError(
            "specify --transforms JSON or at least one transform flag "
            "(--cfr-proxy, --extract-audio, --thumbnail, --contact-sheet)"
        )
    return specs


def _confirm_destructive(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


# ------------------------------------------------------------------ destinations


def _dest_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().destinations(kind=args.kind, limit=args.limit)
    cli_output.emit_table(
        rows,
        ("id", "name", "kind", "enabled", "credentials", "created_at"),
        lambda r: (
            str(r["id"]),
            str(r["name"]),
            str(r["kind"]),
            "yes" if r.get("enabled") else "no",
            ",".join(r.get("credential_keys") or ()),
            str(r.get("created_at") or ""),
        ),
        title="Destinations",
        empty_message="No destinations configured.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _dest_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    cfg = _parse_json_object(args.config, args.config_file, "config")
    creds = _parse_json_object(args.credentials, args.credentials_file, "credentials")
    if args.url:
        cfg.setdefault("url", args.url)
    if args.bucket:
        cfg.setdefault("bucket", args.bucket)
    if args.region:
        cfg.setdefault("region", args.region)
    if args.prefix:
        cfg.setdefault("prefix", args.prefix)
    if args.endpoint_url:
        cfg.setdefault("endpoint_url", args.endpoint_url)

    created = cli._client().create_destination(
        args.name,
        args.kind,
        config=cfg,
        credentials=creds,
        enabled=not args.disabled,
    )
    cli_output.emit(
        created,
        lambda: cli_output.emit_success(
            f"Created destination {created['name']} ({created['kind']}, id={created['id']})",
            args=args,
        ),
        args=args,
        quiet_value=str(created["id"]),
    )
    return cli_output.EXIT_OK


def _dest_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().destination(args.destination_id)

    def _human() -> None:
        t = Table(title=f"Destination {row['name']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in ("id", "name", "kind", "enabled", "has_credentials", "created_at", "updated_at"):
            t.add_row(key, str(row.get(key)))
        t.add_row("credential_keys", ", ".join(row.get("credential_keys") or ()))
        t.add_row("config", json.dumps(row.get("config") or {}))
        cli._console().print(t)

    cli_output.emit(row, _human, args=args, quiet_value=str(row["id"]))
    return cli_output.EXIT_OK


def _dest_update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    cfg = (
        _parse_json_object(args.config, args.config_file, "config")
        if (args.config is not None or args.config_file is not None)
        else None
    )
    creds = (
        _parse_json_object(args.credentials, args.credentials_file, "credentials")
        if (args.credentials is not None or args.credentials_file is not None)
        else None
    )
    if args.name is None and cfg is None and creds is None and args.enabled is None:
        raise ValueError("specify at least one of --name, --config, --credentials, --enabled, or --no-enabled")
    updated = cli._client().update_destination(
        args.destination_id,
        name=args.name,
        config=cfg,
        credentials=creds,
        enabled=args.enabled,
    )
    cli_output.emit(
        updated,
        lambda: cli_output.emit_success(f"Updated destination {updated['name']} ({updated['id']})", args=args),
        args=args,
        quiet_value=str(updated["id"]),
    )
    return cli_output.EXIT_OK


def _dest_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_destructive(f"Delete destination {args.destination_id}?", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    cli._client().delete_destination(args.destination_id)
    payload = {"id": args.destination_id, "deleted": True}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(f"Deleted destination {args.destination_id}", args=args),
        args=args,
        quiet_value=args.destination_id,
    )
    return cli_output.EXIT_OK


def _dest_deliveries(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().destination_deliveries(
        args.destination_id,
        job_id=args.job_id,
        limit=args.limit,
    )
    cli_output.emit_table(
        rows,
        ("id", "job_id", "status", "attempts", "remote_key", "last_error"),
        lambda r: (
            str(r["id"]),
            str(r["job_id"]),
            str(r["status"]),
            str(r.get("attempts", 0)),
            str(r.get("remote_key") or ""),
            str(r.get("last_error") or ""),
        ),
        title=f"Deliveries for {args.destination_id}",
        empty_message="No deliveries recorded.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _dest_delivery_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().destination_delivery(args.delivery_id)

    def _human() -> None:
        t = Table(title=f"Delivery {row['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "id",
            "destination_id",
            "job_id",
            "source_file",
            "status",
            "attempts",
            "remote_key",
            "remote_url",
            "last_status_code",
            "last_error",
            "delivered_at",
        ):
            if row.get(key) is not None:
                t.add_row(key, str(row[key]))
        if row.get("receipt"):
            t.add_row("receipt", json.dumps(row["receipt"]))
        cli._console().print(t)

    cli_output.emit(row, _human, args=args, quiet_value=str(row["id"]))
    return cli_output.EXIT_OK


def _dest_delivery_retry(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    row = cli._client().retry_destination_delivery(args.delivery_id)
    cli_output.emit(
        row,
        lambda: cli_output.emit_success(
            f"Retried delivery {row['id']} -> status={row['status']} (attempts={row['attempts']})",
            args=args,
        ),
        args=args,
        quiet_value=str(row["id"]),
    )
    return cli_output.EXIT_OK


# ------------------------------------------------------------------ serve


def _serve_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().serve_assets(
        kind=args.kind,
        job_id=args.job_id,
        include_expired=args.include_expired,
        limit=args.limit,
    )
    cli_output.emit_table(
        rows,
        ("id", "kind", "filename", "size_bytes", "codec", "expires_at"),
        lambda r: (
            str(r["id"]),
            str(r["kind"]),
            str(r["filename"]),
            str(r["size_bytes"]),
            str(r.get("video_codec") or r.get("audio_codec") or ""),
            str(r.get("expires_at") or "never"),
        ),
        title="Serve Assets",
        empty_message="No serve assets found.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _serve_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().serve_asset(args.asset_id)

    def _human() -> None:
        t = Table(title=f"Serve Asset {row['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "id",
            "kind",
            "filename",
            "content_type",
            "size_bytes",
            "sha256",
            "width",
            "height",
            "duration_ms",
            "fps",
            "video_codec",
            "audio_codec",
            "url",
            "cdn_url",
            "retention_ttl_s",
            "expires_at",
            "created_at",
        ):
            if row.get(key) is not None:
                t.add_row(key, str(row[key]))
        cli._console().print(t)

    cli_output.emit(row, _human, args=args, quiet_value=str(row["id"]))
    return cli_output.EXIT_OK


def _serve_render(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    data = cli._client().serve_render(args.render_id)

    def _human() -> None:
        console = cli._console()
        console.print(f"[bold]Render {data['render_id']}[/] (status={data['job_status']})")
        assets = data.get("assets") or []
        at = Table(title=f"Assets ({len(assets)})")
        for col in ("id", "kind", "filename", "size_bytes", "url"):
            at.add_column(col)
        for a in assets:
            at.add_row(str(a["id"]), str(a["kind"]), str(a["filename"]), str(a["size_bytes"]), str(a.get("url") or ""))
        console.print(at)
        deliveries = data.get("deliveries") or []
        if deliveries:
            dt = Table(title=f"Deliveries ({len(deliveries)})")
            for col in ("id", "destination_id", "status", "attempts", "remote_url"):
                dt.add_column(col)
            for d in deliveries:
                dt.add_row(
                    str(d["id"]),
                    str(d["destination_id"]),
                    str(d["status"]),
                    str(d.get("attempts", 0)),
                    str(d.get("remote_url") or ""),
                )
            console.print(dt)

    cli_output.emit(data, _human, args=args, quiet_value=str(data["render_id"]))
    return cli_output.EXIT_OK


def _serve_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_destructive(f"Delete serve asset {args.asset_id}?", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    cli._client().delete_serve_asset(args.asset_id)
    payload = {"id": args.asset_id, "deleted": True}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(f"Deleted serve asset {args.asset_id}", args=args),
        args=args,
        quiet_value=args.asset_id,
    )
    return cli_output.EXIT_OK


# ------------------------------------------------------------------ ingest


def _ingest_transform(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    if (args.upload_id is None) == (args.url is None):
        raise ValueError("specify exactly one of --upload-id or --url")
    transforms = _parse_transforms_arg(args)
    data = cli._client().ingest_transform(
        transforms=transforms,
        upload_id=args.upload_id,
        url=args.url,
        filename=args.filename,
        retention_ttl_s=args.retention_ttl_s,
    )

    def _human() -> None:
        console = cli._console()
        src = data.get("source") or {}
        console.print(
            f"[bold]Ingest Transform[/] source={src.get('filename')} "
            f"({src.get('size_bytes', 0)} bytes, {len(data.get('assets') or [])} rendition(s))"
        )
        t = Table("id", "kind", "filename", "size_bytes", "url")
        for a in data.get("assets") or []:
            t.add_row(str(a["id"]), str(a["kind"]), str(a["filename"]), str(a["size_bytes"]), str(a.get("url") or ""))
        console.print(t)

    cli_output.emit(data, _human, args=args)
    return cli_output.EXIT_OK


class _UsageError(ValueError):
    code = "usage_error"


def _dispatch(handler):
    def _wrapped(args: argparse.Namespace) -> int:
        import httpx

        from video_studio import cli_output
        from video_studio.client import ClientError

        try:
            return handler(args)
        except (ClientError, httpx.HTTPError) as exc:
            return cli_output.emit_error(exc, args=args)
        except (ValueError, FileNotFoundError, OSError) as exc:
            return cli_output.emit_error(_UsageError(str(exc)), args=args, code="usage_error")

    return _wrapped


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    # ---------- destinations ----------
    dg = subcommands(
        sub,
        "destinations",
        help="Tenant-owned delivery destinations (S3, R2, GCS, Azure, Mux, Vimeo, HTTP push) and delivery receipts",
    )

    p = dg.add_parser("list", help="List configured delivery destinations")
    p.add_argument("--kind", choices=DESTINATION_KINDS, default=None, help="filter by destination kind")
    p.add_argument("--limit", type=int, default=50, help="maximum destinations to return (1-200)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_list))

    p = dg.add_parser("create", help="Create an encrypted tenant delivery destination")
    p.add_argument("name", help="unique destination name (letters, digits, ., _, -)")
    p.add_argument("--kind", choices=DESTINATION_KINDS, required=True, help="destination provider kind")
    p.add_argument("--config", default=None, help="non-secret destination config as JSON object")
    p.add_argument("--config-file", type=Path, default=None, help="path to JSON file with non-secret config")
    p.add_argument("--credentials", default=None, help="secret credentials as JSON object (encrypted at rest)")
    p.add_argument("--credentials-file", type=Path, default=None, help="path to JSON file with credentials")
    p.add_argument("--url", default=None, help="convenience config.url for http_push destinations")
    p.add_argument("--bucket", default=None, help="convenience config.bucket for s3/r2/gcs destinations")
    p.add_argument("--region", default=None, help="convenience config.region for s3 destinations")
    p.add_argument("--prefix", default=None, help="convenience config.prefix for bucket/blob destinations")
    p.add_argument("--endpoint-url", default=None, help="convenience config.endpoint_url (HTTPS public host only)")
    p.add_argument("--disabled", action="store_true", help="create the destination in disabled state")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_create))

    p = dg.add_parser("show", help="Show one delivery destination (credentials are redacted)")
    p.add_argument("destination_id", help="destination UUID")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_show))

    p = dg.add_parser("update", help="Update a delivery destination's name, config, enabled state, or credentials")
    p.add_argument("destination_id", help="destination UUID")
    p.add_argument("--name", default=None, help="new destination name")
    p.add_argument("--config", default=None, help="replacement non-secret config JSON object")
    p.add_argument("--config-file", type=Path, default=None, help="path to replacement config JSON file")
    p.add_argument("--credentials", default=None, help="replacement credentials JSON object (rotates sealed secrets)")
    p.add_argument("--credentials-file", type=Path, default=None, help="path to replacement credentials JSON file")
    p.add_argument(
        "--enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable destination delivery",
    )
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_update))

    p = dg.add_parser("delete", help="Delete a tenant delivery destination")
    p.add_argument("destination_id", help="destination UUID")
    p.add_argument("--yes", "-y", action="store_true", help="skip confirmation prompt")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_delete))

    p = dg.add_parser("deliveries", help="List delivery receipts for a destination")
    p.add_argument("destination_id", help="destination UUID")
    p.add_argument("--job-id", default=None, help="filter deliveries by render job UUID")
    p.add_argument("--limit", type=int, default=50, help="maximum receipts to return (1-200)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_deliveries))

    p = dg.add_parser("delivery", help="Show one destination delivery receipt")
    p.add_argument("delivery_id", help="delivery receipt UUID")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_delivery_show))

    p = dg.add_parser("retry", help="Trigger an immediate retry for a pending or failed destination delivery")
    p.add_argument("delivery_id", help="delivery receipt UUID")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_dest_delivery_retry))

    # ---------- serve ----------
    sg = subcommands(
        sub,
        "serve",
        help="Durable Serve asset registry: list, show, inspect render assets, and delete hosted assets",
    )

    p = sg.add_parser("list", help="List durable hosted Serve assets")
    p.add_argument(
        "--kind", default=None, help="filter by asset kind (render, cfr_proxy, audio, thumbnail, contact_sheet)"
    )
    p.add_argument("--job-id", default=None, help="filter by producing render/job UUID")
    p.add_argument("--include-expired", action="store_true", help="include assets past their retention TTL")
    p.add_argument("--limit", type=int, default=50, help="maximum assets to return (1-200)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_serve_list))

    p = sg.add_parser("show", help="Show durable metadata and signed/CDN URL for one Serve asset")
    p.add_argument("asset_id", help="serve asset UUID")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_serve_show))

    p = sg.add_parser("render", help="Show durable Serve assets and destination delivery receipts for a render job")
    p.add_argument("render_id", help="render job UUID")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_serve_render))

    p = sg.add_parser("delete", help="Delete a durable Serve asset and its stored bytes")
    p.add_argument("asset_id", help="serve asset UUID")
    p.add_argument("--yes", "-y", action="store_true", help="skip confirmation prompt")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_serve_delete))

    # ---------- ingest ----------
    ig = subcommands(
        sub,
        "ingest",
        help="Ingest media transforms: transcode uploads or HTTPS sources into CFR proxies, WAV audio, and sprites",
    )

    p = ig.add_parser("transform", help="Transcode an upload or public HTTPS URL into durable Serve renditions")
    p.add_argument("--upload-id", default=None, help="ready upload UUID to transform")
    p.add_argument("--url", default=None, help="public HTTPS URL to fetch and transform")
    p.add_argument("--filename", default=None, help="optional filename override")
    p.add_argument("--transforms", default=None, help="JSON array of transform specs (overrides individual flags)")
    p.add_argument(
        "--cfr-proxy", action="store_true", help="produce a normalized constant-frame-rate H.264/AAC MP4 proxy"
    )
    p.add_argument("--fps", type=int, default=30, help="target FPS for --cfr-proxy (default: 30)")
    p.add_argument("--max-width", type=int, default=None, help="maximum width for --cfr-proxy")
    p.add_argument("--max-height", type=int, default=None, help="maximum height for --cfr-proxy")
    p.add_argument("--extract-audio", action="store_true", help="extract uncompressed PCM WAV audio")
    p.add_argument(
        "--sample-rate", type=int, default=48000, choices=(16000, 22050, 44100, 48000), help="WAV sample rate"
    )
    p.add_argument("--channels", type=int, default=2, choices=(1, 2), help="WAV channel count")
    p.add_argument("--normalize-lufs", type=float, default=None, help="optional loudness target in LUFS (e.g. -16.0)")
    p.add_argument("--thumbnail", action="store_true", help="extract a single JPEG/PNG thumbnail frame")
    p.add_argument("--at-s", type=float, default=0.0, help="timestamp in seconds for --thumbnail (default: 0.0)")
    p.add_argument("--thumb-width", type=int, default=None, help="optional width for --thumbnail")
    p.add_argument("--contact-sheet", action="store_true", help="generate a tiled contact-sheet sprite")
    p.add_argument("--columns", type=int, default=4, help="sprite columns for --contact-sheet (default: 4)")
    p.add_argument("--rows", type=int, default=3, help="sprite rows for --contact-sheet (default: 3)")
    p.add_argument(
        "--tile-width", type=int, default=320, help="tile width in pixels for --contact-sheet (default: 320)"
    )
    p.add_argument(
        "--image-format", choices=("jpg", "png"), default="jpg", help="image format for thumbnail/contact-sheet"
    )
    p.add_argument(
        "--retention-ttl-s", type=int, default=None, help="retention TTL in seconds for produced Serve assets"
    )
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_ingest_transform))
