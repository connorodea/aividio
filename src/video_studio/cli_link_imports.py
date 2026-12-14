"""`video-studio link-imports`: owner-attested YouTube & social video link imports with provenance (VS-09-007).

Every command calls the HTTP API via ``Client`` — no local DB shortcuts. Supports ``--json``
(one valid JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY, and
exits non-zero on error.
"""

from __future__ import annotations

import argparse
import logging
from contextlib import contextmanager
from pathlib import Path

_LICENSE_BASES = ("owner", "authorized-license", "public-domain", "creative-commons")
_STATUS_CHOICES = ("queued", "running", "succeeded", "failed", "cancelled")
_PLATFORM_CHOICES = (
    "youtube",
    "tiktok",
    "instagram",
    "x",
    "vimeo",
    "linkedin",
    "reddit",
    "twitch",
    "facebook",
    "direct",
)
_ASPECT_CHOICES = ("9:16", "4:5", "1:1", "16:9", "original")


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


def _render_import(item: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    t = Table(title=f"Link import {item.get('id', '?')}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in (
        "id",
        "status",
        "platform",
        "source_url",
        "external_video_id",
        "source_title",
        "source_author",
        "downloader",
        "job_id",
        "upload_id",
        "project_id",
        "rights_attested",
        "license_basis",
        "attested_by",
        "attested_at",
        "rights_statement",
        "sha256",
        "duration_ms",
        "size_bytes",
        "error",
        "created_at",
        "completed_at",
    ):
        val = item.get(key)
        if val is not None:
            t.add_row(key, str(val))
    cli._console().print(t)


def _platforms(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().link_import_platforms()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    console = cli._console()
    limits = data.get("limits") or {}
    console.print(
        f"plan={limits.get('plan', '?')}  max_bytes={limits.get('max_video_bytes', '?')}  "
        f"max_seconds={limits.get('max_video_seconds', '?')}  "
        f"rights_attestation_required={data.get('rights_attestation_required')}  "
        f"drm_circumvention_allowed={data.get('drm_circumvention_allowed')}"
    )
    table = Table(title="Supported link-import platforms")
    for col in ("id", "label", "downloader", "notes"):
        table.add_column(col)
    for plat in data.get("platforms") or []:
        table.add_row(
            str(plat.get("id", "")),
            str(plat.get("label", "")),
            str(plat.get("downloader", "")),
            str(plat.get("notes", "")),
        )
    console.print(table)
    return 0


def _inspect(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().link_import_inspect(args.source_url)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    limits = data.get("limits") or {}
    cli._console().print(
        f"platform={data.get('platform')}  downloader={data.get('downloader')}  "
        f"video_id={data.get('external_video_id') or '-'}  "
        f"ssrf_checked={data.get('ssrf_checked')}  plan={limits.get('plan', '?')}"
    )
    return 0


def _create(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.rights_attested:
        return _failed(
            ValueError(
                "rights attestation is required: pass --rights-attested together with "
                "--rights-statement and --attested-by"
            )
        )
    idempotency_key = args.idempotency_key or getattr(args, "global_idempotency_key", None)
    with _quiet_http(as_json):
        try:
            client = cli._client()
            item = client.link_import_create(
                args.source_url,
                rights_attested=True,
                rights_statement=args.rights_statement,
                attested_by=args.attested_by,
                license_basis=args.license_basis,
                attested_at=args.attested_at,
                attribution=args.attribution,
                filename=args.filename,
                create_project=args.create_project,
                name=args.name,
                folder=args.folder,
                idempotency_key=idempotency_key,
            )
            if args.wait and item.get("job_id") and item.get("status") not in ("succeeded", "failed", "cancelled"):
                client.wait(str(item["job_id"]), timeout=args.wait_timeout)
                item = client.link_import(str(item["id"]))
        except (ClientError, httpx.HTTPError, TimeoutError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(item)
        return 0 if item.get("status") != "failed" else 1
    _render_import(item)
    return 0 if item.get("status") != "failed" else 1


def _list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().link_imports(
                status=args.status,
                platform=args.platform,
                limit=args.limit,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "platform", "status", "license_basis", "attested_by", "source_url"),
        lambda row: (
            str(row.get("id", "")),
            str(row.get("platform", "")),
            str(row.get("status", "")),
            str(row.get("license_basis", "")),
            str(row.get("attested_by", "")),
            str(row.get("source_url", "")),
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
            item = cli._client().link_import(args.import_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(item)
        return 0
    _render_import(item)
    return 0


def _provenance(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().link_import_provenance(args.import_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    t = Table(title=f"Link import provenance {data.get('link_import_id', '?')}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in (
        "link_import_id",
        "upload_id",
        "platform",
        "source_url",
        "external_video_id",
        "downloader",
        "drm_checked",
        "rights_attested",
        "license_basis",
        "attested_by",
        "attested_at",
        "rights_statement",
        "attribution",
        "sha256",
        "size_bytes",
        "duration_ms",
    ):
        val = data.get(key)
        if val is not None:
            t.add_row(key, str(val))
    cli._console().print(t)
    return 0


def _caption(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    captions: dict[str, object] = {}
    if args.style is not None:
        captions["style"] = args.style
    if args.aspect is not None:
        captions["aspect"] = args.aspect
    if args.hook_text is not None:
        captions["hook_text"] = args.hook_text
    if args.language is not None:
        captions["language"] = args.language
    idempotency_key = args.idempotency_key or getattr(args, "global_idempotency_key", None)

    with _quiet_http(as_json):
        try:
            client = cli._client()
            job = client.link_import_caption(
                args.import_id,
                captions=captions or None,
                idempotency_key=idempotency_key,
            )
            if args.wait and job.get("status") not in ("succeeded", "failed", "cancelled"):
                job = client.wait(str(job["id"]), timeout=args.wait_timeout)
            if args.download and job.get("status") == "succeeded":
                downloaded = client.download(str(job["id"]), Path(args.download))
                job = {**job, "downloaded": [str(p) for p in downloaded]}
        except (ClientError, httpx.HTTPError, TimeoutError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(job)
        return 0 if job.get("status") != "failed" else 1
    cli._console().print(
        f"caption job [bold]{job.get('id', '?')}[/]  status={job.get('status', '?')}  "
        f"source_upload_id={job.get('source_upload_id', '?')}"
    )
    return 0 if job.get("status") != "failed" else 1


def _delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete link import {args.import_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().link_import_delete(args.import_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "id": args.import_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted link import {args.import_id}"),
        args=args,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "link-imports",
        help="Owner-attested YouTube & social video link imports with stored provenance",
    )

    p = g.add_parser("platforms", help="List supported platforms, rights policy, and tenant plan limits")
    p.set_defaults(func=_platforms)

    p = g.add_parser("inspect", help="Validate a link against SSRF, HTTPS, and platform policy without downloading")
    p.add_argument("source_url", metavar="URL", help="Public HTTPS YouTube, social, or direct media URL")
    p.set_defaults(func=_inspect)

    p = g.add_parser("create", help="Queue a rights-attested video link import (POST /v1/link-imports)")
    p.add_argument("source_url", metavar="URL", help="Public HTTPS YouTube, social, or direct media URL")
    p.add_argument(
        "--rights-attested",
        action="store_true",
        help="Explicitly confirm you own or hold rights to import and process this video (required)",
    )
    p.add_argument(
        "--rights-statement",
        required=True,
        help="Explicit rights attestation statement stored as provenance (10-1000 chars)",
    )
    p.add_argument(
        "--attested-by",
        required=True,
        help="Name, email, or handle of the person making the attestation",
    )
    p.add_argument(
        "--license-basis",
        default="owner",
        choices=_LICENSE_BASES,
        help="Rights basis recorded in provenance (default: owner)",
    )
    p.add_argument("--attested-at", help="Optional timezone-aware ISO-8601 attestation timestamp")
    p.add_argument("--attribution", help="Optional creator/owner attribution recorded in provenance")
    p.add_argument("--filename", help="Optional filename hint (with extension for direct links)")
    p.add_argument("--create-project", action="store_true", help="Also create a Studio project when import succeeds")
    p.add_argument("--name", help="Optional Studio project name (when --create-project is set)")
    p.add_argument("--folder", default="/", help="Studio project folder (default: /)")
    p.add_argument("--idempotency-key", help="Idempotency-Key header for safe retries")
    p.add_argument("--wait", action="store_true", help="Wait for the import job to finish")
    p.add_argument("--wait-timeout", type=int, default=300, help="Wait timeout in seconds (default: 300)")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="List this tenant's link imports (GET /v1/link-imports)")
    p.add_argument("--status", choices=_STATUS_CHOICES, help="Filter by import status")
    p.add_argument("--platform", choices=_PLATFORM_CHOICES, help="Filter by platform")
    p.add_argument("--limit", type=int, default=50, help="Maximum records to return (1-100, default: 50)")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Inspect one tenant-owned link import (GET /v1/link-imports/{id})")
    p.add_argument("import_id", metavar="IMPORT_ID", help="Link import UUID")
    p.set_defaults(func=_show)

    p = g.add_parser("provenance", help="Inspect stored rights attestation and provenance for a link import")
    p.add_argument("import_id", metavar="IMPORT_ID", help="Link import UUID")
    p.set_defaults(func=_provenance)

    p = g.add_parser("caption", help="Queue a 9:16 captioned render job from a succeeded link import")
    p.add_argument("import_id", metavar="IMPORT_ID", help="Link import UUID")
    p.add_argument("--style", help="Caption style preset (e.g. pop, classic, bold)")
    p.add_argument("--aspect", choices=_ASPECT_CHOICES, help="Output aspect ratio (default: 9:16)")
    p.add_argument("--hook-text", help="Optional opening hook title")
    p.add_argument("--language", help="Optional ISO 639-1 language code")
    p.add_argument("--idempotency-key", help="Idempotency-Key header for safe retries")
    p.add_argument("--wait", action="store_true", help="Wait for the caption render job to finish")
    p.add_argument("--wait-timeout", type=int, default=600, help="Wait timeout in seconds (default: 600)")
    p.add_argument("--download", metavar="DIR", help="Download finished artifacts into DIR after --wait")
    p.set_defaults(func=_caption)

    p = g.add_parser("delete", help="Delete one tenant-owned link import (DELETE /v1/link-imports/{id})")
    p.add_argument("import_id", metavar="IMPORT_ID", help="Link import UUID")
    p.add_argument("--yes", action="store_true", help="Skip interactive confirmation")
    p.set_defaults(func=_delete)
