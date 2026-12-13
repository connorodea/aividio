"""`video-studio gallery`: browse first-party example gallery samples, prefill 'Use this' payloads,
and create, edit, render, verify, download, or delete tenant-isolated remix projects via `/v1/gallery`.

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with a semantic non-zero code on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _list_samples(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        items = cli._client().gallery_samples(category=args.category, template_id=args.template)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit_table(
        items,
        ("sample_id", "category", "template", "voice", "scenes", "license", "title"),
        lambda s: (
            str(s["sample_id"]),
            str(s["category"]),
            str(s["template_id"]),
            str(s["voice_id"]),
            str(s["scene_count"]),
            str((s.get("provenance") or {}).get("license") or ""),
            str(s["title"]),
        ),
        title="First-party example gallery",
        empty_message="No gallery samples matched the filters.",
        id_key="sample_id",
        args=args,
        raw_data=items,
    )
    return cli_output.EXIT_OK


def _show_sample(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        sample = cli._client().gallery_sample(args.sample_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        prov = sample.get("provenance") or {}
        t = Table(title=f"Gallery sample {sample['sample_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "sample_id",
            "title",
            "category",
            "topic",
            "summary",
            "template_id",
            "voice_id",
            "duration_target_s",
            "scene_count",
        ):
            t.add_row(key, str(sample.get(key, "")))
        t.add_row("provenance.source", str(prov.get("source", "")))
        t.add_row("provenance.license", str(prov.get("license", "")))
        t.add_row("provenance.author", str(prov.get("author", "")))
        cli._console().print(t)

    cli_output.emit(sample, _human, args=args, quiet_value=str(sample["sample_id"]))
    return cli_output.EXIT_OK


def _download_poster(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser()
    try:
        saved = cli._client().download_gallery_poster(args.sample_id, dest)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    payload = {"sample_id": args.sample_id, "path": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Saved poster for {args.sample_id} to {saved} ({payload['size_bytes']} bytes)", args=args
        ),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _download_sample_video(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser()
    try:
        saved = cli._client().download_gallery_sample_video(args.sample_id, dest)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    payload = {"sample_id": args.sample_id, "path": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Saved sample video for {args.sample_id} to {saved} ({payload['size_bytes']} bytes)", args=args
        ),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _use_sample(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    c = cli._client()
    try:
        if args.save_remix:
            result = c.create_gallery_remix(
                args.sample_id,
                title=args.title,
                topic=args.topic,
                template=args.template,
                voice=args.voice,
                script=args.script,
            )
            cli_output.emit(
                result,
                lambda: cli_output.emit_success(
                    f"Created remix {result['remix_id']} from {result['source_sample_id']} "
                    f"(template={result['template']}, voice={result['voice']})",
                    args=args,
                ),
                args=args,
                quiet_value=str(result["remix_id"]),
            )
            return cli_output.EXIT_OK

        prefill = c.gallery_prefill(
            args.sample_id,
            topic=args.topic,
            template=args.template,
            voice=args.voice,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        t = Table(title=f"Use sample {prefill['source_sample_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in ("source_sample_id", "title", "topic", "template", "voice", "duration_target_s"):
            t.add_row(key, str(prefill.get(key, "")))
        prov = prefill.get("provenance_summary") or {}
        t.add_row("provenance", f"{prov.get('source', '')} ({prov.get('license', '')})")
        cli._console().print(t)

    cli_output.emit(prefill, _human, args=args, quiet_value=str(prefill["source_sample_id"]))
    return cli_output.EXIT_OK


def _remix_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        items = cli._client().gallery_remixes()
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit_table(
        items,
        ("remix_id", "source_sample_id", "status", "template", "voice", "title"),
        lambda r: (
            str(r["remix_id"]),
            str(r["source_sample_id"]),
            str(r["status"]),
            str(r["template"]),
            str(r["voice"]),
            str(r["title"]),
        ),
        title="Tenant gallery remixes",
        empty_message="No remixes yet; create one with `video-studio gallery remix create <sample_id>`.",
        id_key="remix_id",
        args=args,
        raw_data=items,
    )
    return cli_output.EXIT_OK


def _remix_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        draft = cli._client().create_gallery_remix(
            args.sample_id,
            title=args.title,
            topic=args.topic,
            template=args.template,
            voice=args.voice,
            script=args.script,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(
        draft,
        lambda: cli_output.emit_success(
            f"Created remix {draft['remix_id']} ({draft['template']}, {draft['voice']})", args=args
        ),
        args=args,
        quiet_value=str(draft["remix_id"]),
    )
    return cli_output.EXIT_OK


def _remix_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        draft = cli._client().gallery_remix(args.remix_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        t = Table(title=f"Remix {draft['remix_id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "remix_id",
            "source_sample_id",
            "status",
            "title",
            "topic",
            "template",
            "voice",
            "has_video",
            "created_at",
            "updated_at",
        ):
            t.add_row(key, str(draft.get(key, "")))
        cli._console().print(t)

    cli_output.emit(draft, _human, args=args, quiet_value=str(draft["remix_id"]))
    return cli_output.EXIT_OK


def _remix_update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if all(getattr(args, field) is None for field in ("title", "topic", "template", "voice", "script")):
        cli_output.emit_usage_error(
            "pass at least one of --title, --topic, --template, --voice, or --script",
            json_mode=cli_output.is_machine_output(args),
        )
        return cli_output.EXIT_USAGE
    try:
        draft = cli._client().update_gallery_remix(
            args.remix_id,
            title=args.title,
            topic=args.topic,
            template=args.template,
            voice=args.voice,
            script=args.script,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(
        draft,
        lambda: cli_output.emit_success(f"Updated remix {draft['remix_id']}", args=args),
        args=args,
        quiet_value=str(draft["remix_id"]),
    )
    return cli_output.EXIT_OK


def _remix_render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    c = cli._client()
    try:
        rendered = c.render_gallery_remix(args.remix_id)
        payload = dict(rendered)
        if args.out:
            saved = c.download_gallery_remix_video(args.remix_id, Path(args.out).expanduser())
            payload["downloaded_path"] = str(saved)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Rendered remix {payload['remix_id']} ({payload['status']})"
            + (f" -> {payload['downloaded_path']}" if "downloaded_path" in payload else ""),
            args=args,
        ),
        args=args,
        quiet_value=str(payload["remix_id"]),
    )
    return cli_output.EXIT_OK


def _remix_download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser()
    try:
        saved = cli._client().download_gallery_remix_video(args.remix_id, dest)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    payload = {"remix_id": args.remix_id, "path": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Downloaded remix {args.remix_id} to {saved} ({payload['size_bytes']} bytes)", args=args
        ),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _remix_verify(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        ver = cli._client().gallery_remix_verify(args.remix_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        t = Table(title=f"Remix verification {args.remix_id}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "ok",
            "width",
            "height",
            "fps",
            "video_codec",
            "audio_codec",
            "duration_ms",
            "mean_volume_db",
            "min_frame_stddev",
        ):
            if key in ver:
                t.add_row(key, str(ver[key]))
        prov = ver.get("provenance") or {}
        if prov:
            t.add_row("provenance.verified", str(prov.get("verified")))
            t.add_row("provenance.asset_count", str(prov.get("asset_count")))
        cli._console().print(t)

    cli_output.emit(ver, _human, args=args, quiet_value=str(ver.get("ok", "")))
    return cli_output.EXIT_OK


def _remix_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_delete(f"Delete gallery remix {args.remix_id}? It cannot be recovered.", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    try:
        res = cli._client().delete_gallery_remix(args.remix_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(
        res,
        lambda: cli_output.emit_success(f"Deleted remix {res.get('remix_id', args.remix_id)}", args=args),
        args=args,
        quiet_value=str(res.get("remix_id", args.remix_id)),
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "gallery", help="First-party example gallery and remixable sample projects (/v1/gallery)")

    p = g.add_parser("list", help="List curated first-party gallery samples with provenance")
    p.add_argument("--category", help="Filter by sample category")
    p.add_argument("--template", help="Filter by template ID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_list_samples)

    p = g.add_parser("show", help="Inspect one gallery sample, its scenes, script, and provenance")
    p.add_argument("sample_id", help="Gallery sample slug ID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_show_sample)

    p = g.add_parser("poster", help="Download the deterministic 540x960 poster PNG for a sample")
    p.add_argument("sample_id", help="Gallery sample slug ID")
    p.add_argument("-o", "--out", required=True, help="Destination PNG file path")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_download_poster)

    p = g.add_parser("video", help="Download the verified 1080x1920 sample render MP4")
    p.add_argument("sample_id", help="Gallery sample slug ID")
    p.add_argument("-o", "--out", required=True, help="Destination MP4 file path")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_download_sample_video)

    p = g.add_parser("use", help="Prefill topic, template, voice, and script from a sample (or save a remix draft)")
    p.add_argument("sample_id", help="Gallery sample slug ID")
    p.add_argument("--topic", help="Override topic")
    p.add_argument("--template", help="Override template ID")
    p.add_argument("--voice", help="Override Kokoro voice ID")
    p.add_argument("--save-remix", action="store_true", help="Persist as a tenant-isolated remix draft")
    p.add_argument("--title", help="Optional remix title (used with --save-remix)")
    p.add_argument("--script", help="Optional script override (used with --save-remix)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_use_sample)

    rmx = g.add_parser("remix", help="Manage tenant-isolated remix drafts: list, create, show, update, render, delete")
    rsub = rmx.add_subparsers(dest="gallery_remix_cmd", required=True, metavar="COMMAND")

    p = rsub.add_parser("list", help="List remix drafts owned by your tenant")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_list)

    p = rsub.add_parser("create", help="Create a tenant remix draft prefilled from a gallery sample")
    p.add_argument("sample_id", help="Source gallery sample slug ID")
    p.add_argument("--title", help="Custom remix title")
    p.add_argument("--topic", help="Override topic")
    p.add_argument("--template", help="Override template ID")
    p.add_argument("--voice", help="Override Kokoro voice ID")
    p.add_argument("--script", help="Override script text")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_create)

    p = rsub.add_parser("show", help="Inspect one owned remix draft")
    p.add_argument("remix_id", help="Remix draft ID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_show)

    p = rsub.add_parser("update", help="Update an owned remix draft's title, topic, template, voice, or script")
    p.add_argument("remix_id", help="Remix draft ID")
    p.add_argument("--title", help="Updated remix title")
    p.add_argument("--topic", help="Updated topic")
    p.add_argument("--template", help="Updated template ID")
    p.add_argument("--voice", help="Updated Kokoro voice ID")
    p.add_argument("--script", help="Updated script text")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_update)

    p = rsub.add_parser("render", help="Render an owned remix draft into a verified 1080x1920 MP4")
    p.add_argument("remix_id", help="Remix draft ID")
    p.add_argument("-o", "--out", help="Optional path to download the rendered MP4 immediately")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_render)

    p = rsub.add_parser("download", help="Download the rendered MP4 for an owned remix draft")
    p.add_argument("remix_id", help="Remix draft ID")
    p.add_argument("-o", "--out", required=True, help="Destination MP4 file path")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_download)

    p = rsub.add_parser("verify", help="Show ffprobe and provenance verification for an owned rendered remix")
    p.add_argument("remix_id", help="Remix draft ID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_verify)

    p = rsub.add_parser("delete", help="Delete an owned remix draft and its rendered artifacts")
    p.add_argument("remix_id", help="Remix draft ID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_remix_delete)
