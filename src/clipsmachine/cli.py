"""Command-line entry point: clipsmachine <url|file> [options]."""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .media import MediaError
from .pipeline import Options, run


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="clipsmachine",
        description="Turn a long video into short, vertical, subtitled clips.",
    )
    p.add_argument("source", help="YouTube/video URL, or path to a local video")
    p.add_argument("-n", "--num-clips", type=int, default=3)
    p.add_argument("--min-duration", type=float, default=20.0)
    p.add_argument("--max-duration", type=float, default=60.0)
    p.add_argument(
        "--model", default=_env("WHISPER_MODEL", "base"), help="Whisper size: tiny|base|small|medium (default: base)"
    )
    p.add_argument(
        "--picker",
        choices=["heuristic", "llm"],
        default="heuristic",
        help="How to choose moments (default: heuristic, no API key)",
    )
    p.add_argument(
        "--reframe",
        choices=["fit", "crop"],
        default="fit",
        help="fit = whole frame on blurred fill (default); crop = center-crop (zooms in)",
    )
    p.add_argument(
        "--captions",
        choices=["animated", "simple", "none"],
        default="simple",
        help="simple = static lines (default); animated = word-by-word highlight (WIP, slow); none",
    )
    p.add_argument("--output", default=_env("OUTPUT_DIR", "clips_output"))
    # LLM options (only used with --picker llm). Default to local Ollama.
    p.add_argument("--llm-base-url", default=_env("CLIPS_LLM_BASE_URL", "http://localhost:11434/v1"))
    p.add_argument("--llm-model", default=_env("CLIPS_LLM_MODEL", "qwen2.5-coder:7b"))
    p.add_argument("--llm-api-key", default=_env("CLIPS_LLM_API_KEY", ""))
    p.add_argument("--version", action="version", version=f"clipsmachine {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.min_duration >= args.max_duration:
        print("error: --min-duration must be less than --max-duration", file=sys.stderr)
        return 2

    opts = Options(
        num_clips=args.num_clips,
        min_duration=args.min_duration,
        max_duration=args.max_duration,
        model=args.model,
        picker=args.picker,
        reframe=args.reframe,
        captions=args.captions,
        llm_base_url=args.llm_base_url,
        llm_api_key=args.llm_api_key,
        llm_model=args.llm_model,
        output_root=args.output,
    )
    try:
        result = run(args.source, opts)
    except (MediaError, FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\naborted", file=sys.stderr)
        return 130

    return 0 if result.clip_files else 1


if __name__ == "__main__":
    raise SystemExit(main())
