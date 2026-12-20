"""`video-studio media`: manage reusable tenant media library assets (images, clips, logos, music) via `/v1/media`.

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with a semantic non-zero code on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MEDIA_CATEGORIES: tuple[str, ...] = ("image", "clip", "logo", "music")
LICENSE_BASES: tuple[str, ...] = ("customer-owned", "cleared-commercial-license", "public-domain")
LOGO_CORNERS: tuple[str, ...] = ("top-left", "top-right", "bottom-left", "bottom-right")


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    items = cli._client().media_items(
        category=args.category,
        tag=args.tag,
        q=args.q,
        limit=args.limit,
        offset=args.offset,
    )
    cli_output.emit_table(
        items,
        ("media_id", "category", "filename", "size_bytes", "tags", "license_basis"),
        lambda m: (
            str(m["media_id"]),
            str(m["category"]),
            str(m["filename"]),
            str(m["size_bytes"]),
            ", ".join(m.get("tags") or ()),
            str((m.get("attestation") or {}).get("license_basis") or ""),
        ),
        title="Tenant media library",
        empty_message=(
            "No media library items yet; add one with "
            "`video-studio media upload FILE --category image --rights-attested`."
        ),
        id_key="media_id",
        args=args,
        raw_data=items,
    )
    return cli_output.EXIT_OK


def _upload(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    path = Path(args.file).expanduser()
    if not path.is_file():
        return cli_output.emit_error(FileNotFoundError(f"file not found: {path}"), args=args, code="file_not_found")
    if not args.rights_attested:
        return cli_output.emit_error(
            ValueError(
                "rights attestation is required: pass --rights-attested to confirm you hold rights to this file"
            ),
            args=args,
            code="validation_error",
        )
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()] or None
    item = cli._client().upload_media_item(
        path,
        category=args.category,
        rights_attested=True,
        license_basis=args.license_basis,
        attested_by=args.attested_by,
        attested_at=args.attested_at,
        attribution=args.attribution,
        tags=tags,
        filename=args.filename,
    )
    cli_output.emit(
        item,
        lambda: cli_output.emit_success(
            f"Uploaded {item['category']} {item['filename']} ({item['size_bytes']} bytes, id={item['media_id']})",
            args=args,
        ),
        args=args,
        quiet_value=str(item["media_id"]),
    )
    return cli_output.EXIT_OK


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    item = cli._client().media_item(args.media_id)

    def _human() -> None:
        att = item.get("attestation") or {}
        t = Table(title=f"Media {item['media_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "media_id",
            "category",
            "filename",
            "content_type",
            "size_bytes",
            "sha256",
            "object_key",
            "width",
            "height",
            "duration_ms",
            "has_alpha",
            "video_codec",
            "audio_codec",
            "created_at",
        ):
            val = item.get(key)
            if val is not None:
                t.add_row(key, str(val))
        t.add_row("tags", ", ".join(item.get("tags") or ()))
        t.add_row("license_basis", str(att.get("license_basis") or ""))
        t.add_row("attested_by", str(att.get("attested_by") or ""))
        t.add_row("attested_at", str(att.get("attested_at") or ""))
        cli._console().print(t)

    cli_output.emit(item, _human, args=args, quiet_value=str(item["media_id"]))
    return cli_output.EXIT_OK


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    dest = Path(args.out).expanduser()
    saved = cli._client().download_media_item(args.media_id, dest)
    payload = {"media_id": args.media_id, "path": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Downloaded {args.media_id} to {saved} ({payload['size_bytes']} bytes)", args=args
        ),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete media library item {args.media_id}? It cannot be recovered.", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    result = cli._client().delete_media_item(args.media_id)
    cli_output.emit(
        result,
        lambda: cli_output.emit_success(f"Deleted media item {result.get('media_id', args.media_id)}", args=args),
        args=args,
        quiet_value=str(result.get("media_id", args.media_id)),
    )
    return cli_output.EXIT_OK


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not args.scene_media and not args.music_media and not args.logo_media:
        return cli_output.emit_error(
            ValueError("specify at least one of --scene-media, --music-media, or --logo-media"),
            args=args,
            code="usage_error",
        )
    script = cli.read_script_file(args.script_file) if args.script_file else args.script
    c = cli._client()
    job = c.create_job_with_media(
        args.topic,
        template=args.template,
        script=script,
        scene_media_ids=args.scene_media or None,
        music_media_id=args.music_media,
        logo_media_id=args.logo_media,
        logo_corner=args.logo_corner if args.logo_media else None,
        music_gain_db=args.music_gain_db,
        music_duck=(not args.no_music_duck) if (args.music_media and args.no_music_duck) else None,
        idempotency_key=args.idempotency_key,
    )
    if not args.wait:
        cli_output.emit(
            job,
            lambda: cli_output.emit_success(f"Queued job {job['id']} ({job['template']})", args=args),
            args=args,
            quiet_value=str(job["id"]),
        )
        return cli_output.EXIT_OK
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        finished = cli._poll_quiet(c, job["id"])
        if finished["status"] != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"job {finished['status']}: {finished.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        files = cli._download_files(c, finished, Path(args.out))
        payload = {**finished, "files": {name: str(path) for name, path in files.items()}}
        cli_output.emit(payload, args=args, quiet_value=str(finished["id"]))
        return cli_output.EXIT_OK
    return cli.finish_job(c, job["id"], cli._console(), Path(args.out), False)


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "media", help="Reusable tenant media library: images, clips, logos, and music (/v1/media)")

    p = g.add_parser("list", help="List reusable media items in your tenant library")
    p.add_argument("--category", choices=MEDIA_CATEGORIES, help="Filter by category")
    p.add_argument("--tag", help="Filter by tag")
    p.add_argument("--q", help="Filter by filename substring")
    p.add_argument("--limit", type=int, default=50, help="Maximum items to return (1..200)")
    p.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_list)

    p = g.add_parser("upload", help="Upload an image, clip, RGBA logo, or music file with rights attestation")
    p.add_argument("file", help="Path to local image, video clip, logo PNG/WebP, or music file")
    p.add_argument("--category", required=True, choices=MEDIA_CATEGORIES, help="Media category")
    p.add_argument(
        "--rights-attested",
        action="store_true",
        help="Required: attest that you hold rights to upload and reuse this file",
    )
    p.add_argument(
        "--license-basis",
        choices=LICENSE_BASES,
        default="customer-owned",
        help="Rights basis recorded in asset provenance (default: customer-owned)",
    )
    p.add_argument("--attested-by", help="Human or principal attesting rights (defaults to current API key)")
    p.add_argument("--attested-at", help="Optional ISO-8601 timezone-aware timestamp (defaults to UTC now)")
    p.add_argument("--attribution", help="Optional author/credit attribution")
    p.add_argument("--tags", help="Comma-separated tags for reuse lookup")
    p.add_argument("--filename", help="Optional display filename override")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_upload)

    p = g.add_parser("show", help="Inspect one media library item, including rights attestation and provenance")
    p.add_argument("media_id", help="Media library item UUID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_show)

    p = g.add_parser("download", help="Download the verified original bytes of a media library item")
    p.add_argument("media_id", help="Media library item UUID")
    p.add_argument("-o", "--out", required=True, help="Destination file path")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_download)

    p = g.add_parser("delete", help="Delete a media library item and remove its stored object")
    p.add_argument("media_id", help="Media library item UUID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_delete)

    p = g.add_parser("render", help="Queue a video job referencing tenant media library scene media, logo, and music")
    p.add_argument("topic", help="Video topic / title")
    p.add_argument("--template", default="bold", help="Template name (default: bold)")
    p.add_argument("--script", help="Inline script text")
    p.add_argument("--script-file", help="Path to a UTF-8 script file")
    p.add_argument(
        "--scene-media",
        action="append",
        default=[],
        metavar="MEDIA_ID",
        help="Library image/clip/logo UUID for scene visuals (repeatable)",
    )
    p.add_argument("--music-media", metavar="MEDIA_ID", help="Library music UUID for background music bed")
    p.add_argument("--music-gain-db", type=float, help="Music bed gain in dB (-48..0)")
    p.add_argument("--no-music-duck", action="store_true", help="Disable sidechain ducking under narration")
    p.add_argument("--logo-media", metavar="MEDIA_ID", help="Library logo/image UUID for corner watermark overlay")
    p.add_argument("--logo-corner", choices=LOGO_CORNERS, default="top-right", help="Logo overlay corner")
    p.add_argument("--idempotency-key", help="Reuse this key to safely retry job creation")
    p.add_argument("--wait", action=argparse.BooleanOptionalAction, default=False, help="Wait for job completion")
    p.add_argument("--out", default="videos", help="Download directory when --wait is set")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_render)
