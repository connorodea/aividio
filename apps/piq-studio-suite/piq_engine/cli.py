from __future__ import annotations
"""
PIQ CLI Entrypoint
Deterministic CLI Workflow:
1. preflight <script.docx> [--launch-resolve]: Stage 1 Parallel Audio + B-Roll Prefetch + Stage 2 Contact Sheet Gate -> halts.
2. render <script.docx> [--launch-resolve] [--upload]: Stage 3 ProRes 4444 Overlays + DaVinci Assembly + Post-Audit + Desktop Bundle (+ optional YouTube upload).
3. swap <clip_id> <target>: Updates a specific slot in broll_manifest.json before rendering.
4. sponsor_read <script_or_slug>: Auto-slots a 60-90s high-CPM sponsor integration chapter ($35-$65 CPM).
5. upload <slug_or_release_dir>: Stages Unlisted/Draft upload, 00:00 chapters, high-CPM tags, pinned comment, & A/B/C Test & Compare thumbnails.
6. export_mla <slug>: Exports Spanish (es-ES) and German (de-DE) zero-shot cloned multi-language audio tracks.
7. research <topic>: Runs PIQ Story Engine OSINT harvest on a topic.
8. produce <target> [--launch-resolve]: Runs full pipeline from topic or .docx script.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .audio_gate import AudioGate, parse_docx_chapters
from .broll_auditor import BRollAuditor
from .renderer import Renderer


def get_external_g_drive() -> Path | None:
    """Returns the mounted /Volumes/G-DRIVE* path when plugged in and writable, else None."""
    if os.environ.get("PIQ_DISABLE_GDRIVE", "").strip() == "1":
        return None
    vol_root = Path("/Volumes")
    try:
        for cand_name in ("G-DRIVE *INT*", "G-DRIVE"):
            p = vol_root / cand_name
            if p.exists() and p.is_dir() and os.access(p, os.W_OK):
                return p
        for p in sorted(vol_root.glob("G-DRIVE*")):
            if p.is_dir() and os.access(p, os.W_OK):
                return p
    except OSError:
        pass
    return None


def get_release_root(desktop_override: str | Path | None = None) -> Path:
    """
    Rule 8 Storage & Drive Routing Protocol:
    Routes finished release bundles to `/Volumes/G-DRIVE*/Releases` (+ Desktop convenience symlink)
    whenever G-DRIVE is plugged in, falling back to `~/Desktop` only when disconnected.
    """
    if desktop_override and str(desktop_override).strip():
        p = Path(desktop_override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    gdrive = get_external_g_drive()
    if gdrive is not None:
        try:
            rel = gdrive / "Releases"
            rel.mkdir(parents=True, exist_ok=True)
            return rel
        except OSError:
            pass
    desk = Path.home() / "Desktop"
    desk.mkdir(parents=True, exist_ok=True)
    return desk


def get_build_root() -> Path:
    """
    Upgrade 1: Decouples external storage (/Volumes/G-DRIVE symlink fallback).
    Automatically falls back to ~/.piq_cache/build_assets when ./build_assets is a
    disconnected or sandboxed external volume symlink.
    """
    primary = Path.cwd() / "build_assets"
    try:
        if primary.is_symlink():
            try:
                resolved = primary.resolve()
            except OSError:
                resolved = None
            target_check = resolved if (resolved and resolved.exists()) else (resolved.parent if resolved else None)
            if target_check is None or not os.access(target_check, os.W_OK):
                fallback = Path(os.path.expanduser("~")) / ".piq_cache" / "build_assets"
                os.makedirs(fallback, exist_ok=True)
                return fallback
        primary.mkdir(parents=True, exist_ok=True)
        probe = primary / ".piq_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return primary
    except OSError:
        fallback = Path(os.path.expanduser("~")) / ".piq_cache" / "build_assets"
        os.makedirs(fallback, exist_ok=True)
        return fallback


def resolve_build_root(build_root_arg: str | Path | None = None) -> Path:
    """Resolves a CLI --build-root argument with automatic ~/.piq_cache/build_assets fallback."""
    if not build_root_arg or str(build_root_arg) in ("./build_assets", "build_assets"):
        return get_build_root()
    candidate = Path(build_root_arg)
    try:
        if candidate.is_symlink():
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = None
            target_check = resolved if (resolved and resolved.exists()) else (resolved.parent if resolved else None)
            if target_check is None or not os.access(target_check, os.W_OK):
                fallback = Path(os.path.expanduser("~")) / ".piq_cache" / "build_assets"
                os.makedirs(fallback, exist_ok=True)
                return fallback
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / ".piq_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return candidate
    except OSError:
        fallback = Path(os.path.expanduser("~")) / ".piq_cache" / "build_assets"
        os.makedirs(fallback, exist_ok=True)
        return fallback


def main():
    parser = argparse.ArgumentParser(description="PIQ Master Production Engine CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # 1. preflight
    p_pre = subparsers.add_parser("preflight", help="Run Stage 1 Parallel Audio/Prefetch + Stage 2 Contact Sheet Gate")
    p_pre.add_argument("script", type=str, help="Path to script .docx file")
    p_pre.add_argument(
        "--launch-resolve",
        action="store_true",
        help="Check Resolve IPC and launch DaVinci Resolve headless (-nogui) if closed",
    )
    p_pre.add_argument("--offline", action="store_true", help="Disable live archive B-roll prefetch")

    # 2. render
    p_ren = subparsers.add_parser("render", help="Run Stage 3 Overlays + DaVinci Assembly + Post-Audit")
    p_ren.add_argument("script", type=str, help="Path to script .docx file")
    p_ren.add_argument(
        "--launch-resolve",
        action="store_true",
        help="Launch DaVinci Resolve headless (-nogui) if down; only fall back to FFmpeg if Resolve binary is missing",
    )
    p_ren.add_argument(
        "--upload",
        action="store_true",
        help="Automatically stage finished Desktop package to YouTube Studio as Unlisted after render",
    )

    # 3. swap
    p_sw = subparsers.add_parser("swap", help="Swap a specific clip slot")
    p_sw.add_argument("clip_id", type=str, help="e.g. ch04_b02")
    p_sw.add_argument("target", type=str, help="New URL, query, exhibit:ID, or raw video file path")

    # 4. sponsor_read (ROI 1: High-CPM Sponsor Integration Auto-Slotting)
    p_sp = subparsers.add_parser("sponsor_read", help="Auto-slot a 60-90s high-CPM sponsor read chapter into .docx or blueprint")
    p_sp.add_argument("target", type=str, help="Path to .docx script or episode slug")
    p_sp.add_argument("--brand", required=True, help="Sponsor brand (e.g. Ground News, TradingView, Masterworks, NordVPN)")
    p_sp.add_argument("--headline", default="Exclusive 40% Off Annual Plan", help="Sponsor offer headline")
    p_sp.add_argument("--offer-url", required=True, help="Vanity sponsor URL (e.g. ground.news/piq)")
    p_sp.add_argument("--promo-code", default="PIQ", help="Promo code")
    p_sp.add_argument("--duration-sec", type=float, default=75.0, help="Target sponsor slot duration (60-90s)")
    p_sp.add_argument("--after-chapter", type=int, default=3, help="Chapter index after which to slot sponsor read")

    # 5. upload (Upgrade 3: Multimodal YouTube Studio Packaging Upload Gate)
    p_up = subparsers.add_parser(
        "upload",
        help="Stage packaged episode to YouTube Studio (Unlisted/Draft, 00:00 chapters, tags, pinned comment, A/B/C thumbnails)",
    )
    p_up.add_argument("target", type=str, help="Episode slug or ~/Desktop/<Video Title>/ folder path")
    p_up.add_argument("--privacy", choices=["unlisted", "private", "public"], default="unlisted")
    p_up.add_argument("--category-id", type=str, default="25")
    p_up.add_argument("--client-secrets", type=str, default="")
    p_up.add_argument("--studio-ab-profile", type=str, default="")
    p_up.add_argument("--include-short", action="store_true", help="Also stage the clean 9:16 companion Short")
    p_up.add_argument("--rotate-next", action="store_true", help="Advance active A/B/C thumbnail & title rotation")
    p_up.add_argument("--dry-run", action="store_true", help="Validate upload payloads & thumbnails without calling API")
    p_up.add_argument("--force", action="store_true", help="Upload even if youtube_upload_receipt.json exists")

    # 6. export_mla (ROI 2: Multi-Language Audio Track Export)
    p_mla = subparsers.add_parser("export_mla", help="Export es-ES and de-DE Fish Audio zero-shot cloned MLA tracks")
    p_mla.add_argument("slug", type=str, help="Episode slug")
    p_mla.add_argument("--locales", nargs="*", default=["es-ES", "de-DE"])

    # 7. research
    p_res = subparsers.add_parser("research", help="Run PIQ Story Engine research on a topic")
    p_res.add_argument("topic", type=str, help="Research topic, query, or YouTube URL")
    p_res.add_argument("--slug", type=str, default="", help="Optional episode slug")

    # 8. produce
    p_prod = subparsers.add_parser("produce", help="Run full pipeline from topic or .docx script")
    p_prod.add_argument("target", type=str, help="Topic query or path to .docx script")
    p_prod.add_argument("--slug", type=str, default="", help="Optional episode slug")
    p_prod.add_argument(
        "--launch-resolve",
        action="store_true",
        help="Pre-warm DaVinci Resolve headless daemon (-nogui) if closed",
    )

    args = parser.parse_args()
    build_root = get_build_root()

    if args.command == "preflight":
        script_p = Path(args.script).resolve()
        assert script_p.exists(), f"Script file not found: {script_p}"
        stem = script_p.stem
        build_dir = build_root / stem
        build_dir.mkdir(parents=True, exist_ok=True)

        if args.launch_resolve:
            from piq_resolve_subagent import ResolveTimelineDirector
            daemon_info = ResolveTimelineDirector().ensure_headless_daemon(ipc_wait_sec=5.0)
            print(f"🎬 DaVinci Resolve Daemon Gate: {daemon_info['reason']}")

        audio_gate = AudioGate()
        audio_gate.run_stage_1(script_p, build_dir, prefetch_broll=not args.offline)

        from piq_showrunner import PIQMasterShowrunner
        enh = PIQMasterShowrunner.run_preflight_enhancements(script_p, build_dir, offline=args.offline)
        contact_sheet = Path(enh["contact_sheet"])

        print("\n" + "=" * 70)
        print("PREFLIGHT COMPLETE — WAITING FOR REVIEW")
        print("=" * 70)
        print(f"📁 Active Build Root: {build_root}")
        print(f"🖼️ Contact Sheet: {contact_sheet}")
        print("Review the contact sheet. If satisfied, type 'approved' to proceed to Stage 3 render.")
        print("To replace any clip, type: swap <clip_id> '<new_url_or_query>'")

    elif args.command == "render":
        script_p = Path(args.script).resolve()
        assert script_p.exists(), f"Script file not found: {script_p}"
        stem = script_p.stem
        build_dir = build_root / stem

        chapters = parse_docx_chapters(script_p)
        master_audio = build_dir / "master_episode_narration_48k.wav"
        exports_root = (build_root.parent / "exports") if "G-DRIVE" in str(build_root.resolve()) else (Path.cwd() / "exports")
        try:
            exports_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            exports_root = build_dir
        out_mp4 = exports_root / f"{stem}_Master_1080p.mp4"

        renderer = Renderer(build_dir, launch_resolve=args.launch_resolve)
        renderer.run_stage_3(chapters, master_audio, out_mp4)

        if args.upload:
            from piq_packaging_engine.youtube_uploader import YouTubeStudioUploader
            uploader = YouTubeStudioUploader()
            ep_slug, rel_dir = uploader.resolve_release_dir(stem, build_root)
            receipt = uploader.upload_release_package(ep_slug, rel_dir, privacy_status="unlisted")
            print(f"🚀 Staged to YouTube Studio ({receipt.privacy_status}): {receipt.studio_edit_url}")

    elif args.command == "swap":
        clip_id = args.clip_id
        target = args.target
        print(f"🔄 Swapping {clip_id} -> {target}...")

        build_dirs = list(build_root.glob("*"))
        updated = False
        from piq_broll_engine import SemanticStage2Populator
        for bd in build_dirs:
            if not bd.is_dir():
                continue
            mf = bd / "broll_manifest.json"
            if mf.exists():
                data = json.loads(mf.read_text(encoding="utf-8"))
                if any(item.get("clip_id") == clip_id for item in data):
                    populator = SemanticStage2Populator(bd)
                    res = populator.swap_single_slot(clip_id, target)
                    print(f"✅ Swapped {clip_id} -> {res.get('provider')}: {res.get('path')}")
                    print(f"🖼️ Contact Sheet: {res.get('contact_sheet')}")
                    updated = True
                    break
        if not updated:
            print(f"⚠️ Clip ID {clip_id} not found in any active broll_manifest.json under {build_root}")

    elif args.command == "sponsor_read":
        from piq_story_engine import DirectorBlueprint, SponsorSlotAutoSlotter, SponsorSlotSpec

        spec = SponsorSlotSpec(
            brand_name=args.brand,
            offer_headline=args.headline,
            offer_url=args.offer_url,
            promo_code=args.promo_code,
            target_duration_sec=args.duration_sec,
            insert_after_chapter=args.after_chapter,
        )
        t_path = Path(args.target)
        if t_path.exists() and t_path.suffix.lower() == ".docx":
            ep_dir = build_root / t_path.stem
            res = SponsorSlotAutoSlotter.inject_into_docx_script(t_path, spec, build_dir=ep_dir)
            print(json.dumps(res, indent=2))
        else:
            slug = t_path.stem
            ep_dir = build_root / slug
            bp_file = ep_dir / "director_blueprint.json"
            assert bp_file.exists(), f"Script .docx or blueprint not found for '{args.target}'"
            bp = DirectorBlueprint.load(bp_file)
            SponsorSlotAutoSlotter.inject_into_blueprint(bp, spec)
            bp.save(bp_file)
            print(json.dumps({"status": "injected", "slug": slug, "brand": args.brand, "chapters": len(bp.chapters)}, indent=2))

    elif args.command == "upload":
        from piq_packaging_engine.youtube_uploader import YouTubeStudioUploader

        uploader = YouTubeStudioUploader(
            client_secrets_path=Path(args.client_secrets) if args.client_secrets else None,
            studio_browser_profile_dir=Path(args.studio_ab_profile) if args.studio_ab_profile else None,
        )
        ep_slug, rel_dir = uploader.resolve_release_dir(args.target, build_root)
        if args.rotate_next:
            rot = uploader.rotate_abc_variant(rel_dir)
            print(json.dumps(rot, indent=2))
            return
        receipt = uploader.upload_release_package(
            episode_slug=ep_slug,
            release_dir=rel_dir,
            privacy_status=args.privacy,
            category_id=args.category_id,
            include_short=args.include_short,
            dry_run=args.dry_run,
            force=args.force,
        )
        print(json.dumps(receipt.to_dict(), indent=2))

    elif args.command == "export_mla":
        from piq_audio_engine import MultiLanguageAudioExporter

        ep_dir = build_root / args.slug
        exporter = MultiLanguageAudioExporter()
        res = exporter.export_episode_mla_tracks(ep_dir, args.slug, locales=tuple(args.locales))
        print(json.dumps(res.to_dict(), indent=2))

    elif args.command == "research":
        topic = args.topic
        slug = args.slug or "".join(c if c.isalnum() else "_" for c in topic.lower())[:32].strip("_")
        import piq_story_engine.cli as story_cli
        harv_args = argparse.Namespace(
            slug=slug,
            query=topic,
            thesis="",
            wayback_domain="",
            build_root=str(build_root),
        )
        print(f"🔬 Starting research on topic: {topic} (slug: {slug})...")
        story_cli.cmd_harvest(harv_args)

    elif args.command == "produce":
        target = args.target
        target_path = Path(target)
        if args.launch_resolve:
            from piq_resolve_subagent import ResolveTimelineDirector
            daemon_info = ResolveTimelineDirector().ensure_headless_daemon(ipc_wait_sec=5.0)
            print(f"🎬 DaVinci Resolve Daemon Gate: {daemon_info['reason']}")

        if target_path.exists() and target_path.suffix.lower() == ".docx":
            print(f"🎬 Producing from existing script: {target_path}...")
            script_p = target_path.resolve()
            stem = script_p.stem
            build_dir = build_root / stem
            build_dir.mkdir(parents=True, exist_ok=True)

            audio_gate = AudioGate()
            audio_gate.run_stage_1(script_p, build_dir, prefetch_broll=True)

            from piq_showrunner import PIQMasterShowrunner
            enh = PIQMasterShowrunner.run_preflight_enhancements(script_p, build_dir)
            contact_sheet = Path(enh["contact_sheet"])
            print(f"🖼️ Contact Sheet: {contact_sheet}")
        else:
            slug = args.slug or "".join(c if c.isalnum() else "_" for c in target.lower())[:32].strip("_")
            print(f"🎬 Producing from topic: {target} (slug: {slug})...")
            import piq_story_engine.cli as story_cli
            pipe_args = argparse.Namespace(
                slug=slug,
                query=target,
                thesis="",
                wayback_domain="",
                targets=[target],
                max_per_search=5,
                top_k=10,
                competitor_gap=True,
                whisper_lock=False,
                auto_slice_broll=False,
                blueprint="",
                out=str(Path.cwd() / "scripts" / f"{slug}.docx"),
                min_words=2500,
                max_words=3650,
                script_only=False,
                build_root=str(build_root),
            )
            story_cli.cmd_harvest(pipe_args)


if __name__ == "__main__":
    main()
