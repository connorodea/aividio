"""`video-studio voice-studio`: tenant-private voice cloning, voice design, and voice changer (VS-10-006).

video-studio voice-studio models [--capability clone|design|change] [--json]
video-studio voice-studio consent-phrase [--speaker-name NAME] [--json]
video-studio voice-studio list [--kind cloned|designed] [--json]
video-studio voice-studio show <VOICE_ID> [--json]
video-studio voice-studio clone <NAME> --sample-upload-id UUID --consent-upload-id UUID --consent-phrase-id ID
                                --speaker-name NAME --rights-holder NAME --recorded-transcript TEXT --statement TEXT
                                --account-holder [--model ID] [--language LANG] [--description TEXT]
                                [--voicebox-profile-id ID] [--json]
video-studio voice-studio design <NAME> --description TEXT [--model ID] [--language LANG] [--gender ...]
                                 [--age-group ...] [--accent ...] [--tone ...] [--pitch ...] [--pace ...]
                                 [--warmth ...] [--json]
video-studio voice-studio update <VOICE_ID> [--name ...] [--description ...] [--pitch ...] [--pace ...] [--warmth ...]
                                 [--json]
video-studio voice-studio delete <VOICE_ID> [--yes] [--json]
video-studio voice-studio preview <VOICE_ID> -o <PATH.wav> [--json]
video-studio voice-studio synthesize <VOICE_ID> --text TEXT [--speed N] [-o <PATH.wav>] [--json]
video-studio voice-studio change --source-upload-id UUID --target-voice VOICE_ID --speaker-name NAME
                                 --rights-holder NAME --statement TEXT [--model ID] [--pitch-shift N] [--json]
video-studio voice-studio changes [--limit N] [--json]
video-studio voice-studio change-show <RUN_ID> [--json]
video-studio voice-studio change-download <RUN_ID> -o <PATH> [--json]
video-studio voice-studio change-delete <RUN_ID> [--yes] [--json]
"""

from __future__ import annotations

import argparse
import base64
from pathlib import Path
from typing import Any

CAPABILITY_CHOICES = ("clone", "design", "change")
KIND_CHOICES = ("cloned", "designed")
GENDER_CHOICES = ("female", "male", "neutral")
AGE_GROUP_CHOICES = ("young_adult", "adult", "middle_aged", "mature")
TONE_CHOICES = ("warm", "bright", "calm", "energetic", "authoritative", "conversational", "dramatic")


def _confirm_delete(label: str, args: argparse.Namespace) -> bool:
    from video_studio import cli, cli_output

    if getattr(args, "yes", False):
        return True
    if cli_output.is_no_input(args) or not cli_output.stdin_is_tty():
        raise cli_output.NoInputError(f"refusing to delete {label} without --yes in non-interactive mode")
    ans = cli._console().input(f"Permanently delete {label}? [y/N]: ").strip().lower()
    return ans in ("y", "yes")


