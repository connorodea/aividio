"""
Non-Interactive CLI for PIQ Archival B-Roll & Visual Exhibit Hunter (`piq_broll_engine/cli.py`)
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .archive_video_harvester import MultiArchiveVideoHarvester
from .schemas import ExhibitDocumentSpec
from .semantic_slot_matcher import SemanticStage2Populator
from .visual_exhibit_animator import VisualExhibitAnimator, assert_zero_imagedraw_in_package


def _resolve_root(raw_root: str) -> Path:
    try:
        from piq_engine.cli import resolve_build_root
        return resolve_build_root(raw_root)
    except Exception:
        return Path(raw_root)


def cmd_harvest_archives(args: argparse.Namespace) -> int:
    build_dir = _resolve_root(args.build_root) / args.slug
    harvester = MultiArchiveVideoHarvester(build_dir / "archival_source_cache")
    cands = harvester.search_all_archives(args.query, per_source_limit=args.limit)
    out_json = build_dir / "archival_candidates.json"
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps([asdict(c) for c in cands], indent=2), encoding="utf-8")
    print(f"🎞️ Found {len(cands)} archival video candidates -> {out_json}")
    return 0


def cmd_render_exhibit(args: argparse.Namespace) -> int:
    assert_zero_imagedraw_in_package(Path(__file__).resolve().parent)
    spec = ExhibitDocumentSpec(
        exhibit_id=args.id,
        kicker=args.kicker,
        document_title=args.title,
        entity_name=args.entity,
        filing_date=args.date,
        body_excerpt=args.body,
        highlighted_quote_or_figure=args.highlight,
        source_citation=args.citation,
        theme=args.theme,
        camera_style=args.camera,
    )
    out_p = Path(args.out)
    VisualExhibitAnimator.render_exhibit_to_mp4(spec, out_mp4=out_p, duration_sec=args.duration)
    print(f"📄 Rendered 1080p30 sub-pixel rostrum exhibit: {out_p}")
    return 0


def cmd_populate_stage2(args: argparse.Namespace) -> int:
    assert_zero_imagedraw_in_package(Path(__file__).resolve().parent)
    build_dir = _resolve_root(args.build_root) / args.slug
    build_dir.mkdir(parents=True, exist_ok=True)
    pool_dirs = [Path(p) for p in args.local_pools] if args.local_pools else None

    populator = SemanticStage2Populator(
        build_dir=build_dir,
        local_pool_dirs=pool_dirs,
        enable_network_harvest=not args.offline,
    )
    docx_p = Path(args.script) if args.script else None
    bp_p = Path(args.blueprint) if args.blueprint else None
    plan, cs_path = populator.populate_stage2(
        episode_slug=args.slug,
        docx_path=docx_p,
        blueprint_path=bp_p,
    )
    print(
        f"✅ Populated Stage 2 ({plan.total_slots} verified slots: "
        f"{plan.archival_video_slots} archival clips + {plan.rostrum_exhibit_slots} rostrum exhibits).\n"
        f"🖼️ Contact Sheet: {cs_path}"
    )
    return 0


def cmd_swap_slot(args: argparse.Namespace) -> int:
    build_dir = _resolve_root(args.build_root) / args.slug
    populator = SemanticStage2Populator(build_dir=build_dir)
    res = populator.swap_single_slot(clip_id=args.clip_id, target=args.target)
    print(f"🔄 Swapped & verified {args.clip_id}: {json.dumps(res, indent=2)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PIQ Archival B-Roll & Visual Exhibit Hunter CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_harv = sub.add_parser("harvest-archives", help="Search 6 public-domain/editorial video archives")
    p_harv.add_argument("--slug", required=True)
    p_harv.add_argument("--query", required=True)
    p_harv.add_argument("--limit", type=int, default=3)
    p_harv.add_argument("--build-root", default="./build_assets")

    p_ex = sub.add_parser("render-exhibit", help="Render a single 1080p30 3D rostrum primary-document exhibit")
    p_ex.add_argument("--id", default="exhibit_01")
    p_ex.add_argument("--kicker", default="SEC FORM 10-K // PRIMARY RECORD")
    p_ex.add_argument("--title", required=True)
    p_ex.add_argument("--entity", default="Institutional Filing")
    p_ex.add_argument("--date", default="Verified Record")
    p_ex.add_argument("--body", required=True)
    p_ex.add_argument("--highlight", required=True)
    p_ex.add_argument("--citation", default="SEC EDGAR Archive")
    p_ex.add_argument("--theme", choices=["parchment", "microfiche"], default="parchment")
    p_ex.add_argument("--camera", choices=["push_pan", "top_down_scan", "oblique_drift"], default="push_pan")
    p_ex.add_argument("--duration", type=float, default=6.2)
    p_ex.add_argument("--out", required=True)

    p_pop = sub.add_parser("populate-stage2", help="Populate Stage 2 broll_pool, manifest & contact sheet")
    p_pop.add_argument("--slug", required=True)
    p_pop.add_argument("--script", default="")
    p_pop.add_argument("--blueprint", default="")
    p_pop.add_argument("--local-pools", nargs="*", default=[])
    p_pop.add_argument("--offline", action="store_true")
    p_pop.add_argument("--build-root", default="./build_assets")

    p_sw = sub.add_parser("swap-slot", help="Live swap a specific chXX_bYY slot with URL, query, file, or exhibit:ID")
    p_sw.add_argument("--slug", required=True)
    p_sw.add_argument("--clip-id", required=True, help="e.g. ch04_b02")
    p_sw.add_argument("--target", required=True, help="Video URL, local path, archive query, or exhibit:FACT_ID")
    p_sw.add_argument("--build-root", default="./build_assets")

    args = parser.parse_args()
    if args.command == "harvest-archives":
        return cmd_harvest_archives(args)
    if args.command == "render-exhibit":
        return cmd_render_exhibit(args)
    if args.command == "populate-stage2":
        return cmd_populate_stage2(args)
    if args.command == "swap-slot":
        return cmd_swap_slot(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
