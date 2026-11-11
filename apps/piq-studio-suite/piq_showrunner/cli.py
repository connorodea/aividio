"""
Non-Interactive CLI for PIQ Master Showrunner (`piq_showrunner/cli.py`, v2.2.0)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import PIQMasterShowrunner


def _resolve_root(raw_root: str) -> Path:
    try:
        from piq_engine.cli import resolve_build_root
        return resolve_build_root(raw_root)
    except Exception:
        return Path(raw_root)


def main() -> int:
    parser = argparse.ArgumentParser(description="PIQ Master Showrunner Lifecycle Hooks & v2.2.0 Spec Bridge CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_spec = sub.add_parser("compile-v2-spec", help="Bridge .docx or DirectorBlueprint JSON into studio_core v2.2.0 EpisodeSpec")
    p_spec.add_argument("--source", required=True, help="Path to .docx script or director_blueprint.json")
    p_spec.add_argument("--media-dir", required=True, help="Directory containing source video/still/audio files")
    p_spec.add_argument("--channel", default="power_in_question", help="Channel profile (power_in_question | six_insider)")
    p_spec.add_argument("--sources-json", default="", help="Optional SourceReference JSON path")
    p_spec.add_argument("--out-spec", required=True, help="Output EpisodeSpec JSON path")
    p_spec.add_argument("--sponsor-name", default="", help="Optional native sponsor brand name")
    p_spec.add_argument("--offer-headline", default="", help="Optional sponsor offer headline")
    p_spec.add_argument("--cta-url", default="", help="Optional sponsor offer URL")
    p_spec.add_argument("--promo-code", default="PIQ", help="Optional sponsor promo code")
    p_spec.add_argument("--sponsor-narration", default="", help="Optional spoken sponsor read")
    p_spec.add_argument("--after-chapter", type=int, default=1, help="Insert sponsor after chapter index")

    p_pre = sub.add_parser("preflight-hooks", help="Run Soundbite Splicer + Archival B-Roll Stage 2 + 3-Stem Audio Mix")
    p_pre.add_argument("--script", required=True)
    p_pre.add_argument("--build-root", default="./build_assets")
    p_pre.add_argument("--offline", action="store_true")

    p_post = sub.add_parser("post-render-hooks", help="Bundle A/B/C Desktop Release + Build 9:16 YouTube Short")
    p_post.add_argument("--slug", required=True)
    p_post.add_argument("--master-mp4", default="")
    p_post.add_argument("--desktop-dir", default="")
    p_post.add_argument("--build-root", default="./build_assets")
    p_post.add_argument("--offline", action="store_true")

    args = parser.parse_args()

    if args.command == "compile-v2-spec":
        sponsor_cfg = None
        if args.sponsor_name and args.sponsor_narration:
            sponsor_cfg = {
                "sponsor_name": args.sponsor_name,
                "offer_headline": args.offer_headline or args.sponsor_name,
                "cta_url": args.cta_url or "https://example.com",
                "promo_code": args.promo_code,
                "narration": args.sponsor_narration,
                "after_chapter": args.after_chapter,
            }
        res = PIQMasterShowrunner.compile_v2_episode_spec(
            source_path=Path(args.source).resolve(),
            media_dir=Path(args.media_dir).resolve(),
            out_spec_path=Path(args.out_spec).resolve(),
            channel_id=args.channel,
            sources_json=Path(args.sources_json).resolve() if args.sources_json else None,
            sponsor=sponsor_cfg,
        )
        print(json.dumps(res, indent=2))
        return 0

    build_root = _resolve_root(args.build_root)

    if args.command == "preflight-hooks":
        sc_p = Path(args.script).resolve()
        bd = build_root / sc_p.stem
        res = PIQMasterShowrunner.run_preflight_enhancements(sc_p, bd, offline=args.offline)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "post-render-hooks":
        bd = build_root / args.slug
        mp4 = Path(args.master_mp4) if args.master_mp4 else None
        desk = Path(args.desktop_dir) if args.desktop_dir else None
        res = PIQMasterShowrunner.run_post_render_delivery(
            episode_slug=args.slug,
            build_dir=bd,
            master_mp4=mp4,
            desktop_root=desk,
            offline=args.offline,
        )
        print(json.dumps(res, indent=2))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
