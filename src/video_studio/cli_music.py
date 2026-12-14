"""`video-studio music`: commercial-licensed AI music generation via `/v1/music/*` (VS-10-007).

Every command calls the real HTTP API via `Client` (no local DB shortcuts), supports `--json`
(exactly one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` /
`--json` / non-TTY is active, and exits with a semantic non-zero code on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MUSIC_MOODS: tuple[str, ...] = (
    "upbeat",
    "calm",
    "cinematic",
    "energetic",
    "dark",
    "ambient",
    "corporate",
    "lofi",
)
MUSIC_GENRES: tuple[str, ...] = (
    "electronic",
    "ambient",
    "cinematic",
    "lofi",
    "acoustic",
    "pop",
    "synthwave",
    "corporate",
)


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _models(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    catalog = cli._client().music_models()
    models = catalog.get("models") or []
    cli_output.emit_table(
        models,
        ("id", "provider", "paid", "configured", "commercial", "license_id", "unit_price_usd"),
        lambda m: (
            str(m["id"]),
            str(m["provider"]),
            "yes" if m.get("paid") else "no",
            "yes" if m.get("configured") else "no",
            "yes" if m.get("commercial_use_permitted") else "no",
            str(m.get("license_id") or ""),
            "" if m.get("unit_price_usd") is None else f"${float(m['unit_price_usd']):.6f}/s",
        ),
        title=(
            f"Commercial AI music models (plan={catalog.get('plan')}, "
            f"monthly={catalog.get('monthly_tracks_used')}/{catalog.get('monthly_tracks_limit')})"
        ),
        empty_message="No commercial AI music models available.",
        id_key="id",
        args=args,
        raw_data=catalog,
    )
    return cli_output.EXIT_OK


def _estimate(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    est = cli._client().estimate_music(
        args.prompt,
        model_id=args.model,
        duration_s=args.duration_s,
        mood=args.mood,
        genre=args.genre,
        bpm=args.bpm,
    )

    def _human() -> None:
        t = Table(title=f"AI Music Estimate ({est['model_id']})", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "model_id",
            "provider",
            "commercial_use_permitted",
            "license_id",
            "duration_s",
            "mood",
            "genre",
            "bpm",
            "paid",
            "requires_approval",
            "configured",
            "estimated_usd",
            "price_reason",
            "plan",
            "monthly_tracks_used",
            "monthly_tracks_limit",
            "remaining_tracks",
        ):
            val = est.get(key)
            if val is not None:
                t.add_row(key, str(val))
        cli._console().print(t)

    cli_output.emit(est, _human, args=args, quiet_value=str(est.get("estimated_usd", "")))
    return cli_output.EXIT_OK


def _generate(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    c = cli._client()
    track = c.generate_music_track(
        args.prompt,
        title=args.title,
        model_id=args.model,
        duration_s=args.duration_s,
        mood=args.mood,
        genre=args.genre,
        bpm=args.bpm,
        seed=args.seed,
        approve_paid=bool(args.approve_paid),
        save_to_library=not bool(args.no_save_to_library),
        idempotency_key=args.idempotency_key,
    )
    payload: dict = dict(track)
    if args.out:
        saved = c.download_music_track(str(track["id"]), Path(args.out).expanduser())
        payload["downloaded_path"] = str(saved)

    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Generated commercial AI music track {track['id']} ({track['model_id']}, "
            f"{track['duration_ms']}ms, license={track['license_id']})",
            args=args,
        ),
        args=args,
        quiet_value=str(track["id"]),
    )
    return cli_output.EXIT_OK


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    items = cli._client().music_tracks(
        model_id=args.model,
        mood=args.mood,
        genre=args.genre,
        q=args.q,
        limit=args.limit,
        offset=args.offset,
    )
    cli_output.emit_table(
        items,
        ("id", "title", "model_id", "mood", "genre", "duration_ms", "license_id", "media_id"),
        lambda m: (
            str(m["id"]),
            str(m["title"])[:40],
            str(m["model_id"]),
            str(m["mood"]),
            str(m["genre"]),
            str(m["duration_ms"]),
            str(m["license_id"]),
            str(m.get("media_id") or ""),
        ),
        title="Generated AI music tracks",
        empty_message='No AI music tracks yet; generate one with `video-studio music generate "uplifting synthwave"`.',
        id_key="id",
        args=args,
        raw_data=items,
    )
    return cli_output.EXIT_OK


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    track = cli._client().music_track(args.track_id)

    def _human() -> None:
        t = Table(title=f"Music Track {track['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "id",
            "title",
            "prompt",
            "model_id",
            "provider",
            "upstream_model",
            "mood",
            "genre",
            "bpm",
            "seed",
            "instrumental",
            "duration_ms",
            "sample_rate",
            "channels",
            "audio_codec",
            "size_bytes",
            "sha256",
            "commercial_use_permitted",
            "license_id",
            "license_summary",
            "cost_usd",
            "reservation_id",
            "media_id",
            "created_at",
        ):
            val = track.get(key)
            if val is not None:
                t.add_row(key, str(val))
        cli._console().print(t)

    cli_output.emit(track, _human, args=args, quiet_value=str(track["id"]))
    return cli_output.EXIT_OK


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    dest = Path(args.out).expanduser()
    saved = cli._client().download_music_track(args.track_id, dest)
    payload = {"track_id": args.track_id, "path": str(saved), "size_bytes": saved.stat().st_size}
    cli_output.emit(
        payload,
        lambda: cli_output.emit_success(
            f"Downloaded track {args.track_id} to {saved} ({payload['size_bytes']} bytes)",
            args=args,
        ),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def _save_to_library(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    result = cli._client().save_music_track_to_library(args.track_id)
    media_id = str(
        (result.get("media_item") or {}).get("media_id") or (result.get("track") or {}).get("media_id") or ""
    )
    cli_output.emit(
        result,
        lambda: cli_output.emit_success(
            f"Saved track {args.track_id} to tenant media library (media_id={media_id})",
            args=args,
        ),
        args=args,
        quiet_value=media_id,
    )
    return cli_output.EXIT_OK


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    script = cli.read_script_file(args.script_file) if args.script_file else args.script
    c = cli._client()
    job = c.render_music_track(
        args.track_id,
        args.topic,
        template=args.template,
        script=script,
        voice=args.voice,
        visuals=args.visuals,
        music_gain_db=args.music_gain_db,
        music_duck=not bool(args.no_music_duck),
        idempotency_key=args.idempotency_key,
    )
    if not args.wait:
        cli_output.emit(
            job,
            lambda: cli_output.emit_success(
                f"Queued video job {job['id']} with AI music track {args.track_id}", args=args
            ),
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


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if not _confirm_delete(f"Delete AI music track {args.track_id}? It cannot be recovered.", args):
        print("aborted", file=sys.stderr)
        return cli_output.EXIT_ERROR
    result = cli._client().delete_music_track(args.track_id)
    cli_output.emit(
        result,
        lambda: cli_output.emit_success(f"Deleted AI music track {result.get('track_id', args.track_id)}", args=args),
        args=args,
        quiet_value=str(result.get("track_id", args.track_id)),
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "music", help="Commercial-licensed AI music generation (/v1/music/*)")

    p = g.add_parser("models", help="List verified commercial-use AI music models, licenses, and tenant quotas")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_models)

    p = g.add_parser("estimate", help="Validate prompt/model license and estimate cost and quota usage")
    p.add_argument("prompt", help="Original instrumental music description (no copyrighted lyrics/covers)")
    p.add_argument("--model", default="procedural-music-v1", help="Commercial model ID (see `music models`)")
    p.add_argument("--duration-s", type=int, default=15, help="Track duration in seconds (default: 15)")
    p.add_argument("--mood", choices=MUSIC_MOODS, default="upbeat", help="Musical mood (default: upbeat)")
    p.add_argument("--genre", choices=MUSIC_GENRES, default="electronic", help="Musical genre (default: electronic)")
    p.add_argument("--bpm", type=int, help="Optional tempo in BPM (60..200)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_estimate)

    p = g.add_parser("generate", help="Generate a commercial-licensed original instrumental AI music track")
    p.add_argument("prompt", help="Original instrumental music description")
    p.add_argument("--title", help="Optional display title for the track")
    p.add_argument("--model", default="procedural-music-v1", help="Commercial model ID (default: procedural-music-v1)")
    p.add_argument("--duration-s", type=int, default=15, help="Track duration in seconds (default: 15)")
    p.add_argument("--mood", choices=MUSIC_MOODS, default="upbeat", help="Musical mood")
    p.add_argument("--genre", choices=MUSIC_GENRES, default="electronic", help="Musical genre")
    p.add_argument("--bpm", type=int, help="Optional tempo in BPM (60..200)")
    p.add_argument("--seed", type=int, help="Optional deterministic seed (0..2147483647)")
    p.add_argument(
        "--approve-paid",
        action="store_true",
        help="Explicitly approve spending from your tenant budget for paid hosted commercial models",
    )
    p.add_argument(
        "--no-save-to-library",
        action="store_true",
        help="Do not automatically register the generated track in the Tenant Media Library",
    )
    p.add_argument("--idempotency-key", help="Optional Idempotency-Key for safe retries")
    p.add_argument("-o", "--out", help="Optional local WAV destination path to download immediately")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_generate)

    p = g.add_parser("list", help="List generated AI music tracks owned by your tenant")
    p.add_argument("--model", help="Filter by commercial model ID")
    p.add_argument("--mood", choices=MUSIC_MOODS, help="Filter by mood")
    p.add_argument("--genre", choices=MUSIC_GENRES, help="Filter by genre")
    p.add_argument("--q", help="Filter by title or prompt substring")
    p.add_argument("--limit", type=int, default=50, help="Maximum tracks to return (1..200)")
    p.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Inspect metadata, commercial license, and provenance of one track")
    p.add_argument("track_id", help="Music track UUID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_show)

    p = g.add_parser("download", help="Download the verified WAV audio of an owned AI music track")
    p.add_argument("track_id", help="Music track UUID")
    p.add_argument("-o", "--out", required=True, help="Local WAV file destination")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_download)

    p = g.add_parser("save-to-library", help="Register an owned AI music track in the Tenant Media Library")
    p.add_argument("track_id", help="Music track UUID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_save_to_library)

    p = g.add_parser("render", help="Queue a 9:16 video render job using an AI music track as its background bed")
    p.add_argument("track_id", help="Music track UUID")
    p.add_argument("topic", help="Video topic")
    p.add_argument("--template", help="Video template ID")
    p.add_argument("--script", help="Optional script text")
    p.add_argument("--script-file", help="Read script text from a local file")
    p.add_argument("--voice", help="Optional narration voice ID")
    p.add_argument("--visuals", help="Optional visuals backend")
    p.add_argument("--music-gain-db", type=float, default=-18.0, help="Music bed gain in dB (-48..0, default: -18)")
    p.add_argument("--no-music-duck", action="store_true", help="Disable narration ducking on the music bed")
    p.add_argument("--idempotency-key", help="Optional Idempotency-Key for safe retries")
    p.add_argument("--wait", action="store_true", help="Wait for render completion and download output files")
    p.add_argument("-o", "--out", default=".", help="Output directory when --wait is used (default: .)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_render)

    p = g.add_parser("delete", help="Delete an owned AI music track and its stored bytes")
    p.add_argument("track_id", help="Music track UUID")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_delete)
