"""`video-studio channel-studio` CLI group: faceless YouTube channel factory.

Every command calls the real HTTP API via `Client`, supports `--json` (one JSON document on stdout,
nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits
non-zero on error.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Any


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _emit_json_or_pretty(data: Any, args: argparse.Namespace, *, quiet_value: str | None = None) -> None:
    from video_studio import cli, cli_output

    cli_output.emit(
        data,
        lambda: cli._console().print_json(json.dumps(data)),
        args=args,
        quiet_value=quiet_value,
    )


def _fail(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


# ---------- Wizard handlers ----------


def _wizard_research(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().channel_studio_research_niches(args.niches, use_live_youtube=args.live_youtube)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res.get("recommended_niche", "")))
    return 0


def _wizard_style_frame(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    palette = [c.strip() for c in args.palette.split(",") if c.strip()] if args.palette else None
    try:
        res = cli._client().channel_studio_style_frame(
            niche=args.niche,
            look_prompt=args.look,
            style_id=args.style_id,
            palette=palette,
            aspect=args.aspect,
        )
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res.get("style_frame_id", "")))
    return 0


def _wizard_voice_samples(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    styles = [s.strip() for s in args.styles.split(",") if s.strip()] if args.styles else None
    voice_ids = [v.strip() for v in args.voices.split(",") if v.strip()] if args.voices else None
    try:
        res = cli._client().channel_studio_voice_samples(
            niche=args.niche,
            sample_text=args.text,
            styles=styles,
            voice_ids=voice_ids,
        )
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args)
    return 0


# ---------- Channel CRUD & Art handlers ----------


def _list_channels(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().channel_studio_channels()
    except ClientError as exc:
        return _fail(exc)
    cli_output.emit_table(
        rows,
        ("id", "slug", "name", "niche", "voice", "aspect"),
        lambda r: (
            str(r["id"]),
            str(r["slug"]),
            str(r["name"]),
            str(r["niche"]),
            str(r["narrator_voice"]),
            str(r["aspect"]),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _create_channel(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict[str, Any] = {
        "slug": args.slug,
        "name": args.name,
        "niche": args.niche,
        "audience": args.audience,
        "tone": args.tone,
        "look_prompt": args.look,
        "narrator_voice": args.voice,
        "narrator_voice_style": args.voice_style,
        "episode_length_s": args.length,
        "aspect": args.aspect,
        "drift_threshold": args.drift_threshold,
        "max_scene_retries": args.max_retries,
    }
    if args.style_frame_id:
        body["style_frame_id"] = args.style_frame_id
    if args.character_id:
        body["character_id"] = args.character_id
    try:
        res = cli._client().create_channel_studio(body)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _show_channel(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().channel_studio_channel(args.channel_id)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _update_channel(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict[str, Any] = {}
    for flag, key in (
        ("name", "name"),
        ("niche", "niche"),
        ("audience", "audience"),
        ("tone", "tone"),
        ("look", "look_prompt"),
        ("voice", "narrator_voice"),
        ("voice_style", "narrator_voice_style"),
        ("length", "episode_length_s"),
        ("aspect", "aspect"),
        ("drift_threshold", "drift_threshold"),
        ("max_retries", "max_scene_retries"),
    ):
        val = getattr(args, flag, None)
        if val is not None:
            body[key] = val
    try:
        res = cli._client().update_channel_studio(args.channel_id, body)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _delete_channel(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if not _confirm_delete(f"Delete channel studio {args.channel_id}?", args):
        return 1
    try:
        res = cli._client().delete_channel_studio(args.channel_id)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(args.channel_id))
    return 0


def _channel_art(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    cast = [c.strip() for c in args.cast.split(",") if c.strip()] if args.cast else None
    try:
        res = cli._client().generate_channel_studio_art(args.channel_id, cast_labels=cast)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args)
    return 0


# ---------- Episode & Batch handlers ----------


def _episode_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict[str, Any] = {
        "topic": args.topic,
        "render_mp4": not args.no_render,
    }
    if args.title:
        body["title"] = args.title
    if args.aspect:
        body["aspect"] = args.aspect
    if args.duration is not None:
        body["duration_s"] = args.duration
    if args.drift_threshold is not None:
        body["drift_threshold"] = args.drift_threshold
    if args.max_retries is not None:
        body["max_scene_retries"] = args.max_retries
    try:
        res = cli._client().create_channel_studio_episode(args.channel_id, body)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _episode_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().channel_studio_episodes(channel_id=args.channel_id)
    except ClientError as exc:
        return _fail(exc)
    cli_output.emit_table(
        rows,
        ("id", "ep#", "topic", "status", "approval", "publish_ok"),
        lambda r: (
            str(r["id"]),
            str(r.get("episode_number", "")),
            str(r["topic"])[:44],
            str(r["status"]),
            str(r["approval_status"]),
            "yes" if r.get("publish_authorized") else "no",
        ),
        id_key="id",
        args=args,
    )
    return 0


def _episode_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().channel_studio_episode(args.episode_id)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _episode_approve(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().approve_channel_studio_episode(args.episode_id, notes=args.notes)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _episode_reject(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().reject_channel_studio_episode(args.episode_id, notes=args.notes)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _episode_download(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    dest = Path(args.output) if args.output else Path(args.filename)
    try:
        saved = cli._client().download_channel_studio_episode_file(args.episode_id, args.filename, dest)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(
        {"episode_id": args.episode_id, "filename": args.filename, "path": str(saved)}, args, quiet_value=str(saved)
    )
    return 0


def _batch_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict[str, Any] = {
        "topics": args.topics,
        "render_mp4": args.render,
    }
    if args.name:
        body["name"] = args.name
    try:
        res = cli._client().create_channel_studio_batch(args.channel_id, body)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


def _batch_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().channel_studio_batches(channel_id=args.channel_id)
    except ClientError as exc:
        return _fail(exc)
    cli_output.emit_table(
        rows,
        ("id", "channel_id", "name", "episodes", "status"),
        lambda r: (
            str(r["id"]),
            str(r["channel_id"]),
            str(r["name"]),
            str(r.get("episode_count", len(r.get("episode_ids", [])))),
            str(r["status"]),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _batch_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().channel_studio_batch(args.batch_id)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args, quiet_value=str(res["id"]))
    return 0


# ---------- Packaging & Thumbnail handlers ----------


def _packaging_generate(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    concepts = args.concept if args.concept else None
    try:
        res = cli._client().generate_channel_studio_packaging(args.episode_id, concepts=concepts)
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args)
    return 0


def _packaging_legibility(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    path = Path(args.image)
    if not path.is_file():
        return _fail(FileNotFoundError(f"thumbnail image not found: {path}"))
    img_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    try:
        res = cli._client().check_channel_studio_thumbnail_legibility(
            img_b64,
            text_overlay=args.text or "",
            text_height_ratio=args.text_height_ratio,
            min_score=args.min_score,
        )
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args)
    return 0


def _packaging_edit_region(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    region: str | dict[str, float] = args.region
    if args.region.strip().startswith("{"):
        try:
            region = json.loads(args.region)
        except ValueError as exc:
            return _fail(ValueError(f"invalid --region JSON: {exc}"))
    try:
        res = cli._client().edit_channel_studio_thumbnail_region(
            args.episode_id,
            thumbnail_index=args.thumbnail_index,
            instruction=args.instruction,
            region=region,
            operation=args.operation,
            strength=args.strength,
        )
    except ClientError as exc:
        return _fail(exc)
    _emit_json_or_pretty(res, args)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "channel-studio",
        help="Faceless YouTube channel factory: wizard, channel brains, drift-QA episodes, batches, packaging, art",
    )
    cs_sub = p.add_subparsers(dest="channel_studio_cmd", required=True, metavar="COMMAND")

    # wizard
    w = cs_sub.add_parser("wizard", help="Setup wizard: research niches, generate style frame, audition 2 voices")
    wsub = w.add_subparsers(dest="wizard_cmd", required=True, metavar="STEP")

    wr = wsub.add_parser("research", help="Rank candidate faceless niches by outliers and search demand")
    wr.add_argument("niches", nargs="+", help="Candidate niches (e.g. 'animal facts' 'stoic philosophy')")
    wr.add_argument("--live-youtube", action="store_true", help="Use live YouTube Data API when key is configured")
    wr.set_defaults(func=_wizard_research)

    ws = wsub.add_parser("style-frame", help="Generate a canonical style frame image and StyleBible from a look prompt")
    ws.add_argument("--niche", required=True)
    ws.add_argument("--look", required=True, help="Look prompt describing visual world and lighting")
    ws.add_argument("--style-id", default=None, help="Optional animation style preset id")
    ws.add_argument("--palette", default=None, help="Optional comma-separated hex palette")
    ws.add_argument("--aspect", choices=("vertical", "landscape", "square"), default="vertical")
    ws.set_defaults(func=_wizard_style_frame)

    wv = wsub.add_parser("voice-samples", help="Generate 2 narrator voice samples to audition")
    wv.add_argument("--niche", required=True)
    wv.add_argument("--text", default=None, help="Custom sample line to narrate")
    wv.add_argument("--styles", default="calm,playful", help="Two comma-separated voice styles")
    wv.add_argument("--voices", default=None, help="Optional two comma-separated voice IDs")
    wv.set_defaults(func=_wizard_voice_samples)

    # channel CRUD
    lc = cs_sub.add_parser("list", help="List this tenant's Channel Studio brains")
    lc.set_defaults(func=_list_channels)

    cc = cs_sub.add_parser("create", help="Create a new Channel Studio brain")
    cc.add_argument("--slug", required=True)
    cc.add_argument("--name", required=True)
    cc.add_argument("--niche", required=True)
    cc.add_argument("--audience", default="")
    cc.add_argument("--tone", default="")
    cc.add_argument("--look", default="", help="Look prompt")
    cc.add_argument("--style-frame-id", default=None, help="Style frame UUID from wizard style-frame")
    cc.add_argument("--character-id", default=None, help="Optional VS-10-008 consistent character UUID")
    cc.add_argument("--voice", default="af_heart")
    cc.add_argument("--voice-style", default="playful")
    cc.add_argument("--length", type=int, default=45, help="Episode length in seconds")
    cc.add_argument("--aspect", choices=("vertical", "landscape", "square"), default="vertical")
    cc.add_argument("--drift-threshold", type=float, default=0.72)
    cc.add_argument("--max-retries", type=int, default=2)
    cc.set_defaults(func=_create_channel)

    sc = cs_sub.add_parser("show", help="Show one Channel Studio brain")
    sc.add_argument("channel_id")
    sc.set_defaults(func=_show_channel)

    uc = cs_sub.add_parser("update", help="Update a Channel Studio brain")
    uc.add_argument("channel_id")
    uc.add_argument("--name", default=None)
    uc.add_argument("--niche", default=None)
    uc.add_argument("--audience", default=None)
    uc.add_argument("--tone", default=None)
    uc.add_argument("--look", default=None)
    uc.add_argument("--voice", default=None)
    uc.add_argument("--voice-style", default=None)
    uc.add_argument("--length", type=int, default=None)
    uc.add_argument("--aspect", choices=("vertical", "landscape", "square"), default=None)
    uc.add_argument("--drift-threshold", type=float, default=None)
    uc.add_argument("--max-retries", type=int, default=None)
    uc.set_defaults(func=_update_channel)

    dc = cs_sub.add_parser("delete", help="Delete a Channel Studio brain")
    dc.add_argument("channel_id")
    dc.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    dc.set_defaults(func=_delete_channel)

    ac = cs_sub.add_parser("art", help="Generate channel profile picture (800x800) and banner (2560x1440)")
    ac.add_argument("channel_id")
    ac.add_argument("--cast", default=None, help="Comma-separated cast labels for the banner")
    ac.set_defaults(func=_channel_art)

    # episode group
    ep = cs_sub.add_parser("episode", help="Produce, inspect, approve, reject, or download channel episodes")
    esub = ep.add_subparsers(dest="episode_cmd", required=True, metavar="COMMAND")

    ec = esub.add_parser("create", help="Run full episode pipeline with style-drift QA and self-review")
    ec.add_argument("channel_id")
    ec.add_argument("--topic", required=True)
    ec.add_argument("--title", default=None)
    ec.add_argument("--aspect", choices=("vertical", "landscape", "square"), default=None)
    ec.add_argument("--duration", type=int, default=None)
    ec.add_argument("--drift-threshold", type=float, default=None)
    ec.add_argument("--max-retries", type=int, default=None)
    ec.add_argument("--no-render", action="store_true", help="Skip MP4 render (run script + drift QA only)")
    ec.set_defaults(func=_episode_create)

    el = esub.add_parser("list", help="List episodes")
    el.add_argument("--channel-id", default=None)
    el.set_defaults(func=_episode_list)

    es = esub.add_parser("show", help="Show one episode including task list, QA report, and self-review")
    es.add_argument("episode_id")
    es.set_defaults(func=_episode_show)

    ea = esub.add_parser("approve", help="Approve episode for publishing (human approval gate)")
    ea.add_argument("episode_id")
    ea.add_argument("--notes", default="")
    ea.set_defaults(func=_episode_approve)

    er = esub.add_parser("reject", help="Reject episode before publishing")
    er.add_argument("episode_id")
    er.add_argument("--notes", default="")
    er.set_defaults(func=_episode_reject)

    ed = esub.add_parser("download", help="Download an episode artifact (output.mp4, qa_report.json, thumb_0.png)")
    ed.add_argument("episode_id")
    ed.add_argument("filename")
    ed.add_argument("-o", "--output", default=None)
    ed.set_defaults(func=_episode_download)

    # batch group
    bp = cs_sub.add_parser("batch", help="Produce N episodes in one request inheriting the channel brain")
    bsub = bp.add_subparsers(dest="batch_cmd", required=True, metavar="COMMAND")

    bc = bsub.add_parser("create", help="Create a batch of episodes from topics")
    bc.add_argument("channel_id")
    bc.add_argument("--topics", nargs="+", required=True, help="List of episode topics")
    bc.add_argument("--name", default=None)
    bc.add_argument("--render", action="store_true", help="Also stitch MP4s for every episode in the batch")
    bc.set_defaults(func=_batch_create)

    bl = bsub.add_parser("list", help="List batches")
    bl.add_argument("--channel-id", default=None)
    bl.set_defaults(func=_batch_list)

    bs = bsub.add_parser("show", help="Show one batch")
    bs.add_argument("batch_id")
    bs.set_defaults(func=_batch_show)

    # packaging group
    pk = cs_sub.add_parser(
        "packaging", help="Thumbnails, titles, phone-size legibility check, and region-targeted edit"
    )
    psub = pk.add_subparsers(dest="packaging_cmd", required=True, metavar="COMMAND")

    pg = psub.add_parser("generate", help="Generate 3 thumbnail concepts + titles + phone legibility scores")
    pg.add_argument("episode_id")
    pg.add_argument("--concept", action="append", default=None, help="Optional concept description (up to 3)")
    pg.set_defaults(func=_packaging_generate)

    pl = psub.add_parser("legibility", help="Score a local thumbnail PNG at phone sizes (168x94 & 320x180)")
    pl.add_argument("image", help="Path to local PNG/JPEG thumbnail")
    pl.add_argument("--text", default="", help="Text overlay shown on thumbnail")
    pl.add_argument("--text-height-ratio", type=float, default=None)
    pl.add_argument("--min-score", type=float, default=60.0)
    pl.set_defaults(func=_packaging_legibility)

    pe = psub.add_parser("edit-region", help="Apply a region-targeted edit ('brighten only X') to an episode thumbnail")
    pe.add_argument("episode_id")
    pe.add_argument("--thumbnail-index", type=int, default=0, choices=(0, 1, 2))
    pe.add_argument("--instruction", required=True)
    pe.add_argument(
        "--region", default="subject", help="Named region (subject, center, left, right, bottom_right...) or JSON box"
    )
    pe.add_argument("--operation", choices=("brighten", "darken", "saturate", "glow", "inpaint"), default="brighten")
    pe.add_argument("--strength", type=float, default=1.45)
    pe.set_defaults(func=_packaging_edit_region)
