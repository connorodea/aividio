"""`video-studio self-avatars` (VS-10-005): custom avatar of yourself from recorded video + recorded consent.

Every command calls the real HTTP API via ``Client`` (`/v1/self-avatars/*`), supports ``--json``
(one JSON document on stdout, nothing else), never prompts when ``--yes`` / ``--no-input`` / non-TTY,
and returns a semantic non-zero exit code on error.
"""

from __future__ import annotations

import argparse
import base64
import json
from datetime import UTC, datetime
from pathlib import Path

MEDIA_KINDS = ("portrait.png", "source_video", "consent_recording")
ARTIFACTS = ("output.mp4", "preview.png", "metadata.json", "provenance.json", "captions.srt")
STYLE_PRESETS = ("studio_clean", "editorial_warm", "minimal_dark", "broadcast_frame")
CAPTION_STYLES = ("clean", "bold", "minimal", "highlight")
CONSENT_METHODS = ("recorded_audio_statement", "recorded_video_statement")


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


def _read_b64_file(path_str: str, *, label: str) -> tuple[str, str]:
    p = Path(path_str)
    try:
        raw = p.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read {label} {path_str}: {exc}") from exc
    return base64.b64encode(raw).decode("ascii"), p.name


def _consent_template(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().self_avatar_consent_template()
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        if bool(args.video) == bool(args.video_upload_id):
            raise ValueError("pass exactly one of --video FILE or --video-upload-id UUID")
        if bool(args.consent_recording) == bool(args.consent_upload_id):
            raise ValueError("pass exactly one of --consent-recording FILE or --consent-upload-id UUID")
        if not args.confirm_self:
            raise ValueError(
                "pass --confirm-self to attest that you are the account holder creating an avatar of yourself"
            )

        src_b64: str | None = None
        src_name: str | None = None
        if args.video:
            src_b64, src_name = _read_b64_file(args.video, label="video")

        consent_b64: str | None = None
        consent_name: str | None = None
        if args.consent_recording:
            consent_b64, consent_name = _read_b64_file(args.consent_recording, label="consent-recording")

        recorded_at = args.recorded_at or datetime.now(UTC).isoformat()
        attestation = {
            "account_holder_name": args.account_holder,
            "account_holder_confirmed": True,
            "spoken_statement": args.spoken_statement,
            "recorded_at": recorded_at,
            "rights_confirmation": args.rights_confirmation,
            "consent_method": args.consent_method,
        }

        data = cli._client().create_self_avatar(
            name=args.name,
            description=args.description,
            source_video_upload_id=args.video_upload_id,
            source_video_base64=src_b64,
            source_video_filename=src_name,
            consent_recording_upload_id=args.consent_upload_id,
            consent_recording_base64=consent_b64,
            consent_recording_filename=consent_name,
            consent_attestation=attestation,
            default_voice=args.voice,
            voice_consent_attestation=args.voice_consent,
            style_preset=args.style,
            watermark_text=args.watermark,
        )
    except (ClientError, ValueError) as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_self_avatars(limit=args.limit)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "name", "account_holder", "consent_method", "voice"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("name", "")),
            str(r.get("account_holder_name", "")),
            str(r.get("consent_method", "")),
            str(r.get("default_voice", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_self_avatar(args.avatar_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().update_self_avatar(
            args.avatar_id,
            name=args.name,
            description=args.description,
            default_voice=args.voice,
            voice_consent_attestation=args.voice_consent,
            style_preset=args.style,
            watermark_text=args.watermark,
        )
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes and not cli_output.is_json(args):
        if not cli._confirm(f"Permanently delete self-avatar {args.avatar_id} and all recordings/renders?", "delete"):
            return 1
    try:
        data = cli._client().delete_self_avatar(args.avatar_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _consent(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_self_avatar_consent(args.avatar_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _media(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    dest = Path(args.out)
    if dest.exists() and not args.yes:
        if not cli._confirm(f"Overwrite existing file {dest}?", "overwrite"):
            return 1
    try:
        saved = cli._client().download_self_avatar_media(args.avatar_id, args.kind, dest)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit({"avatar_id": args.avatar_id, "kind": args.kind, "path": str(saved)}, args)


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        if bool(args.script) == bool(args.script_file):
            raise ValueError("pass exactly one of --script TEXT or --script-file FILE")
        script_text = Path(args.script_file).read_text(encoding="utf-8") if args.script_file else args.script

        data = cli._client().render_self_avatar(
            args.avatar_id,
            title=args.title,
            script=script_text,
            voice=args.voice,
            voice_consent_attestation=args.voice_consent,
            speed=args.speed,
            lipsync_provider=args.provider,
            width=args.width,
            height=args.height,
            fps=args.fps,
            background_color=args.bg,
            caption_style=args.caption_style,
            watermark_text=args.watermark,
        )
        if args.out:
            dest = Path(args.out)
            if dest.exists() and not args.yes:
                if not cli._confirm(f"Overwrite existing file {dest}?", "overwrite"):
                    return 1
            saved = cli._client().download_self_avatar_artifact(args.avatar_id, str(data["id"]), "output.mp4", dest)
            data = {**data, "downloaded_to": str(saved)}
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _renders_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_self_avatar_renders(args.avatar_id, limit=args.limit)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "title", "status", "duration_ms", "provider"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("title", "")),
            str(r.get("status", "")),
            str(r.get("duration_ms") or ""),
            str(r.get("lipsync_provider", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _render_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_self_avatar_render(args.avatar_id, args.render_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _provenance(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_self_avatar_render_provenance(args.avatar_id, args.render_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    dest = Path(args.out)
    if dest.exists() and not args.yes:
        if not cli._confirm(f"Overwrite existing file {dest}?", "overwrite"):
            return 1
    try:
        saved = cli._client().download_self_avatar_artifact(args.avatar_id, args.render_id, args.artifact, dest)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(
        {"avatar_id": args.avatar_id, "render_id": args.render_id, "artifact": args.artifact, "path": str(saved)},
        args,
    )


def _render_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes and not cli_output.is_json(args):
        if not cli._confirm(f"Permanently delete render {args.render_id}?", "delete"):
            return 1
    try:
        data = cli._client().delete_self_avatar_render(args.avatar_id, args.render_id)
    except ClientError as exc:
        return _fail(exc, args)
    return _emit(data, args)


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "self-avatars",
        help="Create, render, and delete a custom AI avatar of yourself (recorded video + recorded consent)",
    )
    ss = p.add_subparsers(dest="self_avatars_cmd", required=True)

    c = ss.add_parser("consent-template", help="Show the canonical consent statement template and recording rules")
    c.set_defaults(func=_consent_template)

    c = ss.add_parser("create", help="Enroll a custom avatar of yourself from recorded video + recorded consent")
    c.add_argument("--name", required=True, help="Display name for your custom self-avatar")
    c.add_argument("--account-holder", required=True, help="Full name of the account holder depicted")
    c.add_argument("--video", help="Local recorded video file of the account holder")
    c.add_argument("--video-upload-id", help="Ready upload UUID of the account holder's recorded video")
    c.add_argument("--consent-recording", help="Local recorded audio/video consent statement file")
    c.add_argument("--consent-upload-id", help="Ready upload UUID of the recorded consent statement")
    c.add_argument("--spoken-statement", required=True, help="First-person consent statement spoken in the recording")
    c.add_argument("--rights-confirmation", required=True, help="Confirmation that you own the recording and likeness")
    c.add_argument("--recorded-at", help="ISO-8601 timezone-aware consent timestamp (default: now UTC)")
    c.add_argument("--consent-method", choices=CONSENT_METHODS, default="recorded_audio_statement")
    c.add_argument("--confirm-self", action="store_true", help="Attest that this avatar is of the account holder")
    c.add_argument("--description", default="", help="Optional description")
    c.add_argument("--voice", default="af_bella", help="Default commercial voice id or voicebox:<profile>")
    c.add_argument("--voice-consent", help="Voice consent attestation (required for voicebox: voices)")
    c.add_argument("--style", choices=STYLE_PRESETS, default="studio_clean", help="Framing preset")
    c.add_argument("--watermark", default="AI-GENERATED SELF-AVATAR", help="Mandatory AI disclosure watermark text")
    c.set_defaults(func=_create)

    c = ss.add_parser("list", help="List your custom self-avatars")
    c.add_argument("--limit", type=int, default=50, help="Maximum rows (1-100)")
    c.set_defaults(func=_list)

    c = ss.add_parser("show", help="Show one custom self-avatar")
    c.add_argument("avatar_id")
    c.set_defaults(func=_show)

    c = ss.add_parser("update", help="Update mutable defaults on a custom self-avatar")
    c.add_argument("avatar_id")
    c.add_argument("--name", help="New display name")
    c.add_argument("--description", help="New description")
    c.add_argument("--voice", help="New default voice id")
    c.add_argument("--voice-consent", help="Voice consent attestation (required for voicebox: voices)")
    c.add_argument("--style", choices=STYLE_PRESETS, help="New framing preset")
    c.add_argument("--watermark", help="New AI disclosure watermark text")
    c.set_defaults(func=_update)

    c = ss.add_parser("delete", help="Permanently delete a custom self-avatar, recordings, and all renders")
    c.add_argument("avatar_id")
    c.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    c.set_defaults(func=_delete)

    c = ss.add_parser("consent", help="Inspect the recorded consent attestation and hashes for a self-avatar")
    c.add_argument("avatar_id")
    c.set_defaults(func=_consent)

    c = ss.add_parser("media", help="Download portrait.png, source_video, or consent_recording")
    c.add_argument("avatar_id")
    c.add_argument("kind", choices=MEDIA_KINDS)
    c.add_argument("-o", "--out", required=True, help="Destination file path")
    c.add_argument("--yes", action="store_true", help="Overwrite destination without prompting")
    c.set_defaults(func=_media)

    c = ss.add_parser("render", help="Render a 9:16 talking-head MP4 using your custom self-avatar")
    c.add_argument("avatar_id")
    c.add_argument("--title", required=True, help="Video title")
    c.add_argument("--script", help="Spoken script text")
    c.add_argument("--script-file", help="Path to UTF-8 text file containing the script")
    c.add_argument("--voice", help="Override voice id")
    c.add_argument("--voice-consent", help="Voice consent attestation (required for voicebox: voices)")
    c.add_argument("--speed", type=float, default=1.0, help="Narration speed (0.7-1.3)")
    c.add_argument("--provider", default="native_self_lipsync", help="Commercial lip-sync provider")
    c.add_argument("--width", type=int, default=1080, help="Output width (default: 1080)")
    c.add_argument("--height", type=int, default=1920, help="Output height (default: 1920)")
    c.add_argument("--fps", type=int, default=30, choices=(24, 25, 30, 60), help="Frames per second")
    c.add_argument("--bg", default="#111827", help="Background hex color (#RRGGBB)")
    c.add_argument("--caption-style", choices=CAPTION_STYLES, default="clean", help="Burned-in caption style")
    c.add_argument("--watermark", help="Override AI disclosure watermark text")
    c.add_argument("-o", "--out", help="Optional path to download output.mp4 immediately")
    c.add_argument("--yes", action="store_true", help="Overwrite -o without prompting")
    c.set_defaults(func=_render)

    c = ss.add_parser("renders", help="List renders produced by one custom self-avatar")
    c.add_argument("avatar_id")
    c.add_argument("--limit", type=int, default=50, help="Maximum rows (1-100)")
    c.set_defaults(func=_renders_list)

    c = ss.add_parser("render-show", help="Show one self-avatar render")
    c.add_argument("avatar_id")
    c.add_argument("render_id")
    c.set_defaults(func=_render_show)

    c = ss.add_parser("provenance", help="Inspect AI-generated disclosure and provenance for one render")
    c.add_argument("avatar_id")
    c.add_argument("render_id")
    c.set_defaults(func=_provenance)

    c = ss.add_parser("download", help="Download a rendered artifact (output.mp4, preview.png, provenance.json, ...)")
    c.add_argument("avatar_id")
    c.add_argument("render_id")
    c.add_argument("artifact", choices=ARTIFACTS)
    c.add_argument("-o", "--out", required=True, help="Destination file path")
    c.add_argument("--yes", action="store_true", help="Overwrite destination without prompting")
    c.set_defaults(func=_download)

    c = ss.add_parser("render-delete", help="Delete one self-avatar render and its artifacts")
    c.add_argument("avatar_id")
    c.add_argument("render_id")
    c.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    c.set_defaults(func=_render_delete)
