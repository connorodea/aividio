"""
Non-Interactive CLI for PIQ High-CPM Packaging Director (`piq_packaging_engine/cli.py`)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .desktop_release_bundler import DesktopReleaseBundler
from .thumbnail_compositor import assert_zero_imagedraw_in_packaging
from .youtube_uploader import YouTubeStudioUploader


def _resolve_root(raw_root: str) -> Path:
    try:
        from piq_engine.cli import resolve_build_root
        return resolve_build_root(raw_root)
    except Exception:
        return Path(raw_root)


def cmd_bundle_release(args: argparse.Namespace) -> int:
    assert_zero_imagedraw_in_packaging(Path(__file__).resolve().parent)
    build_dir = _resolve_root(args.build_root) / args.slug
    build_dir.mkdir(parents=True, exist_ok=True)
    from piq_engine.cli import get_release_root
    desktop_dir = get_release_root(args.desktop_dir)
    master_mp4 = Path(args.master_mp4) if args.master_mp4 else None

    bundler = DesktopReleaseBundler(
        build_dir=build_dir,
        desktop_root=desktop_dir,
        enable_network=not args.offline,
    )
    manifest = bundler.bundle_episode_to_desktop(
        episode_slug=args.slug,
        master_mp4_override=master_mp4,
        prefer_playwright=args.playwright,
    )
    print(json.dumps(manifest.to_dict(), indent=2))
    if not manifest.audit.passed:
        print("⚠️ Packaging audit warnings detected; inspect ad_safety_green_icon_audit.json.", file=sys.stderr)
        return 2
    print(f"✅ Complete Episode Release Packaged to Desktop: {manifest.desktop_release_dir}")
    return 0


def cmd_upload_release(args: argparse.Namespace) -> int:
    build_root = _resolve_root(args.build_root)
    uploader = YouTubeStudioUploader(
        client_secrets_path=Path(args.client_secrets) if args.client_secrets else None,
        studio_browser_profile_dir=Path(args.studio_ab_profile) if args.studio_ab_profile else None,
    )
    slug, rel_dir = uploader.resolve_release_dir(args.target, build_root)
    receipt = uploader.upload_release_package(
        episode_slug=slug,
        release_dir=rel_dir,
        privacy_status=args.privacy,
        include_short=args.include_short,
        dry_run=args.dry_run,
        force=args.force,
    )
    print(json.dumps(receipt.to_dict(), indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PIQ High-CPM Packaging Director & Desktop Release CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bun = sub.add_parser("bundle-release", help="Generate A/B/C packaging kit & publish folder to ~/Desktop/<Video Title>/")
    p_bun.add_argument("--slug", required=True)
    p_bun.add_argument("--master-mp4", default="")
    p_bun.add_argument("--desktop-dir", default="")
    p_bun.add_argument("--build-root", default="./build_assets")
    p_bun.add_argument("--playwright", action="store_true")
    p_bun.add_argument("--offline", action="store_true")

    p_up = sub.add_parser("upload-release", help="Upload packaged release to YouTube Studio (Unlisted/Draft + A/B/C)")
    p_up.add_argument("--target", required=True, help="Episode slug or Desktop folder path")
    p_up.add_argument("--privacy", choices=["unlisted", "private", "public"], default="unlisted")
    p_up.add_argument("--client-secrets", default="")
    p_up.add_argument("--studio-ab-profile", default="")
    p_up.add_argument("--include-short", action="store_true")
    p_up.add_argument("--dry-run", action="store_true")
    p_up.add_argument("--force", action="store_true")
    p_up.add_argument("--build-root", default="./build_assets")

    args = parser.parse_args()
    if args.command == "bundle-release":
        return cmd_bundle_release(args)
    if args.command == "upload-release":
        return cmd_upload_release(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
