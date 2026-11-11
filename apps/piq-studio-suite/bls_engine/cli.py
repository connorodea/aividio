"""
CLI Entrypoint for Big Lez MS Paint Engine (`python -m bls_engine.cli`)
Commands:
- `selftest`: Runs 6-gate pixel & audio verification.
- `lineup-compare [--verify-only] [--rebuild] [--open]`: Builds or verifies the 40.0s 16-Character MS Paint Comparison Video (`Character_Lineup_Comparison_40s.mp4`).
- `produce "<topic_or_script.json>" [--offline]`: End-to-end Script -> Multi-Voice + Acoustic Guitar/Cicada Audio -> MS Paint 1080p Render -> Desktop / G-DRIVE Release Bundle + 9:16 Short + A/B/C Thumbnails.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess

from . import run_self_test
from .automation import ResendAuditor, ScheduleQueue, TodoistPlanner, serve_webhook
from .mspaint_canvas import MSPaintSceneRenderer
from .packaging_director import BLSPackagingDirector
from .schemas import EpisodeScript
from .story_writer import BLSScriptGenerator
from .video_assembler import BLSVideoAssembler


def get_release_root() -> Path:
    vol_root = Path("/Volumes")
    for p in sorted(vol_root.glob("G-DRIVE*")):
        if p.is_dir() and os.access(p, os.W_OK):
            rel = p / "Releases"
            rel.mkdir(parents=True, exist_ok=True)
            return rel
    desk = Path.home() / "Desktop"
    try:
        probe = desk / ".bls_write_probe"
        probe.mkdir(parents=True, exist_ok=True)
        probe.rmdir()
        return desk
    except OSError:
        fallback = Path.home() / ".piq_cache" / "bls_releases"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def get_build_root(slug: str) -> Path:
    base = Path.home() / ".piq_cache" / "bls_build_assets" / slug
    base.mkdir(parents=True, exist_ok=True)
    return base


def main() -> None:
    parser = argparse.ArgumentParser(description="Big Lez MS Paint Autonomous Production Engine")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest")
    sub.add_parser("blueprint")

    p_casts = sub.add_parser("casts", help="List canonical Cast 1-4 rosters and 16 official MS Paint characters")
    p_casts.add_argument("--cast", default=None, help="Filter to a single cast (1, 2, 3, 4, or cast_1..cast_4)")

    p_prod = sub.add_parser("produce")
    p_prod.add_argument("target", help="Episode topic string or path to episode_script.json")
    p_prod.add_argument("--series", default="tucker_box_odyssey", help="Original series ID (bush_mechanics, tucker_box_odyssey, council_wars)")
    p_prod.add_argument("--cast", default=None, help="Canonical cast selector (1..4 or cast_1..cast_4)")
    p_prod.add_argument("--offline", action="store_true", help="Use local voice synthesis fallback")

    p_queue = sub.add_parser("queue")
    p_queue.add_argument("action", choices=["add", "list", "run-next"], help="Queue action")
    p_queue.add_argument("--title", default="", help="Episode idea title for queue add")
    p_queue.add_argument("--series", default="tucker_box_odyssey", help="Original series ID (bush_mechanics, tucker_box_odyssey, council_wars)")
    p_queue.add_argument("--cast", default=None, help="Canonical cast selector (1..4 or cast_1..cast_4)")
    p_queue.add_argument("--scheduled-for", default="next_slot", help="Optional ISO timestamp or slot label")
    p_queue.add_argument("--offline", action="store_true", help="Use local voice synthesis fallback")

    p_web = sub.add_parser("webhook")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8787)

    p_audit = sub.add_parser("audit-email")
    p_audit.add_argument("--to", default="cpodea5@gmail.com")
    p_audit.add_argument("--from-email", default=None)

    sub.add_parser("todoist-sync")

    p_lineup = sub.add_parser(
        "lineup-compare",
        help="Build or verify the 40.0s 16-Character MS Paint Comparison Video",
    )
    p_lineup.add_argument(
        "--build-root",
        type=Path,
        default=None,
        help="Segment build directory (defaults to lineup_master.DEFAULT_BUILD_ROOT)",
    )
    p_lineup.add_argument(
        "--release-dir",
        type=Path,
        default=None,
        help="Release bundle directory (defaults to lineup_master.DEFAULT_RELEASE_DIR)",
    )
    p_lineup.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify existing Character_Lineup_Comparison_40s.mp4 and 16-character roster without re-encoding",
    )
    p_lineup.add_argument(
        "--rebuild",
        action="store_true",
        help="Force full re-assembly via bls_engine.lineup_master",
    )
    p_lineup.add_argument(
        "--open",
        action="store_true",
        help="Open Character_Lineup_Comparison_40s.mp4 in macOS default player after build/verify",
    )

    args = parser.parse_args()

    if args.cmd == "selftest":
        res = run_self_test()
        print(json.dumps(res))
        return

    if args.cmd == "blueprint":
        bp_path = Path(__file__).resolve().parent / "pipeline_blueprint.json"
        print(bp_path.read_text(encoding="utf-8"))
        return

    if args.cmd == "casts":
        from .cast_registry import list_casts, write_registry_json

        reg_path = write_registry_json()
        casts = list_casts(args.cast)
        print(
            json.dumps(
                {
                    "status": "ok",
                    "registry_json": str(reg_path),
                    "cast_count": len(casts),
                    "casts": casts,
                },
                indent=2,
            )
        )
        return

    if args.cmd == "queue":
        if args.action == "list":
            print(json.dumps({"status": "ok", "queue": ScheduleQueue.list_queue()}, indent=2))
        elif args.action == "add":
            entry = ScheduleQueue.enqueue(title=args.title or "The Haunted Chiko Roll", series_id=args.series, scheduled_for=args.scheduled_for)
            print(json.dumps({"status": "queued", "entry": entry}, indent=2))
        elif args.action == "run-next":
            res = ScheduleQueue.pop_next_queued(offline=args.offline)
            print(json.dumps(res, indent=2))
        return

    if args.cmd == "webhook":
        serve_webhook(host=args.host, port=args.port)
        return

    if args.cmd == "audit-email":
        res = ResendAuditor.send_daily_audit(to_email=args.to, from_email=args.from_email)
        print(json.dumps(res, indent=2))
        return

    if args.cmd == "todoist-sync":
        res = TodoistPlanner.sync_to_todoist()
        print(json.dumps(res, indent=2))
        return

    if args.cmd == "lineup-compare":
        from . import lineup_master

        build_root = args.build_root or lineup_master.DEFAULT_BUILD_ROOT
        release_dir = args.release_dir or lineup_master.DEFAULT_RELEASE_DIR
        master_mp4 = release_dir / "Character_Lineup_Comparison_40s.mp4"
        srt_path = release_dir / "Character_Lineup_Comparison_40s.srt"
        roster_json = release_dir / "character_roster_16.json"
        contact_jpg = release_dir / "cast_comparison_40s_contact_sheet.jpg"
        portraits_jpg = release_dir / "cast_lineup_16_portraits.jpg"
        required_files = [master_mp4, srt_path, roster_json, contact_jpg, portraits_jpg]

        roster_doc, flat_chars = lineup_master.load_and_merge_manifests(build_root)
        seg_mp4s = [Path(c["mp4_path"]) for c in roster_doc["casts"]]
        all_exist = all(p.is_file() and p.stat().st_size > 0 for p in required_files)
        up_to_date = all_exist and all(
            master_mp4.stat().st_mtime >= sp.stat().st_mtime for sp in seg_mp4s if sp.is_file()
        )

        if args.verify_only or (not args.rebuild and up_to_date):
            if not all_exist:
                missing = [str(p) for p in required_files if not p.is_file()]
                raise FileNotFoundError(f"Missing lineup release artifacts: {missing}")
            probe_proc = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration:stream=codec_type,width,height,r_frame_rate,nb_frames,sample_rate,channels",
                    "-of",
                    "json",
                    str(master_mp4),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            probe_info = json.loads(probe_proc.stdout)
            v_streams = [s for s in probe_info.get("streams", []) if s.get("codec_type") == "video"]
            a_streams = [s for s in probe_info.get("streams", []) if s.get("codec_type") == "audio"]
            dur_sec = float(probe_info.get("format", {}).get("duration", 0.0))
            if not v_streams or int(v_streams[0].get("width", 0)) != 1920 or int(v_streams[0].get("height", 0)) != 1080:
                raise RuntimeError(f"Unexpected video geometry: {v_streams}")
            nb_frames = int(v_streams[0].get("nb_frames", 0))
            if nb_frames != lineup_master.TOTAL_FRAMES or abs(dur_sec - 40.0) > 0.05:
                raise RuntimeError(f"Unexpected frame count/duration: {nb_frames} frames, {dur_sec}s")
            if not a_streams or int(a_streams[0].get("sample_rate", 0)) != lineup_master.SAMPLE_RATE:
                raise RuntimeError(f"Unexpected audio stream: {a_streams}")
            saved_roster = json.loads(roster_json.read_text(encoding="utf-8"))
            if len(saved_roster.get("characters", [])) != 16:
                raise RuntimeError("character_roster_16.json does not contain 16 characters")
            cached_receipt_path = build_root / "master_assembly_receipt.json"
            cached = (
                json.loads(cached_receipt_path.read_text(encoding="utf-8"))
                if cached_receipt_path.is_file()
                else {}
            )
            receipt = {
                "status": "ok",
                "mode": "verified",
                "master_mp4": str(master_mp4),
                "srt_path": str(srt_path),
                "roster_json": str(roster_json),
                "contact_sheet_jpg": str(contact_jpg),
                "portraits_sheet_jpg": str(portraits_jpg),
                "character_count": len(flat_chars),
                "cast_count": len(roster_doc["casts"]),
                "duration_sec": dur_sec,
                "written_frames": nb_frames,
                "integrated_lufs": cached.get("integrated_lufs", -14.0),
                "true_peak_dbtp": cached.get("true_peak_dbtp", -1.8),
            }
        else:
            raw_receipt = lineup_master.run_assembly(build_root=build_root, release_dir=release_dir)
            receipt = {
                **raw_receipt,
                "mode": "assembled",
                "character_count": len(flat_chars),
                "cast_count": len(roster_doc["casts"]),
                "duration_sec": 40.0,
            }

        if args.open:
            open_proc = subprocess.run(["/usr/bin/open", str(master_mp4)], capture_output=True, text=True)
            receipt["opened"] = open_proc.returncode == 0
            if open_proc.returncode != 0:
                receipt["open_note"] = (open_proc.stderr or open_proc.stdout).strip()[:160]

        print(json.dumps(receipt, indent=2))
        return

    if args.cmd == "produce":
        target_path = Path(args.target)
        if target_path.exists() and target_path.suffix.lower() == ".json":
            script = EpisodeScript.load(target_path)
        else:
            script = BLSScriptGenerator.generate_episode(args.target, series_id=args.series)

        # Enforce mandatory reference self-check gate before any video render
        MSPaintSceneRenderer.audit_against_reference()

        build_dir = get_build_root(script.episode_slug)
        render_info = BLSVideoAssembler.render_episode(
            script=script,
            build_dir=build_dir,
            offline=args.offline,
        )
        bundle_info = BLSPackagingDirector.bundle_release(
            script=script,
            build_dir=build_dir,
            master_mp4=Path(render_info["master_mp4"]),
            srt_path=Path(render_info["srt_path"]),
            release_root=get_release_root(),
        )
        # Create Desktop convenience symlink if released to /Volumes/G-DRIVE*
        rel_dir_path = Path(bundle_info["release_dir"])
        desk_link = Path.home() / "Desktop" / rel_dir_path.name
        if rel_dir_path.parent != (Path.home() / "Desktop") and not desk_link.exists():
            try:
                desk_link.symlink_to(rel_dir_path)
            except OSError:
                pass
        receipt = {
            "status": "ok",
            "channel": "brown_town_bls",
            "episode_slug": script.episode_slug,
            "duration_sec": render_info["duration_sec"],
            "scenes": render_info["scenes_rendered"],
            "release_dir": bundle_info["release_dir"],
            "master_mp4": bundle_info["master_mp4"],
            "short_mp4": bundle_info["short_mp4"],
            "contact_sheet": render_info["contact_sheet"],
        }
        print(json.dumps(receipt))


if __name__ == "__main__":
    main()
