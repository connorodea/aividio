"""
Non-Interactive CLI for PIQ Post-Render `9:16` YouTube Shorts Director (`piq_shorts_engine/cli.py`)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .shorts_assembler_and_audit import ShortsAssemblerAndAuditor
from .vertical_reframer_and_exhibits import assert_zero_imagedraw_and_subtitle_bloat


def _resolve_root(raw_root: str) -> Path:
    try:
        from piq_engine.cli import resolve_build_root
        return resolve_build_root(raw_root)
    except Exception:
        return Path(raw_root)


def cmd_build_short(args: argparse.Namespace) -> int:
    assert_zero_imagedraw_and_subtitle_bloat(Path(__file__).resolve().parent)
    build_dir = _resolve_root(args.build_root) / args.slug
    from piq_engine.cli import get_release_root
    desktop_dir = get_release_root(args.desktop_dir)

    assembler = ShortsAssemblerAndAuditor(build_dir=build_dir, desktop_root=desktop_dir)
    manifest = assembler.build_and_publish_short(episode_slug=args.slug)
    print(json.dumps(manifest.to_dict(), indent=2))
    print(f"📱 Verified 9:16 YouTube Short published to Desktop folder: {manifest.short_mp4_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PIQ 9:16 High-CPM Funnel YouTube Shorts Director CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sh = sub.add_parser("build-short", help="Build 9:16 (1080x1920) YouTube Short into ~/Desktop/<Video Title>/short/")
    p_sh.add_argument("--slug", required=True)
    p_sh.add_argument("--desktop-dir", default="")
    p_sh.add_argument("--build-root", default="./build_assets")

    args = parser.parse_args()
    if args.command == "build-short":
        return cmd_build_short(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
