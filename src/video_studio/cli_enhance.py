"""`video-studio enhance` (G81): one-command local cleanup, zoom, captions, and paired emoji/SFX."""

from __future__ import annotations

import argparse
from pathlib import Path

from video_studio.caption_styles import DEFAULT_STYLE
from video_studio.local_enhance import LocalEnhanceOptions, run_local_enhance


def _enhance(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    src = Path(args.input).expanduser()
    out = Path(args.output).expanduser() if args.output else src.with_name(f"{src.name}_enhanced.mp4")

    try:
        opts = LocalEnhanceOptions(
            remove_silences=not args.no_silences,
            silence_pace=args.silence_mode,
            remove_fillers=not args.no_fillers,
            zoom=not args.no_zoom,
            zoom_style=args.zoom_style,
            style=args.style,
            aspect=args.aspect,
            hook_title=args.hook_title,
            hook_text=args.hook_text,
            language=args.language,
            emojis=not args.no_emojis,
            sfx=not args.no_sfx,
            max_emojis=args.max_emojis,
            max_sfx=args.max_sfx,
            sfx_volume=args.sfx_volume,
        )
        res = run_local_enhance(
            src,
            out,
            options=opts,
            timestamps=args.timestamps,
            overwrite=args.overwrite,
        )
    except Exception as exc:
        return cli_output.emit_error(exc, args=args)

    payload = {
        "output": str(res.output_path),
        "width": res.width,
        "height": res.height,
        "duration_ms": res.duration_ms,
        "has_audio": res.has_audio,
        "applied_emojis": res.total_applied_emojis,
        "applied_sfx": res.emoji_sfx_result.applied_sfx if res.emoji_sfx_result else 0,
    }

    def _human() -> None:
        cli._console().print(
            f"[green]Enhanced[/] {res.output_path} "
            f"({res.width}x{res.height}, {res.duration_ms / 1000:.2f}s, "
            f"emojis={payload['applied_emojis']}, sfx={payload['applied_sfx']})"
        )

    cli_output.emit(payload, _human, args=args, quiet_value=str(res.output_path))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "enhance",
        help="Run local silence/filler trim, zoom, captions, and paired emoji/SFX in one command",
    )
    p.add_argument("input", help="Local input video file path")
    p.add_argument("-o", "--output", default=None, help="Output MP4 path (default: <input filename>_enhanced.mp4)")
    p.add_argument("--overwrite", action="store_true", help="Replace an existing output file")
    p.add_argument("-t", "--timestamps", default=None, help="Optional JSON file of word timestamps")
    p.add_argument(
        "--silence-mode",
        default="natural",
        choices=("natural", "normal", "fast", "extra_fast"),
        help="Silence removal pace (default: natural)",
    )
    p.add_argument("--no-silences", action="store_true", help="Keep silent pauses")
    p.add_argument("--no-fillers", action="store_true", help="Keep filler words")
    p.add_argument("--no-zoom", action="store_true", help="Disable emphasis zoom")
    p.add_argument(
        "--zoom-style",
        default="smooth",
        choices=("smooth", "linear", "expo", "crash", "pulse", "drift"),
        help="Emphasis zoom curve (default: smooth)",
    )
    p.add_argument(
        "--style",
        default=DEFAULT_STYLE,
        help=f"Caption style or legacy preset/alias (default: {DEFAULT_STYLE})",
    )
    p.add_argument(
        "--aspect",
        default="original",
        choices=("original", "9:16", "4:5", "1:1", "16:9"),
        help="Output aspect ratio (default: original)",
    )
    p.add_argument("--hook-title", action="store_true", help="Burn an opening hook card")
    p.add_argument("--hook-text", default=None, help="Explicit opening hook card text")
    p.add_argument("--language", default=None, help="ISO 639-1 language hint")
    p.add_argument("--no-emojis", action="store_true", help="Disable keyword emoji overlays")
    p.add_argument("--no-sfx", action="store_true", help="Disable keyword procedural sound effects")
    p.add_argument("--max-emojis", type=int, default=20, help="Maximum emoji overlays (default: 20)")
    p.add_argument("--max-sfx", type=int, default=15, help="Maximum sound effect cues (default: 15)")
    p.add_argument("--sfx-volume", type=float, default=0.6, help="Relative SFX gain 0.05..1.0 (default: 0.6)")
    p.set_defaults(func=_enhance)
