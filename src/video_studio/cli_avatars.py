"""`video-studio avatars`: talking AI avatar presenter catalog, custom avatars, providers, and rendering (VS-10-004).

Every command calls the real HTTP API via ``Client`` (`/v1/avatars/*`), supports ``--json``
(one JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY,
and returns a semantic non-zero exit code on error.
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

from video_studio.cli import subcommands

ARTIFACTS = ("output.mp4", "preview.png", "metadata.json", "provenance.json", "captions.srt")
EXTERNAL_PROVIDERS = ("musetalk_http", "heygen_api")
ALL_PROVIDERS = ("native_lipsync", "musetalk_http", "heygen_api")


def _fail(exc: BaseException, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc, args=args)


def _emit(data: object, args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    cli._console().print_json(json.dumps(data, default=str))
    return 0


def _stock_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_stock_avatars()
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "name", "role", "voice", "license"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("name", "")),
            str(r.get("role", "")),
            str(r.get("default_voice", "")),
            str(r.get("license", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _stock_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_stock_avatar(args.avatar_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _providers_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_avatar_providers()
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "license", "commercial", "configured", "approved"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("license", "")),
            "yes" if r.get("commercial_output_allowed") else "no",
            "yes" if r.get("configured") else "no",
            "yes" if r.get("approved_for_live_calls") else "no",
        ),
        id_key="id",
        args=args,
    )
    return 0


def _provider_set(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().configure_avatar_provider(
            args.provider,
            base_url=args.base_url,
            api_key=args.api_key,
            clear_api_key=args.clear_api_key,
            approved_for_live_calls=args.approve_live,
            cost_per_minute_usd=args.cost_per_minute,
        )
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _provider_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes and cli_output.stdin_is_tty() and not cli_output.is_json(args):
        if not cli._confirm(f"Disconnect avatar lip-sync provider {args.provider}?", default=False):
            return 0
    try:
        data = cli._client().delete_avatar_provider(args.provider)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _custom_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    path = Path(args.image).expanduser()
    if not path.is_file():
        return _fail(FileNotFoundError(f"portrait image file not found: {path}"), args)
    img_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    consent = {
        "subject_name": args.subject_name,
        "attested_by": args.attested_by,
        "attested_at": args.attested_at,
        "scope": args.consent_scope,
        "confirmed": bool(args.confirm_consent),
    }
    try:
        data = cli._client().create_custom_avatar(
            name=args.name,
            description=args.description,
            image_base64=img_b64,
            license_attestation=args.license_attestation,
            consent_attestation=consent,
            voice_id=args.voice,
            voice_consent_attestation=args.voice_consent,
            style_preset=args.style_preset,
        )
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _custom_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_custom_avatars(limit=args.limit)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "name", "voice", "style"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("name", "")),
            str(r.get("voice_id") or "-"),
            str(r.get("style_preset", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _custom_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_custom_avatar(args.avatar_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _custom_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes and cli_output.stdin_is_tty() and not cli_output.is_json(args):
        if not cli._confirm(f"Delete custom avatar {args.avatar_id}?", default=False):
            return 0
    try:
        data = cli._client().delete_custom_avatar(args.avatar_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().create_avatar_scene(
            avatar_id=args.avatar,
            title=args.title,
            script=args.script,
            voice=args.voice,
            voice_consent_attestation=args.voice_consent,
            speed=args.speed,
            lipsync_provider=args.provider,
            width=args.width,
            height=args.height,
            fps=args.fps,
            background_color=args.background,
            caption_style=args.caption_style,
            watermark_text=args.watermark,
        )
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_avatar_scenes(avatar_id=args.avatar, status=args.status, limit=args.limit)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "title", "avatar", "provider", "status"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("title", ""))[:48],
            str(r.get("avatar_id", "")),
            str(r.get("lipsync_provider", "")),
            str(r.get("status", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _scene_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_avatar_scene(args.scene_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_update(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    changes = {
        "avatar_id": args.avatar,
        "title": args.title,
        "script": args.script,
        "voice": args.voice,
        "voice_consent_attestation": args.voice_consent,
        "speed": args.speed,
        "lipsync_provider": args.provider,
        "width": args.width,
        "height": args.height,
        "fps": args.fps,
        "background_color": args.background,
        "caption_style": args.caption_style,
        "watermark_text": args.watermark,
    }
    try:
        data = cli._client().update_avatar_scene(args.scene_id, **changes)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes and cli_output.stdin_is_tty() and not cli_output.is_json(args):
        if not cli._confirm(f"Delete avatar scene {args.scene_id}?", default=False):
            return 0
    try:
        data = cli._client().delete_avatar_scene(args.scene_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_render(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().render_avatar_scene(
            args.scene_id,
            approve_external_provider=args.approve_external,
            async_job=args.async_job,
        )
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_disclosure(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_avatar_scene_disclosure(args.scene_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _scene_download(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser() if args.out else Path.cwd() / args.file
    try:
        saved = cli._client().download_avatar_scene_artifact(args.scene_id, args.file, dest)
    except ClientError as exc:
        return _fail(exc, args)
    payload = {
        "scene_id": args.scene_id,
        "file": args.file,
        "path": str(saved),
        "bytes": saved.stat().st_size,
    }
    return _emit(payload, args)


def register(sub: argparse._SubParsersAction) -> None:
    g = subcommands(
        sub,
        "avatars",
        help="Talking AI avatar presenters: stock, providers, custom, scenes, render, disclosure, download",
    )

    p = g.add_parser("stock", help="List commercially licensed stock talking avatars")
    p.set_defaults(func=_stock_list)

    p = g.add_parser("stock-show", help="Show details for one stock talking avatar")
    p.add_argument("avatar_id", help="Stock avatar slug (e.g. aria-studio)")
    p.set_defaults(func=_stock_show)

    p = g.add_parser("providers", help="List commercial lip-sync providers and tenant connection status")
    p.set_defaults(func=_providers_list)

    p = g.add_parser("provider-set", help="Configure tenant credentials and approval for an external lip-sync provider")
    p.add_argument("provider", choices=EXTERNAL_PROVIDERS, help="External commercial lip-sync provider id")
    p.add_argument("--base-url", help="HTTPS endpoint URL (required for musetalk_http)")
    p.add_argument("--api-key", help="Tenant-supplied API key or bearer token (sealed at rest)")
    p.add_argument("--clear-api-key", action="store_true", help="Remove stored API key")
    p.add_argument("--approve-live", action="store_true", help="Explicitly approve live calls for this provider")
    p.add_argument("--cost-per-minute", type=float, help="Optional tenant rate in USD per minute for cost estimates")
    p.set_defaults(func=_provider_set)

    p = g.add_parser("provider-delete", help="Disconnect an external lip-sync provider")
    p.add_argument("provider", choices=EXTERNAL_PROVIDERS, help="External commercial lip-sync provider id")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_provider_delete)

    p = g.add_parser("custom-create", help="Register a tenant-private custom avatar (requires recorded consent)")
    p.add_argument("--name", required=True, help="Display name for the custom avatar")
    p.add_argument("--image", required=True, help="Local portrait image file path (PNG/JPEG/WebP)")
    p.add_argument("--license-attestation", required=True, help="Commercial license / ownership attestation")
    p.add_argument("--subject-name", required=True, help="Name of the person depicted in the portrait")
    p.add_argument("--attested-by", required=True, help="Person recording the consent attestation")
    p.add_argument(
        "--attested-at", required=True, help="Timezone-aware ISO-8601 consent timestamp (e.g. 2026-12-13T12:00:00Z)"
    )
    p.add_argument("--consent-scope", required=True, help="Written scope of permitted AI avatar use (>= 10 chars)")
    p.add_argument(
        "--confirm-consent",
        action="store_true",
        default=True,
        help="Confirm recorded consent from the person depicted",
    )
    p.add_argument("--description", default="", help="Optional avatar description")
    p.add_argument("--voice", help="Default Kokoro or voicebox:<profile_id> voice")
    p.add_argument("--voice-consent", help="Voice owner consent attestation (required for voicebox: profiles)")
    p.add_argument("--style-preset", default="studio_neutral", help="Studio framing style preset")
    p.set_defaults(func=_custom_create)

    p = g.add_parser("custom-list", help="List this tenant's custom consented avatars")
    p.add_argument("--limit", type=int, default=50, help="Maximum avatars to return (1-100)")
    p.set_defaults(func=_custom_list)

    p = g.add_parser("custom-show", help="Show one tenant-private custom avatar")
    p.add_argument("avatar_id", help="Custom avatar UUID")
    p.set_defaults(func=_custom_show)

    p = g.add_parser("custom-delete", help="Delete one tenant-private custom avatar")
    p.add_argument("avatar_id", help="Custom avatar UUID")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_custom_delete)

    p = g.add_parser("create", help="Create a talking AI avatar presenter scene")
    p.add_argument("--avatar", required=True, help="Stock avatar slug (e.g. aria-studio) or custom avatar UUID")
    p.add_argument("--title", required=True, help="Scene title")
    p.add_argument("--script", required=True, help="Spoken presenter script")
    p.add_argument("--voice", help="Kokoro voice id or consented voicebox:<profile_id>")
    p.add_argument("--voice-consent", help="Recorded voice consent attestation (required for voicebox: voices)")
    p.add_argument("--speed", type=float, default=1.0, help="Speaking speed multiplier (0.7-1.3)")
    p.add_argument("--provider", default="native_lipsync", help="Commercial lip-sync provider id")
    p.add_argument("--width", type=int, default=1080, help="Output video width in pixels (default: 1080)")
    p.add_argument("--height", type=int, default=1920, help="Output video height in pixels (default: 1920)")
    p.add_argument("--fps", type=int, default=30, help="Frames per second (15-60, default: 30)")
    p.add_argument("--background", default="#111827", help="Studio background hex color (#RRGGBB)")
    p.add_argument("--caption-style", default="clean", help="Caption style id")
    p.add_argument("--watermark", default="AI-GENERATED PRESENTER", help="Mandatory AI-disclosure watermark text")
    p.set_defaults(func=_scene_create)

    p = g.add_parser("list", help="List this tenant's talking avatar scenes")
    p.add_argument("--avatar", help="Filter by avatar id")
    p.add_argument("--status", help="Filter by status (draft, queued, rendered, failed)")
    p.add_argument("--limit", type=int, default=50, help="Maximum scenes to return (1-100)")
    p.set_defaults(func=_scene_list)

    p = g.add_parser("show", help="Show one talking avatar scene")
    p.add_argument("scene_id", help="Avatar scene UUID")
    p.set_defaults(func=_scene_show)

    p = g.add_parser("update", help="Update a talking avatar scene")
    p.add_argument("scene_id", help="Avatar scene UUID")
    p.add_argument("--avatar", help="New stock avatar slug or custom avatar UUID")
    p.add_argument("--title", help="New scene title")
    p.add_argument("--script", help="New spoken presenter script")
    p.add_argument("--voice", help="New voice id")
    p.add_argument("--voice-consent", help="Voice consent attestation")
    p.add_argument("--speed", type=float, help="Speaking speed multiplier (0.7-1.3)")
    p.add_argument("--provider", help="Commercial lip-sync provider id")
    p.add_argument("--width", type=int, help="Output video width")
    p.add_argument("--height", type=int, help="Output video height")
    p.add_argument("--fps", type=int, help="Frames per second")
    p.add_argument("--background", help="Studio background hex color")
    p.add_argument("--caption-style", help="Caption style id")
    p.add_argument("--watermark", help="AI-disclosure watermark text")
    p.set_defaults(func=_scene_update)

    p = g.add_parser("delete", help="Delete a talking avatar scene and its artifacts")
    p.add_argument("scene_id", help="Avatar scene UUID")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_scene_delete)

    p = g.add_parser("render", help="Render a talking avatar scene to a verified MP4 with AI-generated disclosure")
    p.add_argument("scene_id", help="Avatar scene UUID")
    p.add_argument(
        "--approve-external",
        action="store_true",
        help="Explicitly approve calling a configured external commercial lip-sync provider",
    )
    p.add_argument(
        "--async-job", action="store_true", help="Queue render as a background job instead of running inline"
    )
    p.set_defaults(func=_scene_render)

    p = g.add_parser("disclosure", help="Inspect AI-generated disclosure and provenance metadata for an avatar scene")
    p.add_argument("scene_id", help="Avatar scene UUID")
    p.set_defaults(func=_scene_disclosure)

    p = g.add_parser("download", help="Download a rendered avatar scene artifact")
    p.add_argument("scene_id", help="Avatar scene UUID")
    p.add_argument("--file", choices=ARTIFACTS, default="output.mp4", help="Artifact filename to download")
    p.add_argument("-o", "--out", help="Destination path (default: ./<file>)")
    p.set_defaults(func=_scene_download)