def _models(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    data = cli._client().voice_studio_models(capability=args.capability)

    def _render_human() -> None:
        t = Table(title="Commercial-licensed Voice Studio models")
        for col in ("id", "name", "capabilities", "license", "provider"):
            t.add_column(col, overflow="fold")
        for m in data.get("models") or []:
            t.add_row(
                str(m.get("id") or ""),
                str(m.get("name") or ""),
                ", ".join(m.get("capabilities") or []),
                str(m.get("license") or ""),
                str(m.get("provider") or ""),
            )
        cli._console().print(t)

    cli_output.emit(data, _render_human, args=args)
    return 0


def _consent_phrase(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    data = cli._client().voice_consent_phrase(speaker_name=args.speaker_name)

    def _render_human() -> None:
        t = Table(title="Account-holder voice cloning consent phrase", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value", overflow="fold")
        t.add_row("phrase_id", str(data.get("phrase_id") or ""))
        t.add_row("phrase_text", str(data.get("phrase_text") or ""))
        t.add_row("policy", str(data.get("policy") or ""))
        cli._console().print(t)

    cli_output.emit(data, _render_human, args=args, quiet_value=str(data.get("phrase_id") or ""))
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().list_custom_voices(kind=args.kind)
    cli_output.emit_table(
        rows,
        ("voice_id", "kind", "name", "model", "license", "language"),
        lambda r: (
            str(r.get("voice_id") or r.get("id") or ""),
            str(r.get("kind") or ""),
            str(r.get("name") or ""),
            str(r.get("model_id") or ""),
            str(r.get("model_license") or ""),
            str(r.get("language") or ""),
        ),
        id_key="voice_id",
        title="Tenant-private custom voices",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().get_custom_voice(args.voice_id)

    def _render_human() -> None:
        t = Table(title=f"Custom voice {row.get('name', '')}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value", overflow="fold")
        for key in (
            "voice_id",
            "kind",
            "name",
            "description",
            "language",
            "model_id",
            "model_license",
            "commercial_use_permitted",
            "tenant_private",
            "watermark_id",
            "consent_phrase_id",
            "created_at",
        ):
            val = row.get(key)
            if val is not None and val != "":
                t.add_row(key, str(val))
        cli._console().print(t)

    cli_output.emit(row, _render_human, args=args, quiet_value=str(row.get("voice_id") or row.get("id") or ""))
    return 0


def _clone(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    consent = {
        "attested": True,
        "is_account_holder": bool(args.account_holder),
        "speaker_name": args.speaker_name,
        "rights_holder": args.rights_holder,
        "statement": args.statement,
        "scope": "self-voice-cloning",
        "consent_phrase_id": args.consent_phrase_id,
        "consent_recording_upload_id": args.consent_upload_id,
        "recorded_transcript": args.recorded_transcript,
    }
    row = cli._client().clone_voice(
        name=args.name,
        sample_upload_id=args.sample_upload_id,
        consent_attestation=consent,
        description=args.description or "",
        language=args.language,
        model_id=args.model,
        voicebox_profile_id=args.voicebox_profile_id,
    )
    cli_output.emit(
        row,
        lambda: cli._console().print(
            f"✓ cloned voice [bold]{row['name']}[/] ([magenta]{row['voice_id']}[/], license={row['model_license']})"
        ),
        args=args,
        quiet_value=str(row["voice_id"]),
    )
    return 0


def _design(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    row = cli._client().design_voice(
        name=args.name,
        description=args.description,
        language=args.language,
        model_id=args.model,
        gender=args.gender,
        age_group=args.age_group,
        accent=args.accent,
        tone=args.tone,
        pitch_semitones=args.pitch,
        pace=args.pace,
        warmth=args.warmth,
    )
    cli_output.emit(
        row,
        lambda: cli._console().print(
            f"✓ designed voice [bold]{row['name']}[/] ([magenta]{row['voice_id']}[/], license={row['model_license']})"
        ),
        args=args,
        quiet_value=str(row["voice_id"]),
    )
    return 0


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    fields: dict[str, Any] = {}
    if args.name is not None:
        fields["name"] = args.name
    if args.description is not None:
        fields["description"] = args.description
    if args.pitch is not None:
        fields["pitch_semitones"] = args.pitch
    if args.pace is not None:
        fields["pace"] = args.pace
    if args.warmth is not None:
        fields["warmth"] = args.warmth
    if not fields:
        return cli_output.emit_error(
            ValueError("nothing to update: pass --name, --description, --pitch, --pace, or --warmth"),
            args=args,
        )
    row = cli._client().update_custom_voice(args.voice_id, **fields)
    cli_output.emit(
        row,
        lambda: cli._console().print(f"✓ updated voice [bold]{row['name']}[/] ([magenta]{row['voice_id']}[/])"),
        args=args,
        quiet_value=str(row["voice_id"]),
    )
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"custom voice {args.voice_id}", args):
        return 1
    res = cli._client().delete_custom_voice(args.voice_id)
    cli_output.emit(
        res,
        lambda: cli._console().print(f"✓ deleted custom voice {args.voice_id}"),
        args=args,
        quiet_value=str(args.voice_id),
    )
    return 0


def _preview(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    out_path = cli._client().download_custom_voice_preview(args.voice_id, Path(args.out))
    payload = {"voice_id": args.voice_id, "path": str(out_path), "size_bytes": out_path.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"✓ saved preview to {out_path} ({payload['size_bytes']} bytes)"),
        args=args,
        quiet_value=str(out_path),
    )
    return 0


def _synthesize(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    res = cli._client().synthesize_custom_voice(args.voice_id, text=args.text, speed=args.speed)
    saved_path: str | None = None
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(res["audio_base64"]))
        saved_path = str(out)
    emit_payload = {k: v for k, v in res.items() if k != "audio_base64"}
    if saved_path:
        emit_payload["path"] = saved_path
    else:
        emit_payload["audio_base64"] = res["audio_base64"]

    def _render_human() -> None:
        dest = f" -> {saved_path}" if saved_path else ""
        cli._console().print(
            f"✓ synthesized {res['duration_ms']} ms ({res['size_bytes']} bytes, watermark={res['watermark_id']}){dest}"
        )

    cli_output.emit(emit_payload, _render_human, args=args, quiet_value=saved_path or str(res["sha256"]))
    return 0


def _change(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    consent = {
        "attested": True,
        "speaker_name": args.speaker_name,
        "rights_holder": args.rights_holder,
        "statement": args.statement,
        "scope": "voice-changer",
    }
    row = cli._client().change_voice(
        source_upload_id=args.source_upload_id,
        target_voice_id=args.target_voice,
        consent_attestation=consent,
        model_id=args.model,
        pitch_shift_semitones=args.pitch_shift,
    )
    cli_output.emit(
        row,
        lambda: cli._console().print(
            f"✓ converted {row['source_kind']} -> {row['output_format']} ([magenta]{row['id']}[/], "
            f"watermark={row['watermark_id']})"
        ),
        args=args,
        quiet_value=str(row["id"]),
    )
    return 0


def _changes(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().list_voice_changes(limit=args.limit)
    cli_output.emit_table(
        rows,
        ("id", "source_kind", "output_format", "target_voice_id", "model_id", "duration_ms"),
        lambda r: (
            str(r.get("id") or ""),
            str(r.get("source_kind") or ""),
            str(r.get("output_format") or ""),
            str(r.get("target_voice_id") or ""),
            str(r.get("model_id") or ""),
            str(r.get("duration_ms") or ""),
        ),
        id_key="id",
        title="Voice changer runs",
        args=args,
    )
    return 0


def _change_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    row = cli._client().get_voice_change(args.run_id)

    def _render_human() -> None:
        t = Table(title=f"Voice change run {row.get('id', '')}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value", overflow="fold")
        for key in (
            "id",
            "source_upload_id",
            "target_voice_id",
            "model_id",
            "model_license",
            "source_kind",
            "output_format",
            "duration_ms",
            "watermark_id",
            "output_sha256",
            "created_at",
        ):
            val = row.get(key)
            if val is not None:
                t.add_row(key, str(val))
        cli._console().print(t)

    cli_output.emit(row, _render_human, args=args, quiet_value=str(row.get("id") or ""))
    return 0


def _change_download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    out_path = cli._client().download_voice_change_output(args.run_id, Path(args.out))
    payload = {"run_id": args.run_id, "path": str(out_path), "size_bytes": out_path.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"✓ saved converted output to {out_path} ({payload['size_bytes']} bytes)"),
        args=args,
        quiet_value=str(out_path),
    )
    return 0


def _change_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"voice change run {args.run_id}", args):
        return 1
    res = cli._client().delete_voice_change(args.run_id)
    cli_output.emit(
        res,
        lambda: cli._console().print(f"✓ deleted voice change run {args.run_id}"),
        args=args,
        quiet_value=str(args.run_id),
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    group = cli.subcommands(
        sub,
        "voice-studio",
        help="Tenant-private voice cloning (self-only with consent), voice design, and voice changer",
    )

    p = group.add_parser("models", help="List commercial-licensed voice models and blocked non-commercial policy")
    p.add_argument("--capability", choices=CAPABILITY_CHOICES, help="Filter models by capability")
    p.set_defaults(func=_models)

    p = group.add_parser("consent-phrase", help="Fetch the required account-holder consent phrase to record")
    p.add_argument("--speaker-name", help="Account holder's name to include in the consent phrase")
    p.set_defaults(func=_consent_phrase)

    p = group.add_parser("list", help="List this tenant's private cloned and designed voices")
    p.add_argument("--kind", choices=KIND_CHOICES, help="Filter by cloned or designed voices")
    p.set_defaults(func=_list)

    p = group.add_parser("show", help="Inspect one tenant-private custom voice")
    p.add_argument("voice_id", help="Custom voice UUID or custom:<uuid>")
    p.set_defaults(func=_show)

    p = group.add_parser("clone", help="Clone the account holder's voice with a recorded consent phrase")
    p.add_argument("name", help="Display name for the cloned voice")
    p.add_argument("--sample-upload-id", required=True, help="Ready audio upload UUID of your voice sample")
    p.add_argument("--consent-upload-id", required=True, help="Ready audio upload UUID of your spoken consent phrase")
    p.add_argument("--consent-phrase-id", required=True, help="Phrase ID from `voice-studio consent-phrase`")
    p.add_argument("--speaker-name", required=True, help="Account holder's full name")
    p.add_argument("--rights-holder", required=True, help="Rights holder name (the account holder)")
    p.add_argument("--recorded-transcript", required=True, help="Spoken consent phrase recorded in the consent audio")
    p.add_argument("--statement", required=True, help="Explicit consent attestation statement (>=10 chars)")
    p.add_argument(
        "--account-holder",
        action="store_true",
        help="Confirm this voice belongs exclusively to the account holder (required)",
    )
    p.add_argument("--model", help="Commercial-licensed cloning model ID (default: openvoice-v2)")
    p.add_argument("--language", default="en-us", help="Language code (default: en-us)")
    p.add_argument("--description", default="", help="Optional notes for this voice")
    p.add_argument("--voicebox-profile-id", help="Optional profile ID on the tenant's connected Voicebox server")
    p.set_defaults(func=_clone)

    p = group.add_parser("design", help="Design a reusable commercial synthetic voice from a text description")
    p.add_argument("name", help="Display name for the designed voice")
    p.add_argument("--description", required=True, help="Vocal traits description (pitch, warmth, accent, pace)")
    p.add_argument("--model", help="Commercial-licensed voice design model ID (default: kokoro-design)")
    p.add_argument("--language", help="Language code override (e.g. en-us, en-gb)")
    p.add_argument("--gender", choices=GENDER_CHOICES, help="Voice gender trait")
    p.add_argument("--age-group", choices=AGE_GROUP_CHOICES, help="Voice age group trait")
    p.add_argument("--accent", help="Accent trait (e.g. american, british)")
    p.add_argument("--tone", choices=TONE_CHOICES, help="Voice tone preset")
    p.add_argument("--pitch", type=float, help="Pitch shift in semitones (-6.0 to 6.0)")
    p.add_argument("--pace", type=float, help="Speech pace multiplier (0.7 to 1.3)")
    p.add_argument("--warmth", type=float, help="Acoustic warmth (0.0 to 1.0)")
    p.set_defaults(func=_design)

    p = group.add_parser("update", help="Update a tenant-private custom voice's metadata or acoustic parameters")
    p.add_argument("voice_id", help="Custom voice UUID or custom:<uuid>")
    p.add_argument("--name", help="New display name")
    p.add_argument("--description", help="New description")
    p.add_argument("--pitch", type=float, help="Pitch shift in semitones (-6.0 to 6.0)")
    p.add_argument("--pace", type=float, help="Speech pace multiplier (0.7 to 1.3)")
    p.add_argument("--warmth", type=float, help="Acoustic warmth (0.0 to 1.0)")
    p.set_defaults(func=_update)

    p = group.add_parser("delete", help="Permanently delete a tenant-private custom voice and scrub its files")
    p.add_argument("voice_id", help="Custom voice UUID or custom:<uuid>")
    p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_delete)

    p = group.add_parser("preview", help="Download a custom voice's watermarked WAV preview")
    p.add_argument("voice_id", help="Custom voice UUID or custom:<uuid>")
    p.add_argument("-o", "--out", required=True, help="Output WAV file path")
    p.set_defaults(func=_preview)

    p = group.add_parser("synthesize", help="Synthesize speech with a tenant-private custom voice")
    p.add_argument("voice_id", help="Custom voice UUID or custom:<uuid>")
    p.add_argument("--text", required=True, help="Text to narrate (1-2000 chars)")
    p.add_argument("--speed", type=float, help="Speed multiplier (0.7 to 1.3)")
    p.add_argument("-o", "--out", help="Optional path to save decoded WAV output")
    p.set_defaults(func=_synthesize)

    p = group.add_parser("change", help="Convert voice on an uploaded audio or video (requires consent)")
    p.add_argument("--source-upload-id", required=True, help="Ready audio or video upload UUID")
    p.add_argument("--target-voice", required=True, help="Target voice ID (custom:<uuid>, voicebox:<id>, or Kokoro)")
    p.add_argument("--speaker-name", required=True, help="Consenting source speaker name")
    p.add_argument("--rights-holder", required=True, help="Rights holder granting consent")
    p.add_argument("--statement", required=True, help="Explicit consent attestation statement (>=10 chars)")
    p.add_argument("--model", help="Commercial-licensed voice changer model ID (default: openvoice-v2)")
    p.add_argument("--pitch-shift", type=float, help="Optional pitch shift override (-6.0 to 6.0 semitones)")
    p.set_defaults(func=_change)

    p = group.add_parser("changes", help="List this tenant's voice-changer runs")
    p.add_argument("--limit", type=int, default=50, help="Maximum runs to return (1-200)")
    p.set_defaults(func=_changes)

    p = group.add_parser("change-show", help="Inspect one voice-changer conversion run")
    p.add_argument("run_id", help="Voice change run UUID")
    p.set_defaults(func=_change_show)

    p = group.add_parser("change-download", help="Download a voice-changer converted audio or video output")
    p.add_argument("run_id", help="Voice change run UUID")
    p.add_argument("-o", "--out", required=True, help="Destination file path")
    p.set_defaults(func=_change_download)

    p = group.add_parser("change-delete", help="Delete a voice-changer run and scrub its output file")
    p.add_argument("run_id", help="Voice change run UUID")
    p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    p.set_defaults(func=_change_delete)
