"""`video-studio dialogues` (VS-10-011): multi-speaker podcast/dialogue videos and source-cited AI news scripts.

Commands talk exclusively to the HTTP API via Client:
  video-studio dialogues voices     list valid speaker voices and defaults on this server
  video-studio dialogues create     create a multi-speaker dialogue or AI news script
  video-studio dialogues list       list your dialogue and news scripts
  video-studio dialogues show       inspect speakers, turns, sources, and cited description
  video-studio dialogues edit       update title, speakers, turns/markup, or sources
  video-studio dialogues delete     delete a dialogue/news script (--yes skips confirmation)
  video-studio dialogues render     render into a multi-speaker MP4 video job
"""

from __future__ import annotations

import argparse
from pathlib import Path

MODES = ("dialogue", "news")


def _read_text(path: str, label: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"cannot read {label} {path}: {exc}") from exc


def _show_dialogue(item: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    meta = Table(title=f"Dialogue {item['id']}", show_header=False)
    meta.add_column("field", style="bold")
    meta.add_column("value")
    for key in ("id", "mode", "topic", "title", "provider", "job_id", "created_at", "updated_at"):
        meta.add_row(key, str(item.get(key) or ""))
    console.print(meta)

    speakers = item.get("speakers") or []
    if speakers:
        st = Table(title="Speakers")
        for col in ("id", "name", "voice", "speed", "role"):
            st.add_column(col)
        for spk in speakers:
            st.add_row(
                str(spk.get("id", "")),
                str(spk.get("name", "")),
                str(spk.get("voice", "")),
                str(spk.get("speed", 1.0)),
                str(spk.get("role") or ""),
            )
        console.print(st)

    turns = item.get("turns") or []
    if turns:
        tt = Table(title="Turns")
        for col in ("#", "speaker", "text", "sources"):
            tt.add_column(col)
        for idx, turn in enumerate(turns, start=1):
            tt.add_row(
                str(idx),
                str(turn.get("speaker", "")),
                str(turn.get("text", "")),
                ",".join(turn.get("source_ids") or []),
            )
        console.print(tt)

    sources = item.get("sources") or []
    if sources:
        src_t = Table(title="Sources")
        for col in ("id", "publisher", "title", "url"):
            src_t.add_column(col)
        for src in sources:
            src_t.add_row(
                str(src.get("id", "")),
                str(src.get("publisher", "")),
                str(src.get("title", "")),
                str(src.get("url", "")),
            )
        console.print(src_t)

    desc = (item.get("description") or "").strip()
    if desc:
        console.print()
        console.print(desc, markup=False, highlight=False)


def _voices(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().dialogue_voices()
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        from rich.table import Table

        console = cli._console()
        console.print(f"TTS provider: [bold]{data['tts_provider']}[/]")
        t = Table(title="Available Speaker Voices")
        for col in ("id", "name", "language", "gender"):
            t.add_column(col)
        for v in data.get("voices") or []:
            t.add_row(
                str(v.get("id", "")),
                str(v.get("name", "")),
                str(v.get("language", "")),
                str(v.get("gender", "")),
            )
        console.print(t)

    cli_output.emit(data, _human, args=args, quiet_value=data["tts_provider"])
    return 0


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError
    from video_studio.dialogue import parse_json_file

    speakers = parse_json_file(args.speakers_file, label="speakers-file") if args.speakers_file else None
    turns = parse_json_file(args.turns_file, label="turns-file") if args.turns_file else None
    markup = _read_text(args.markup_file, "markup-file") if args.markup_file else None
    sources = parse_json_file(args.sources_file, label="sources-file") if args.sources_file else None
    feed_urls = list(args.feed_url) if args.feed_url else None

    try:
        item = cli._client().create_dialogue(
            args.topic,
            mode=args.mode,
            title=args.title,
            speakers=speakers,
            turns=turns,
            markup=markup,
            sources=sources,
            feed_urls=feed_urls,
            turn_count=args.turn_count,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        cli._console().print(f"created {item['mode']} script [magenta]{item['id']}[/]")
        _show_dialogue(item)

    cli_output.emit(item, _human, args=args, quiet_value=item["id"])
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().dialogues(mode=args.mode, limit=args.limit)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit_table(
        rows,
        ("id", "mode", "title", "speakers", "sources", "job", "created"),
        lambda d: (
            d["id"],
            d.get("mode", ""),
            d.get("title", ""),
            str(len(d.get("speakers") or [])),
            str(len(d.get("sources") or [])),
            str(d.get("job_id") or ""),
            d.get("created_at", ""),
        ),
        title="Dialogues",
        empty_message='no dialogue scripts yet: `video-studio dialogues create "Topic"`',
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        item = cli._client().dialogue(args.dialogue_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(item, lambda: _show_dialogue(item), args=args, quiet_value=item["id"])
    return 0


def _edit(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError
    from video_studio.dialogue import parse_json_file

    changes: dict[str, object] = {}
    if args.title is not None:
        changes["title"] = args.title
    if args.speakers_file:
        changes["speakers"] = parse_json_file(args.speakers_file, label="speakers-file")
    if args.turns_file:
        changes["turns"] = parse_json_file(args.turns_file, label="turns-file")
    if args.markup_file:
        changes["markup"] = _read_text(args.markup_file, "markup-file")
    if args.sources_file:
        changes["sources"] = parse_json_file(args.sources_file, label="sources-file")
    if not changes:
        return cli_output.emit_error(
            ValueError(
                "nothing to change: give --title, --speakers-file, --turns-file, --markup-file, or --sources-file"
            ),
            args=args,
        )
    try:
        item = cli._client().update_dialogue(args.dialogue_id, **changes)  # type: ignore[arg-type]
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(
        item,
        lambda: cli._console().print(f"updated dialogue [magenta]{item['id']}[/]"),
        args=args,
        quiet_value=item["id"],
    )
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    console = cli._console()
    if not cli.confirm_delete(console, f"Delete dialogue {args.dialogue_id[:8]}? It cannot be recovered.", args.yes):
        return 1
    try:
        cli._client().delete_dialogue(args.dialogue_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)
    cli_output.emit(
        {"id": args.dialogue_id, "deleted": True},
        lambda: console.print(f"deleted dialogue {args.dialogue_id[:8]}"),
        args=args,
        quiet_value=args.dialogue_id,
    )
    return 0


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    console = cli._console()
    options: dict[str, object] = {}
    if args.template:
        options["template"] = args.template
    if args.transition:
        options["transition"] = args.transition
    if args.effects is not None:
        options["effects"] = args.effects
    if args.visuals:
        options["visuals"] = args.visuals
    if args.caption_style:
        options["caption_style"] = args.caption_style
    if args.caption_font:
        options["caption_font"] = args.caption_font
    if args.caption_emoji is not None:
        options["caption_emoji"] = args.caption_emoji
    if args.speaker_labels is not None:
        options["show_speaker_labels"] = args.speaker_labels

    client = cli._client()
    try:
        job = client.render_dialogue(args.dialogue_id, **options)  # type: ignore[arg-type]
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    if not args.wait:
        cli_output.emit(
            job,
            lambda: console.print(f"queued dialogue render job [magenta]{job['id']}[/]"),
            args=args,
            quiet_value=job["id"],
        )
        return 0
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        job = cli._poll_quiet(client, job["id"])
        cli_output.emit(job, lambda: None, args=args, quiet_value=job["id"])
        return 0 if job["status"] == "succeeded" else 1
    console.print(f"job [magenta]{job['id']}[/] — rendering dialogue {args.dialogue_id[:8]}")
    job = cli._poll(client, console, job["id"])
    if job["status"] != "succeeded":
        console.print(f"[red]{job['status']}[/]: {job.get('error') or ''}")
        return 1
    out_dir = Path(args.out) / job["id"]
    files = client.download(job["id"], out_dir)
    console.print(f"[green]saved[/] {out_dir}/ ({', '.join(f.name for f in files)})")
    if args.open and (out_dir / "output.mp4").exists():
        cli._open_file(out_dir / "output.mp4")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    g = cli.subcommands(
        sub,
        "dialogues",
        help="Multi-speaker podcast/dialogue videos and source-cited AI news scripts",
    )

    p = g.add_parser("voices", help="List available speaker voices and default speaker presets")
    p.set_defaults(func=_voices)

    p = g.add_parser("create", help="Create a multi-speaker dialogue or AI news script (no quota charged)")
    p.add_argument("topic", help="Topic or headline (3-500 characters)")
    p.add_argument(
        "--mode", choices=MODES, default="dialogue", help="Script mode: dialogue or news (default: dialogue)"
    )
    p.add_argument("--title", help="Optional title override")
    p.add_argument("--speakers-file", help="JSON file listing speaker specs (id, name, voice, speed, role)")
    p.add_argument("--turns-file", help="JSON file listing dialogue turns (speaker, text, visual_note, pause_ms)")
    p.add_argument("--markup-file", help="Text file with 'Speaker: line' markup")
    p.add_argument("--sources-file", help="JSON file listing public https news sources")
    p.add_argument("--feed-url", action="append", help="Public https RSS/Atom feed URL (repeatable, max 5)")
    p.add_argument("--turn-count", type=int, help="Target turn count when server generates the script (2-12)")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="List your dialogue and news scripts, newest first")
    p.add_argument("--mode", choices=MODES, help="Filter by script mode (dialogue or news)")
    p.add_argument("--limit", type=int, default=50, help="Maximum scripts to return (1-100)")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show a dialogue/news script with speakers, turns, sources, and description")
    p.add_argument("dialogue_id", help="Dialogue script UUID")
    p.set_defaults(func=_show)

    p = g.add_parser("edit", help="Edit a dialogue/news script before rendering")
    p.add_argument("dialogue_id", help="Dialogue script UUID")
    p.add_argument("--title", help="New title")
    p.add_argument("--speakers-file", help="JSON file with updated speaker specs")
    p.add_argument("--turns-file", help="JSON file with updated dialogue turns")
    p.add_argument("--markup-file", help="Text file with updated 'Speaker: line' markup")
    p.add_argument("--sources-file", help="JSON file with updated news sources")
    p.set_defaults(func=_edit)

    p = g.add_parser("delete", help="Delete a dialogue/news script (already rendered videos are kept)")
    p.add_argument("dialogue_id", help="Dialogue script UUID")
    p.add_argument("-y", "--yes", action="store_true", help="Do not ask for confirmation")
    p.set_defaults(func=_delete)

    p = g.add_parser("render", help="Render a dialogue/news script into a multi-speaker video (charges quota)")
    p.add_argument("dialogue_id", help="Dialogue script UUID")
    p.add_argument("-t", "--template", help="Template id")
    p.add_argument("--transition", help="Scene transition id")
    p.add_argument(
        "--effects", action=argparse.BooleanOptionalAction, default=None, help="Enable or disable effects pack"
    )
    p.add_argument("--visuals", choices=("ai", "stock"), help="Visual source: ai or stock")
    p.add_argument("--caption-style", help="Caption style id")
    p.add_argument("--caption-font", help="Caption font UUID")
    p.add_argument("--caption-emoji", action=argparse.BooleanOptionalAction, default=None, help="Toggle keyword emoji")
    p.add_argument(
        "--speaker-labels",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Prefix burned-in captions with the active speaker's name (default: on)",
    )
    p.add_argument("-o", "--out", default="videos", help="Download directory when waiting")
    p.add_argument("--wait", action=argparse.BooleanOptionalAction, default=True, help="Wait for render and download")
    p.add_argument("--open", action="store_true", help="Open output.mp4 when finished")
    p.set_defaults(func=_render)
