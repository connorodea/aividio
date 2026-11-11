"""
CLI Entrypoint for Big Lez MS Paint Engine (`python -m bls_engine.cli`)
Commands:
- `selftest`: Runs 6-gate pixel & audio verification.
- `produce "<topic_or_script.json>" [--offline]`: End-to-end Script -> Multi-Voice + Acoustic Guitar/Cicada Audio -> MS Paint 1080p Render -> Desktop / G-DRIVE Release Bundle + 9:16 Short + A/B/C Thumbnails.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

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

    p_prod = sub.add_parser("produce")
    p_prod.add_argument("target", help="Episode topic string or path to episode_script.json")
    p_prod.add_argument("--series", default="tucker_box_odyssey", help="Original series ID (bush_mechanics, tucker_box_odyssey, council_wars)")
    p_prod.add_argument("--offline", action="store_true", help="Use local voice synthesis fallback")

    p_queue = sub.add_parser("queue")
    p_queue.add_argument("action", choices=["add", "list", "run-next"], help="Queue action")
    p_queue.add_argument("--title", default="", help="Episode idea title for queue add")
    p_queue.add_argument("--series", default="tucker_box_odyssey", help="Original series ID (bush_mechanics, tucker_box_odyssey, council_wars)")
    p_queue.add_argument("--scheduled-for", default="next_slot", help="Optional ISO timestamp or slot label")
    p_queue.add_argument("--offline", action="store_true", help="Use local voice synthesis fallback")

    p_web = sub.add_parser("webhook")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8787)

    p_audit = sub.add_parser("audit-email")
    p_audit.add_argument("--to", default="cpodea5@gmail.com")
    p_audit.add_argument("--from-email", default=None)

    sub.add_parser("todoist-sync")

    args = parser.parse_args()

    if args.cmd == "selftest":
        res = run_self_test()
        print(json.dumps(res))
        return

    if args.cmd == "blueprint":
        bp_path = Path(__file__).resolve().parent / "pipeline_blueprint.json"
        print(bp_path.read_text(encoding="utf-8"))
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
