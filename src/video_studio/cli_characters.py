"""`video-studio characters` and `video-studio photo-effects` CLI groups (VS-10-008).

Every command calls the real HTTP API via `Client`, supports `--json` (one JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with semantic non-zero codes on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CHARACTER_KINDS: tuple[str, ...] = ("rig", "doodle", "photo_reference")
RIGHTS_BASES: tuple[str, ...] = ("original", "customer-owned", "cleared-commercial-license", "public-domain")
ASPECTS: tuple[str, ...] = ("vertical", "portrait45", "square", "landscape")
EFFECT_PRESETS: tuple[str, ...] = (
    "ken_burns_zoom_in",
    "ken_burns_zoom_out",
    "cinematic_push",
    "dramatic_pull",
    "pan_left",
    "pan_right",
    "parallax_drift",
    "noir_push",
    "warm_glow",
    "static_portrait",
)


def _require_file(raw: str, label: str) -> Path:
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    return path


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _build_consent(args: argparse.Namespace) -> dict[str, Any] | None:
    who = getattr(args, "consent_who", None)
    scope = getattr(args, "consent_scope", None)
    when = getattr(args, "consent_when", None)
    attested_by = getattr(args, "consent_attested_by", None)
    if who is None and scope is None and when is None and attested_by is None:
        return None
    return {
        "who": who or "",
        "when": when or datetime.now(UTC).isoformat(),
        "scope": scope or "",
        "confirmed": True,
        "attested_by": attested_by,
    }


def _emit_character(char: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Character {char['name']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("id", str(char["id"]))
        t.add_row("name", str(char["name"]))
        t.add_row("kind", str(char["kind"]))
        t.add_row("rig_id", str(char.get("rig_id") or "—"))
        t.add_row("training_status", f"{char['training_status']} (v{char.get('training_version', 0)})")
        t.add_row("identity_hash", str(char.get("identity_hash") or "—"))
        t.add_row("references", str(char.get("reference_count", 0)))
        t.add_row("jobs_used_count", str(char.get("jobs_used_count", 0)))
        t.add_row("depicts_real_person", "yes" if char.get("depicts_real_person") else "no")
        t.add_row("rights_basis", str(char.get("rights_basis") or ""))
        cli._console().print(t)

    cli_output.emit(char, _human, args=args, quiet_value=str(char["id"]))


def _emit_clip(clip: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Photo Effect Clip {clip['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("id", str(clip["id"]))
        t.add_row("effect", f"{clip['effect']} (motion={clip['motion']})")
        t.add_row("canvas", f"{clip['width']}x{clip['height']} @ {clip['fps']}fps ({clip['aspect']})")
        t.add_row("duration_ms", str(clip["duration_ms"]))
        t.add_row("caption_text", str(clip.get("caption_text") or "—"))
        t.add_row("character_id", str(clip.get("character_id") or "—"))
        t.add_row("output_size_bytes", str(clip.get("output_size_bytes", 0)))
        t.add_row("depicts_real_person", "yes" if clip.get("depicts_real_person") else "no")
        cli._console().print(t)

    cli_output.emit(clip, _human, args=args, quiet_value=str(clip["id"]))


# ---------- Character handlers ----------


def _rigs(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().character_rigs()
    cli_output.emit_table(
        rows,
        ("rig_id", "version", "parts", "rights_basis"),
        lambda r: (
            str(r["rig_id"]),
            str(r["version"]),
            str(len(r.get("parts") or [])),
            str(r["rights_basis"]),
        ),
        title="Available Character Rigs",
        empty_message="No built-in rigs available.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _char_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().characters()
    cli_output.emit_table(
        rows,
        ("id", "name", "kind", "status", "version", "refs", "jobs"),
        lambda r: (
            str(r["id"]),
            str(r["name"]),
            str(r["kind"]),
            str(r["training_status"]),
            f"v{r.get('training_version', 0)}",
            str(r.get("reference_count", 0)),
            str(r.get("jobs_used_count", 0)),
        ),
        title="Consistent Characters",
        empty_message="No characters configured.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _char_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    char = cli._client().character(args.character_id)
    _emit_character(char, args)
    return cli_output.EXIT_OK


def _char_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    ref_paths: list[Path] = []
    try:
        for raw in args.reference or []:
            ref_paths.append(_require_file(raw, "reference"))
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")

    depicts_real_person: bool | None = None
    if args.real_person:
        depicts_real_person = True
    elif args.not_real_person:
        depicts_real_person = False

    c = cli._client()
    char = c.create_character(
        args.name,
        kind=args.kind,
        slug=args.slug,
        description=args.description,
        appearance_notes=args.appearance_notes,
        rig_id=args.rig_id,
        default_voice=args.default_voice,
        depicts_real_person=depicts_real_person,
        consent_attestation=_build_consent(args),
        rights_basis=args.rights_basis,
    )
    cid = str(char["id"])
    for path in ref_paths:
        char = c.upload_character_reference(cid, path)
    if args.train:
        res = c.train_character(cid)
        char = res["character"]
    _emit_character(char, args, title=f"Created Character {char['name']}")
    return cli_output.EXIT_OK


def _char_update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    char = cli._client().update_character(
        args.character_id,
        name=args.name,
        description=args.description,
        appearance_notes=args.appearance_notes,
        default_voice=args.default_voice,
        consent_attestation=_build_consent(args),
    )
    _emit_character(char, args, title=f"Updated Character {char['name']}")
    return cli_output.EXIT_OK


def _char_add_reference(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        path = _require_file(args.file, "reference")
    except FileNotFoundError as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")
    char = cli._client().upload_character_reference(args.character_id, path, label=args.label)
    _emit_character(char, args, title=f"Reference Added to {char['name']}")
    return cli_output.EXIT_OK


def _char_set_rig(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    try:
        svg_path = _require_file(args.svg, "rig SVG")
        manifest_path = _require_file(args.manifest, "rig manifest")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError) as exc:
        return cli_output.emit_error(exc, args=args, code="usage_error")
    char = cli._client().upload_character_rig(
        args.character_id,
        svg_path.read_text(encoding="utf-8"),
        manifest,
    )
    _emit_character(char, args, title=f"Custom Rig Uploaded for {char['name']}")
    return cli_output.EXIT_OK


def _char_train(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    res = cli._client().train_character(args.character_id, force=args.force)
    char = res["character"]

    def _human() -> None:
        state = "retrained" if res.get("retrained") else "reused existing training"
        cli._console().print(
            f"[green]Character {char['name']} ready[/green] ({state}, v{char['training_version']}, "
            f"identity={char.get('identity_hash', '')[:16]})"
        )

    cli_output.emit(res, _human, args=args, quiet_value=str(char["id"]))
    return cli_output.EXIT_OK


def _char_pose_sheet(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    dest = Path(args.output)
    saved = cli._client().download_character_pose_sheet(args.character_id, dest)
    payload = {"character_id": args.character_id, "output": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"Saved pose sheet to {saved} ({payload['size_bytes']} bytes)"),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _char_render_job(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    job = cli._client().create_character_job(
        args.character_id,
        args.topic,
        template=args.template,
        script=args.script,
        voice=args.voice,
        speed=args.speed,
        idempotency_key=args.idempotency_key,
    )
    cli_output.emit(
        job,
        lambda: cli._console().print(f"Queued job {job['id']} using character {args.character_id}"),
        args=args,
        quiet_value=str(job["id"]),
    )
    return cli_output.EXIT_OK


def _char_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete character {args.character_id} and its stored reference files?", args):
        return cli_output.emit_error("cancelled", args=args, code="cancelled")
    res = cli._client().delete_character(args.character_id)
    cli_output.emit(
        res,
        lambda: cli._console().print(f"Deleted character {res['id']}"),
        args=args,
        quiet_value=str(res["id"]),
    )
    return cli_output.EXIT_OK


# ---------- Photo-effects handlers ----------


def _pe_presets(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().photo_effect_presets()
    cli_output.emit_table(
        rows,
        ("id", "motion", "look", "description"),
        lambda r: (str(r["id"]), str(r["motion"]), str(r["look"]), str(r["description"])),
        title="Photo-to-Effect Presets",
        empty_message="No presets available.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _pe_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    sources = sum(bool(x) for x in (args.image, args.character_id, args.media_id))
    if sources != 1:
        return cli_output.emit_error(
            "provide exactly one of --image, --character-id, or --media-id",
            args=args,
            code="usage_error",
        )
    depicts_real_person: bool | None = None
    if args.real_person:
        depicts_real_person = True
    elif args.not_real_person:
        depicts_real_person = False
    consent = _build_consent(args)
    c = cli._client()

    if args.image:
        try:
            img_path = _require_file(args.image, "image")
        except FileNotFoundError as exc:
            return cli_output.emit_error(exc, args=args, code="usage_error")
        clip = c.upload_photo_effect(
            img_path,
            effect=args.effect,
            duration_s=args.duration,
            aspect=args.aspect,
            fps=args.fps,
            caption_text=args.caption,
            depicts_real_person=True if depicts_real_person is None else depicts_real_person,
            consent_attestation=consent,
            rights_basis=args.rights_basis or "customer-owned",
        )
    else:
        clip = c.create_photo_effect(
            character_id=args.character_id,
            source_media_id=args.media_id,
            effect=args.effect,
            duration_s=args.duration,
            aspect=args.aspect,
            fps=args.fps,
            caption_text=args.caption,
            depicts_real_person=depicts_real_person,
            consent_attestation=consent,
            rights_basis=args.rights_basis,
        )

    if args.download:
        saved = c.download_photo_effect_file(str(clip["id"]), "output.mp4", Path(args.download))
        clip = {**clip, "downloaded_to": str(saved)}

    _emit_clip(clip, args, title=f"Rendered Photo Effect Clip {clip['id']}")
    return cli_output.EXIT_OK


def _pe_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    rows = cli._client().photo_effects()
    cli_output.emit_table(
        rows,
        ("id", "effect", "canvas", "duration_ms", "size_bytes"),
        lambda r: (
            str(r["id"]),
            str(r["effect"]),
            f"{r['width']}x{r['height']}@{r['fps']}",
            str(r["duration_ms"]),
            str(r["output_size_bytes"]),
        ),
        title="Photo-to-Effect Clips",
        empty_message="No photo-effect clips yet.",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _pe_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    clip = cli._client().photo_effect(args.clip_id)
    _emit_clip(clip, args)
    return cli_output.EXIT_OK


def _pe_download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    saved = cli._client().download_photo_effect_file(args.clip_id, args.file, Path(args.output))
    payload = {"clip_id": args.clip_id, "file": args.file, "output": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"Downloaded {args.file} to {saved} ({payload['size_bytes']} bytes)"),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _pe_delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete photo-effect clip {args.clip_id}?", args):
        return cli_output.emit_error("cancelled", args=args, code="cancelled")
    res = cli._client().delete_photo_effect(args.clip_id)
    cli_output.emit(
        res,
        lambda: cli._console().print(f"Deleted photo-effect clip {res['id']}"),
        args=args,
        quiet_value=str(res["id"]),
    )
    return cli_output.EXIT_OK


def _add_consent_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--consent-who", help="Name/identifier of the depicted person who gave consent")
    parser.add_argument("--consent-when", help="Timezone-aware ISO-8601 timestamp when consent was recorded")
    parser.add_argument("--consent-scope", help="Permitted scope of likeness usage")
    parser.add_argument("--consent-attested-by", help="Who recorded/verified the consent attestation")


def register(sub: argparse._SubParsersAction) -> None:
    # 1. `video-studio characters`
    p = sub.add_parser("characters", help="Manage consistent characters trained once and reused across jobs")
    cs = p.add_subparsers(dest="characters_command", required=True)

    p_rigs = cs.add_parser("rigs", help="List built-in commercial-safe VS-14 SVG character rigs")
    p_rigs.set_defaults(func=_rigs)

    p_list = cs.add_parser("list", help="List this tenant's consistent characters")
    p_list.set_defaults(func=_char_list)

    p_show = cs.add_parser("show", help="Inspect one character")
    p_show.add_argument("character_id", help="Character UUID")
    p_show.set_defaults(func=_char_show)

    p_create = cs.add_parser("create", help="Create a consistent character (rig, doodle, or photo_reference)")
    p_create.add_argument("name", help="Display name for the character")
    p_create.add_argument("--kind", choices=CHARACTER_KINDS, default="rig", help="Character backing kind")
    p_create.add_argument("--slug", help="Optional URL-safe slug")
    p_create.add_argument("--description", help="Character description")
    p_create.add_argument("--appearance-notes", help="Consistent wardrobe / visual identity notes")
    p_create.add_argument("--rig-id", help="Built-in VS-14 rig id (bobbin, stilt, tuff) or 'custom'")
    p_create.add_argument("--default-voice", help="Default TTS voice id for jobs reusing this character")
    p_create.add_argument("--rights-basis", choices=RIGHTS_BASES, help="Commercial rights basis")
    rp_grp = p_create.add_mutually_exclusive_group()
    rp_grp.add_argument("--real-person", action="store_true", help="Character depicts a real person (requires consent)")
    rp_grp.add_argument("--not-real-person", action="store_true", help="Character is fictional/non-human")
    _add_consent_flags(p_create)
    p_create.add_argument("--reference", action="append", help="Reference PNG/JPEG/WebP path (repeatable)")
    p_create.add_argument("--train", action="store_true", help="Compile/train immediately after creating")
    p_create.set_defaults(func=_char_create)

    p_upd = cs.add_parser("update", help="Update character metadata or consent attestation")
    p_upd.add_argument("character_id", help="Character UUID")
    p_upd.add_argument("--name", help="New display name")
    p_upd.add_argument("--description", help="Updated description")
    p_upd.add_argument("--appearance-notes", help="Updated appearance notes")
    p_upd.add_argument("--default-voice", help="Updated default TTS voice")
    _add_consent_flags(p_upd)
    p_upd.set_defaults(func=_char_update)

    p_ref = cs.add_parser("add-reference", help="Upload a reference photo (PNG/JPEG/WebP) to a character")
    p_ref.add_argument("character_id", help="Character UUID")
    p_ref.add_argument("file", help="Path to PNG/JPEG/WebP reference photo")
    p_ref.add_argument("--label", help="Optional label (e.g. front, profile, smiling)")
    p_ref.set_defaults(func=_char_add_reference)

    p_rig = cs.add_parser("set-rig", help="Attach a custom VS-14 SVG rig and rig.json manifest")
    p_rig.add_argument("character_id", help="Character UUID")
    p_rig.add_argument("--svg", required=True, help="Path to layered character.svg")
    p_rig.add_argument("--manifest", required=True, help="Path to rig.json manifest")
    p_rig.set_defaults(func=_char_set_rig)

    p_train = cs.add_parser("train", help="Train/compile a character once into an immutable identity pack")
    p_train.add_argument("character_id", help="Character UUID")
    p_train.add_argument("--force", action="store_true", help="Force re-compilation even if inputs are unchanged")
    p_train.set_defaults(func=_char_train)

    p_sheet = cs.add_parser("pose-sheet", help="Download the trained character's pose/reference sheet PNG")
    p_sheet.add_argument("character_id", help="Character UUID")
    p_sheet.add_argument("-o", "--output", required=True, help="Output PNG file path")
    p_sheet.set_defaults(func=_char_pose_sheet)

    p_job = cs.add_parser("render-job", help="Queue a video job reusing a trained character")
    p_job.add_argument("character_id", help="Trained character UUID")
    p_job.add_argument("topic", help="Video topic")
    p_job.add_argument("--template", default="bold", help="Video template (default: bold)")
    p_job.add_argument("--script", help="Optional custom narration script")
    p_job.add_argument("--voice", help="Override TTS voice")
    p_job.add_argument("--speed", type=float, help="Narration speed")
    p_job.add_argument("--idempotency-key", help="Optional Idempotency-Key header")
    p_job.set_defaults(func=_char_render_job)

    p_del = cs.add_parser("delete", help="Delete a character and unlink its files")
    p_del.add_argument("character_id", help="Character UUID")
    p_del.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    p_del.set_defaults(func=_char_delete)

    # 2. `video-studio photo-effects`
    pe = sub.add_parser("photo-effects", help="Render photo-to-effect MP4 clips from a single image or character")
    pes = pe.add_subparsers(dest="photo_effects_command", required=True)

    pe_pre = pes.add_parser("presets", help="List supported photo-to-effect presets and motions")
    pe_pre.set_defaults(func=_pe_presets)

    pe_create = pes.add_parser("create", help="Render a photo-to-effect clip from one image, media item, or character")
    pe_create.add_argument("--image", help="Path to a local PNG/JPEG/WebP image")
    pe_create.add_argument("--character-id", help="Trained character UUID to animate")
    pe_create.add_argument("--media-id", help="Tenant media library image UUID")
    pe_create.add_argument("--effect", choices=EFFECT_PRESETS, default="ken_burns_zoom_in", help="Effect preset")
    pe_create.add_argument("--duration", type=float, default=4.0, help="Clip duration in seconds (2..15)")
    pe_create.add_argument("--aspect", choices=ASPECTS, default="vertical", help="Output aspect ratio")
    pe_create.add_argument("--fps", type=int, choices=(24, 30), default=30, help="Output framerate")
    pe_create.add_argument("--caption", help="Optional burned-in caption text")
    pe_create.add_argument("--rights-basis", choices=RIGHTS_BASES, help="Commercial rights basis")
    pe_rp = pe_create.add_mutually_exclusive_group()
    pe_rp.add_argument("--real-person", action="store_true", help="Photo depicts a real person (requires consent)")
    pe_rp.add_argument("--not-real-person", action="store_true", help="Photo does not depict a real person")
    _add_consent_flags(pe_create)
    pe_create.add_argument("--download", help="Download the rendered output.mp4 to this path")
    pe_create.set_defaults(func=_pe_create)

    pe_list = pes.add_parser("list", help="List this tenant's photo-to-effect clips")
    pe_list.set_defaults(func=_pe_list)

    pe_show = pes.add_parser("show", help="Inspect one photo-to-effect clip and its ffprobe verification")
    pe_show.add_argument("clip_id", help="Photo-effect clip UUID")
    pe_show.set_defaults(func=_pe_show)

    pe_dl = pes.add_parser("download", help="Download output.mp4 or verify.json for a photo-to-effect clip")
    pe_dl.add_argument("clip_id", help="Photo-effect clip UUID")
    pe_dl.add_argument(
        "--file", choices=("output.mp4", "verify.json"), default="output.mp4", help="Artifact to download"
    )
    pe_dl.add_argument("-o", "--output", required=True, help="Destination file path")
    pe_dl.set_defaults(func=_pe_download)

    pe_del = pes.add_parser("delete", help="Delete a photo-to-effect clip and unlink its files")
    pe_del.add_argument("clip_id", help="Photo-effect clip UUID")
    pe_del.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    pe_del.set_defaults(func=_pe_delete)
