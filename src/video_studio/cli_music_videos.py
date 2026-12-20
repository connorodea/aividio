"""`video-studio music-videos`: beat-synced and ASR lyric-captioned music videos via `/v1/music-videos`.

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with a semantic non-zero code on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

LYRICS_EXPORT_FORMATS: tuple[str, ...] = ("json", "srt", "vtt")
VISUALS_CHOICES: tuple[str, ...] = ("stock", "ai", "procedural")


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _capabilities(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    data = cli._client().music_video_capabilities()

    def _human() -> None:
        t = Table(title="Music video capabilities", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        beat = data.get("beat_detection") or {}
        asr = data.get("lyric_asr") or {}
        t.add_row(
            "beat_detection",
            f"{beat.get('engine', 'librosa')} ({beat.get('license', 'ISC')}) "
            f"available={beat.get('available')} version={beat.get('version')}",
        )
        t.add_row(
            "lyric_asr",
            f"{asr.get('engine', 'faster-whisper')} available={asr.get('available')} model={asr.get('model')}",
        )
        t.add_row("audio_sources", ", ".join(data.get("audio_sources") or ()))
        t.add_row("licensed_tracks", str(len(data.get("licensed_tracks") or ())))
        t.add_row("default_caption_style", str(data.get("default_caption_style") or "sweep"))
        t.add_row("default_fps", str(data.get("default_fps") or 30))
        cli_output.console().print(t)

    cli_output.emit(data, _human, args=args)
    return cli_output.EXIT_OK


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    items = cli._client().list_music_videos(limit=args.limit)
    cli_output.emit_table(
        items,
        ("id", "title", "tempo_bpm", "beats", "cuts", "lyrics_words", "job_id"),
        lambda m: (
            str(m["id"]),
            str(m["title"]),
            str((m.get("beat_analysis") or {}).get("tempo_bpm") or 0),
            str((m.get("beat_analysis") or {}).get("beat_count") or 0),
            str(len(m.get("beat_cuts") or ())),
            str((m.get("lyrics") or {}).get("word_count") or 0),
            str(m.get("job_id") or ""),
        ),
        title="Music videos",
        empty_message=(
            "No music videos yet; create one with "
            "`video-studio music-videos create 'My Track' --audio-media-id <MEDIA_ID>`."
        ),
        id_key="id",
        args=args,
        raw_data=items,
    )
    return cli_output.EXIT_OK


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if bool(args.audio_media_id) == bool(args.licensed_track_id):
        return cli_output.emit_error(
            ValueError("pass exactly one of --audio-media-id or --licensed-track-id"),
            args=args,
            code="validation_error",
        )
    item = cli._client().create_music_video(
        args.title,
        audio_media_id=args.audio_media_id,
        licensed_track_id=args.licensed_track_id,
        scene_media_ids=args.scene_media_id or None,
        fps=args.fps,
        width=args.width,
        height=args.height,
        cut_every_n_beats=args.cut_every_n_beats,
        start_beat=args.start_beat,
        transition=args.transition,
        caption_style=args.caption_style,
        caption_font=args.caption_font,
        caption_emoji=args.caption_emoji,
        visuals=args.visuals,
        lyrics_language=args.lyrics_language,
        max_duration_s=args.max_duration_s,
        sync_lyrics=args.sync_lyrics,
    )
    bpm = (item.get("beat_analysis") or {}).get("tempo_bpm", 0)
    cuts = len(item.get("beat_cuts") or ())
    cli_output.emit(
        item,
        lambda: cli_output.emit_success(
            f"Created music video {item['id']} ({item['title']}, {bpm} BPM, {cuts} beat cuts)",
            args=args,
        ),
        args=args,
        quiet_value=str(item["id"]),
    )
    return cli_output.EXIT_OK


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    item = cli._client().get_music_video(args.id)

    def _human() -> None:
        ba = item.get("beat_analysis") or {}
        al = item.get("alignment") or {}
        ly = item.get("lyrics") or {}
        t = Table(title=f"Music Video {item['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("id", str(item["id"]))
        t.add_row("title", str(item["title"]))
        t.add_row("audio_source_kind", str(item["audio_source_kind"]))
        if item.get("audio_media_id"):
            t.add_row("audio_media_id", str(item["audio_media_id"]))
        if item.get("licensed_track_id"):
            t.add_row("licensed_track_id", str(item["licensed_track_id"]))
        t.add_row("tempo_bpm", str(ba.get("tempo_bpm", 0)))
        t.add_row("beat_count", str(ba.get("beat_count", 0)))
        t.add_row("cut_count", str(len(item.get("beat_cuts") or ())))
        t.add_row(
            "beat_alignment",
            f"within_one_frame={al.get('within_one_frame')} max_err={al.get('max_error_frames')}f",
        )
        t.add_row("lyrics", f"synced={ly.get('synced')} words={ly.get('word_count', 0)} cues={ly.get('cue_count', 0)}")
        t.add_row("job_id", str(item.get("job_id") or ""))
        cli_output.console().print(t)

    cli_output.emit(item, _human, args=args, quiet_value=str(item["id"]))
    return cli_output.EXIT_OK


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    fields: dict[str, object] = {}
    if args.title is not None:
        fields["title"] = args.title
    if args.scene_media_id is not None:
        fields["scene_media_ids"] = args.scene_media_id
    if args.fps is not None:
        fields["fps"] = args.fps
    if args.width is not None:
        fields["width"] = args.width
    if args.height is not None:
        fields["height"] = args.height
    if args.cut_every_n_beats is not None:
        fields["cut_every_n_beats"] = args.cut_every_n_beats
    if args.start_beat is not None:
        fields["start_beat"] = args.start_beat
    if args.transition is not None:
        fields["transition"] = args.transition
    if args.caption_style is not None:
        fields["caption_style"] = args.caption_style
    if args.caption_font is not None:
        fields["caption_font"] = args.caption_font
    if args.caption_emoji is not None:
        fields["caption_emoji"] = args.caption_emoji
    if args.visuals is not None:
        fields["visuals"] = args.visuals
    if args.lyrics_language is not None:
        fields["lyrics_language"] = args.lyrics_language
    if args.max_duration_s is not None:
        fields["max_duration_s"] = args.max_duration_s

    if not fields:
        return cli_output.emit_error(
            ValueError("specify at least one field to update"),
            args=args,
            code="validation_error",
        )
    item = cli._client().update_music_video(args.id, **fields)
    cli_output.emit(
        item,
        lambda: cli_output.emit_success(f"Updated music video {item['id']}", args=args),
        args=args,
        quiet_value=str(item["id"]),
    )
    return cli_output.EXIT_OK


def _analyze(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    item = cli._client().analyze_music_video(
        args.id,
        fps=args.fps,
        cut_every_n_beats=args.cut_every_n_beats,
        start_beat=args.start_beat,
        sr=args.sr,
        hop_length=args.hop_length,
    )
    ba = item.get("beat_analysis") or {}
    cli_output.emit(
        item,
        lambda: cli_output.emit_success(
            f"Analyzed {item['id']}: {ba.get('tempo_bpm', 0)} BPM, {ba.get('beat_count', 0)} beats, "
            f"{len(item.get('beat_cuts') or ())} cuts",
            args=args,
        ),
        args=args,
        quiet_value=str(item["id"]),
    )
    return cli_output.EXIT_OK


def _sync_lyrics(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    item = cli._client().sync_music_video_lyrics(args.id, language=args.language)
    ly = item.get("lyrics") or {}
    cli_output.emit(
        item,
        lambda: cli_output.emit_success(
            f"Synced lyrics for {item['id']}: {ly.get('word_count', 0)} words in {ly.get('cue_count', 0)} cues",
            args=args,
        ),
        args=args,
        quiet_value=str(item["id"]),
    )
    return cli_output.EXIT_OK


def _beats(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    data = cli._client().music_video_beats(args.id)
    cuts = data.get("beat_cuts") or []
    cli_output.emit_table(
        cuts,
        ("index", "start_frame", "end_frame", "start_ms", "duration_ms", "beat_time_s", "beat_delta_frames"),
        lambda c: (
            str(c["index"]),
            str(c["start_frame"]),
            str(c["end_frame"]),
            str(c["start_ms"]),
            str(c["duration_ms"]),
            "" if c.get("beat_time_s") is None else f"{c['beat_time_s']:.3f}",
            "" if c.get("beat_delta_frames") is None else f"{c['beat_delta_frames']:.3f}",
        ),
        title=f"Beat cuts for {args.id}",
        empty_message="No beat cuts computed.",
        args=args,
        raw_data=data,
    )
    return cli_output.EXIT_OK


def _lyrics(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    fmt = args.export_format
    data = cli._client().music_video_lyrics(args.id, export_format=fmt)
    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "json":
            import json

            out_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        else:
            out_path.write_text(str(data), encoding="utf-8")
        payload = {"music_video_id": args.id, "format": fmt, "path": str(out_path)}
        cli_output.emit(
            payload,
            lambda: cli_output.emit_success(f"Wrote {fmt} lyrics to {out_path}", args=args),
            args=args,
            quiet_value=str(out_path),
        )
        return cli_output.EXIT_OK

    if fmt == "json":
        assert isinstance(data, dict)
        cues = data.get("cues") or []
        cli_output.emit_table(
            cues,
            ("index", "start_ms", "end_ms", "text"),
            lambda c: (str(c["index"]), str(c["start_ms"]), str(c["end_ms"]), str(c["text"])),
            title=f"Lyrics for {args.id}",
            empty_message="No ASR lyric cues yet; run `video-studio music-videos sync-lyrics ID`.",
            args=args,
            raw_data=data,
        )
        return cli_output.EXIT_OK

    text_payload = {"music_video_id": args.id, "format": fmt, "content": str(data)}
    cli_output.emit(
        text_payload,
        lambda: print(str(data), end=""),
        args=args,
        quiet_value=str(data),
    )
    return cli_output.EXIT_OK


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    client = cli._client()
    job = client.render_music_video(
        args.id,
        fps=args.fps,
        cut_every_n_beats=args.cut_every_n_beats,
        start_beat=args.start_beat,
        transition=args.transition,
        caption_style=args.caption_style,
        caption_font=args.caption_font,
        caption_emoji=args.caption_emoji,
        resync_lyrics=args.resync_lyrics,
        idempotency_key=getattr(args, "idempotency_key", None),
    )
    if args.wait:
        job = client.wait_for_job(str(job["id"]))
        if job.get("status") != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"music video render {job.get('status')}: {job.get('error') or 'unknown error'}"),
                args=args,
                code="job_failed",
                exit_code=cli_output.EXIT_ERROR,
            )
        if args.download:
            out_dir = Path(args.download).expanduser()
            out_dir.mkdir(parents=True, exist_ok=True)
            signed_files = client.files(str(job["id"]))
            downloaded: dict[str, str] = {}
            for name, url in signed_files.items():
                dest = out_dir / Path(name).name
                client.download(url, dest)
                downloaded[name] = str(dest)
            job = {**job, "downloaded": downloaded}
    cli_output.emit(
        job,
        lambda: cli_output.emit_success(f"Music video render job {job['id']} ({job.get('status')})", args=args),
        args=args,
        quiet_value=str(job["id"]),
    )
    return cli_output.EXIT_OK


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete music video {args.id}?", args):
        cli_output.emit_warning("Cancelled.", args=args)
        return cli_output.EXIT_OK
    cli._client().delete_music_video(args.id)
    payload = {"deleted": True, "id": args.id}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(f"Deleted music video {args.id}", args=args),
        args=args,
        quiet_value=args.id,
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "music-videos",
        help="Music videos with librosa beat-synced cuts and ASR-timed lyric captions",
        description="Create, analyze, sync lyrics, and render beat-synced music videos.",
    )
    mv_sub = p.add_subparsers(dest="music_videos_cmd", metavar="<command>")
    mv_sub.required = True

    c = mv_sub.add_parser(
        "capabilities",
        help="Check librosa beat detection, ASR lyric sync, and licensed track availability",
    )
    c.set_defaults(func=_capabilities)

    ls = mv_sub.add_parser("list", help="List your music video projects")
    ls.add_argument("--limit", type=int, default=50, help="Maximum items to return (1-100, default 50)")
    ls.set_defaults(func=_list)

    cr = mv_sub.add_parser(
        "create", help="Create a beat-synced music video project from rights-attested or licensed audio"
    )
    cr.add_argument("title", help="Project title (2-500 characters)")
    cr.add_argument("--audio-media-id", default=None, help="Rights-attested music item UUID from `video-studio media`")
    cr.add_argument("--licensed-track-id", default=None, help="Licensed track ID from `music-videos capabilities`")
    cr.add_argument(
        "--scene-media-id",
        action="append",
        default=None,
        help="Tenant media library image/clip UUID to cycle across beat cuts (repeatable)",
    )
    cr.add_argument("--fps", type=int, default=30, help="Output frame rate (12-60, default 30)")
    cr.add_argument("--width", type=int, default=1080, help="Canvas width (default 1080)")
    cr.add_argument("--height", type=int, default=1920, help="Canvas height (default 1920)")
    cr.add_argument("--cut-every-n-beats", type=int, default=1, help="Place a scene cut every N detected beats (1-32)")
    cr.add_argument("--start-beat", type=int, default=0, help="Zero-based index of the first beat to cut on")
    cr.add_argument("--transition", default="none", help="Scene cut transition ('none' or xfade name, default 'none')")
    cr.add_argument("--caption-style", default="sweep", help="Lyric caption style (default 'sweep')")
    cr.add_argument("--caption-font", default=None, help="Uploaded caption font UUID")
    cr.add_argument(
        "--caption-emoji", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable caption emoji"
    )
    cr.add_argument("--visuals", choices=VISUALS_CHOICES, default="stock", help="Fallback visuals mode")
    cr.add_argument("--lyrics-language", default=None, help="ISO language code for ASR lyrics (auto-detect if omitted)")
    cr.add_argument("--max-duration-s", type=float, default=None, help="Optional maximum duration in seconds (1-600)")
    cr.add_argument("--sync-lyrics", action="store_true", help="Run ASR lyric transcription immediately on creation")
    cr.set_defaults(func=_create)

    sh = mv_sub.add_parser("show", help="Show one music video project")
    sh.add_argument("id", help="Music video UUID")
    sh.set_defaults(func=_show)

    up = mv_sub.add_parser("update", help="Update music video beat cadence, visuals, or caption options")
    up.add_argument("id", help="Music video UUID")
    up.add_argument("--title", default=None, help="New project title")
    up.add_argument("--scene-media-id", action="append", default=None, help="Replace scene media UUIDs (repeatable)")
    up.add_argument("--fps", type=int, default=None, help="Output frame rate (12-60)")
    up.add_argument("--width", type=int, default=None, help="Canvas width")
    up.add_argument("--height", type=int, default=None, help="Canvas height")
    up.add_argument("--cut-every-n-beats", type=int, default=None, help="Cut every N detected beats (1-32)")
    up.add_argument("--start-beat", type=int, default=None, help="First beat index")
    up.add_argument("--transition", default=None, help="Transition name ('none' or xfade)")
    up.add_argument("--caption-style", default=None, help="Lyric caption style")
    up.add_argument("--caption-font", default=None, help="Caption font UUID")
    up.add_argument("--caption-emoji", action=argparse.BooleanOptionalAction, default=None, help="Caption emoji toggle")
    up.add_argument("--visuals", choices=VISUALS_CHOICES, default=None, help="Fallback visuals mode")
    up.add_argument("--lyrics-language", default=None, help="ASR language code")
    up.add_argument("--max-duration-s", type=float, default=None, help="Max duration in seconds")
    up.set_defaults(func=_update)

    an = mv_sub.add_parser("analyze", help="Re-run librosa beat detection and rebuild frame-aligned cuts")
    an.add_argument("id", help="Music video UUID")
    an.add_argument("--fps", type=int, default=None, help="Override frame rate")
    an.add_argument("--cut-every-n-beats", type=int, default=None, help="Override cut cadence")
    an.add_argument("--start-beat", type=int, default=None, help="Override start beat")
    an.add_argument("--sr", type=int, default=22050, help="Analysis sample rate in Hz (default 22050)")
    an.add_argument("--hop-length", type=int, default=512, help="STFT hop length in samples (default 512)")
    an.set_defaults(func=_analyze)

    sy = mv_sub.add_parser("sync-lyrics", help="Transcribe song audio with ASR for word-timed lyric captions")
    sy.add_argument("id", help="Music video UUID")
    sy.add_argument("--language", default=None, help="Optional ISO language hint")
    sy.set_defaults(func=_sync_lyrics)

    bt = mv_sub.add_parser("beats", help="Show detected beats, frame-exact cuts, and alignment metrics")
    bt.add_argument("id", help="Music video UUID")
    bt.set_defaults(func=_beats)

    ly = mv_sub.add_parser("lyrics", help="Inspect or export ASR-timed lyric captions (json, srt, or vtt)")
    ly.add_argument("id", help="Music video UUID")
    ly.add_argument(
        "--export-format",
        choices=LYRICS_EXPORT_FORMATS,
        default="json",
        help="Lyrics output format (default json)",
    )
    ly.add_argument("-o", "--out", default=None, help="Write exported lyrics to this file")
    ly.set_defaults(func=_lyrics)

    rn = mv_sub.add_parser("render", help="Queue a beat-synced, ASR-captioned music video render job")
    rn.add_argument("id", help="Music video UUID")
    rn.add_argument("--fps", type=int, default=None, help="Override output frame rate")
    rn.add_argument("--cut-every-n-beats", type=int, default=None, help="Override cut cadence")
    rn.add_argument("--start-beat", type=int, default=None, help="Override start beat")
    rn.add_argument("--transition", default=None, help="Override cut transition")
    rn.add_argument("--caption-style", default=None, help="Override lyric caption style")
    rn.add_argument("--caption-font", default=None, help="Override caption font UUID")
    rn.add_argument("--caption-emoji", action=argparse.BooleanOptionalAction, default=None, help="Caption emoji toggle")
    rn.add_argument("--resync-lyrics", action="store_true", help="Force fresh ASR transcription during render")
    rn.add_argument(
        "--wait", action=argparse.BooleanOptionalAction, default=False, help="Wait for render job to finish"
    )
    rn.add_argument("--download", default=None, help="Directory to download rendered files into (requires --wait)")
    rn.set_defaults(func=_render)

    dl = mv_sub.add_parser("delete", help="Delete a music video project")
    dl.add_argument("id", help="Music video UUID")
    dl.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    dl.set_defaults(func=_delete)
