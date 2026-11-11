"""
Non-Interactive CLI for PIQ Investigative Researcher (`piq-researcher`),
A1 Hollywood Director (`piq-scriptwriter`), Sponsor Slot Injector,
Archival Soundbite Audio Splicer, and `/research` -> `preflight` Production Trigger.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from .cpm_script_auditor import CPMScriptAuditor
from .director_docx_compiler import DirectorDocxCompiler
from .osint_harvester import PublicRecordOSINTHarvester
from .schemas import DirectorBlueprint, EvidenceVault, SponsorSlotSpec, VideoEvidenceLeads
from .soundbite_splicer import ArchivalSoundbiteSplicer
from .sponsor_slot_injector import SponsorSlotAutoSlotter
from .video_scrubber import ThreeTierVideoScrubber


def _resolve_root(raw_root: str) -> Path:
    try:
        from piq_engine.cli import resolve_build_root
        return resolve_build_root(raw_root)
    except Exception:
        return Path(raw_root)


def cmd_harvest(args: argparse.Namespace) -> int:
    out_dir = _resolve_root(args.build_root) / args.slug / "research"
    out_dir.mkdir(parents=True, exist_ok=True)
    harvester = PublicRecordOSINTHarvester()
    vault = harvester.run_full_harvest(
        episode_slug=args.slug,
        query=args.query,
        high_cpm_thesis=args.thesis or "",
        wayback_domain=args.wayback_domain or "",
    )
    vault_path = vault.save(out_dir / "evidence_vault.json")
    print(f"✅ Public-record OSINT vault saved: {vault_path} ({len(vault.facts)} initial records)")
    return 0


def cmd_scrub_videos(args: argparse.Namespace) -> int:
    ep_dir = _resolve_root(args.build_root) / args.slug
    out_dir = ep_dir / "research"
    scrubber = ThreeTierVideoScrubber(out_dir / "video_scrub_work")

    bites = scrubber.tier1_sweep_urls_or_queries(
        targets=args.targets,
        max_per_search=args.max_per_search,
        top_k_bites=args.top_k,
    )

    vault_path = out_dir / "evidence_vault.json"
    if args.competitor_gap and vault_path.exists():
        vault = EvidenceVault.load(vault_path)
        gaps = scrubber.analyze_competitor_blind_spots(vault)
        vault.save(vault_path)
        print(f"🔎 Competitor Blind-Spot Matrix updated ({len(gaps)} uncovered primary receipts).")

    if args.whisper_lock:
        bites = scrubber.tier2_whisper_lock_soundbites(bites, max_locks=args.max_whisper_locks)

    broll_windows = []
    broll_out_dir = ep_dir / "broll_slices"
    if args.auto_slice_broll and bites:
        broll_windows.extend(
            scrubber.tier3_auto_download_and_slice_top_sources(
                bites, broll_out_dir=broll_out_dir, max_sources=args.max_broll_sources
            )
        )

    for local_vid in args.local_videos or []:
        vp = Path(local_vid)
        if vp.exists():
            broll_windows.extend(
                scrubber.tier3_scrub_local_video_broll(vp, broll_out_dir=broll_out_dir)
            )

    leads = VideoEvidenceLeads(
        episode_slug=args.slug,
        videos_swept_tier1=len(args.targets) * args.max_per_search,
        videos_whisper_locked_tier2=sum(1 for b in bites if b.word_locked_whisper),
        videos_ocr_scrubbed_tier3=len(broll_windows),
        soundbites=bites,
        broll_windows=broll_windows,
    )
    leads_path = leads.save(out_dir / "video_evidence_leads.json")
    print(f"🎞️ Video evidence leads saved: {leads_path} ({len(bites)} soundbites, {len(broll_windows)} B-roll windows)")
    return 0


def cmd_inject_sponsor(args: argparse.Namespace) -> int:
    ep_dir = _resolve_root(args.build_root) / args.slug
    spec = SponsorSlotSpec(
        brand_name=args.brand,
        offer_headline=args.headline,
        offer_url=args.offer_url,
        promo_code=args.promo_code,
        target_duration_sec=args.duration_sec,
        insert_after_chapter=args.after_chapter,
    )
    if args.docx and Path(args.docx).exists():
        res = SponsorSlotAutoSlotter.inject_into_docx_script(Path(args.docx), spec, build_dir=ep_dir)
        print(json.dumps(res, indent=2))
        return 0

    bp_path = Path(args.blueprint) if args.blueprint else (ep_dir / "director_blueprint.json")
    assert bp_path.exists(), f"Missing blueprint or docx for sponsor slot injection: {bp_path}"
    bp = DirectorBlueprint.load(bp_path)
    SponsorSlotAutoSlotter.inject_into_blueprint(bp, spec)
    bp.save(bp_path)
    print(f"💼 Injected 60-90s sponsor slot ({args.brand}) into {bp_path}")
    return 0


def cmd_audit_blueprint(args: argparse.Namespace) -> int:
    ep_dir = _resolve_root(args.build_root) / args.slug
    bp_path = Path(args.blueprint) if args.blueprint else (ep_dir / "director_blueprint.json")
    vault_path = ep_dir / "research" / "evidence_vault.json"
    assert bp_path.exists(), f"Missing blueprint JSON: {bp_path}"

    bp = DirectorBlueprint.load(bp_path)
    vault = EvidenceVault.load(vault_path) if vault_path.exists() else None
    max_w = args.max_words + (260 if any(c.is_sponsor_slot for c in bp.chapters) else 0)
    report = CPMScriptAuditor.audit_and_heal_blueprint(
        bp,
        vault=vault,
        min_words=args.min_words,
        max_words=max_w,
    )
    bp.save(bp_path)
    report_path = ep_dir / "table_read_audit_report.json"
    report_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

    print(json.dumps(report.to_dict(), indent=2))
    if not report.passed:
        print("❌ Showrunner Table-Read Gate flagged issues — rewrite flagged chapters and re-run.", file=sys.stderr)
        return 2
    print(f"✅ Showrunner Table-Read Gate PASSED ({report.total_spoken_words} words / ~{report.estimated_runtime_minutes} min).")
    return 0


def cmd_compile_docx(args: argparse.Namespace) -> int:
    ep_dir = _resolve_root(args.build_root) / args.slug
    bp_path = Path(args.blueprint) if args.blueprint else (ep_dir / "director_blueprint.json")
    assert bp_path.exists(), f"Missing blueprint JSON: {bp_path}"

    bp = DirectorBlueprint.load(bp_path)
    out_docx = Path(args.out) if args.out else (Path.cwd() / "scripts" / f"{args.slug}.docx")
    res = DirectorDocxCompiler.compile_to_docx(
        bp,
        out_docx=out_docx,
        sidecar_blueprint_json=ep_dir / "director_blueprint.json",
    )
    print(f"📄 Compiled & parser-verified .docx: {json.dumps(res, indent=2)}")
    return 0


def cmd_splice_soundbites(args: argparse.Namespace) -> int:
    ep_dir = _resolve_root(args.build_root) / args.slug
    bp_path = Path(args.blueprint) if args.blueprint else (ep_dir / "director_blueprint.json")
    assert bp_path.exists(), f"Missing blueprint JSON: {bp_path}"
    sb_dir = (
        Path(args.soundbites_dir)
        if args.soundbites_dir
        else (ep_dir / "research" / "video_scrub_work" / "tier2_audio")
    )
    bp = DirectorBlueprint.load(bp_path)
    spliced = ArchivalSoundbiteSplicer.splice_blueprint_into_build_dir(bp, ep_dir, sb_dir)
    print(f"🎙️ Spliced {len(spliced)} mastered 48kHz archival soundbites into chapter narration.")
    return 0


def cmd_trigger_preflight(args: argparse.Namespace) -> int:
    docx_p = Path(args.docx).resolve()
    assert docx_p.exists(), f"Compiled .docx not found: {docx_p}"
    py_exe = str(Path.home() / ".gemini" / "venv" / "bin" / "python")
    if not Path(py_exe).exists():
        py_exe = sys.executable

    if not (Path.cwd() / "piq_engine" / "cli.py").exists():
        print(f"ℹ️ Ready for production trigger: `{py_exe} -m piq_engine.cli preflight \"{docx_p}\"`")
        return 0

    print(f"🚀 Triggering piq_engine Stage 1 + Stage 2 preflight on {docx_p.name}...")
    proc = subprocess.run([py_exe, "-m", "piq_engine.cli", "preflight", str(docx_p)], timeout=600.0)
    if proc.returncode == 0 and args.slug:
        ep_dir = _resolve_root(args.build_root) / args.slug
        bp_path = ep_dir / "director_blueprint.json"
        sb_dir = ep_dir / "research" / "video_scrub_work" / "tier2_audio"
        if bp_path.exists() and sb_dir.exists():
            bp = DirectorBlueprint.load(bp_path)
            spliced = ArchivalSoundbiteSplicer.splice_blueprint_into_build_dir(bp, ep_dir, sb_dir)
            if spliced:
                print(f"🎙️ Auto-spliced {len(spliced)} real archival soundbite WAVs post-preflight.")
    return proc.returncode


def cmd_run_pipeline(args: argparse.Namespace) -> int:
    rc = cmd_audit_blueprint(args)
    if rc != 0:
        return rc
    out_docx = Path(args.out) if args.out else (Path.cwd() / "scripts" / f"{args.slug}.docx")
    args.out = str(out_docx)
    rc = cmd_compile_docx(args)
    if rc != 0 or args.script_only:
        return rc
    args.docx = str(out_docx)
    return cmd_trigger_preflight(args)


def main() -> int:
    parser = argparse.ArgumentParser(description="PIQ Story Engine v2 CLI (Researcher + A1 Hollywood Director)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_harv = sub.add_parser("harvest", help="Run 8-connector public-record OSINT harvest")
    p_harv.add_argument("--slug", required=True)
    p_harv.add_argument("--query", required=True)
    p_harv.add_argument("--thesis", default="")
    p_harv.add_argument("--wayback-domain", default="")
    p_harv.add_argument("--build-root", default="./build_assets")

    p_scrub = sub.add_parser("scrub-videos", help="Run 3-Tier online video caption/Whisper/OCR scrubber")
    p_scrub.add_argument("--slug", required=True)
    p_scrub.add_argument("--targets", nargs="+", required=True, help="Video URLs or search queries")
    p_scrub.add_argument("--max-per-search", type=int, default=10)
    p_scrub.add_argument("--top-k", type=int, default=20)
    p_scrub.add_argument("--competitor-gap", action="store_true", default=True)
    p_scrub.add_argument("--whisper-lock", action="store_true")
    p_scrub.add_argument("--max-whisper-locks", type=int, default=8)
    p_scrub.add_argument("--auto-slice-broll", action="store_true")
    p_scrub.add_argument("--max-broll-sources", type=int, default=6)
    p_scrub.add_argument("--local-videos", nargs="*", default=[])
    p_scrub.add_argument("--build-root", default="./build_assets")

    p_spon = sub.add_parser("inject-sponsor", help="Auto-slot a 60-90s high-CPM sponsor read chapter")
    p_spon.add_argument("--slug", required=True)
    p_spon.add_argument("--brand", required=True)
    p_spon.add_argument("--headline", default="Exclusive 40% Off Annual Plan")
    p_spon.add_argument("--offer-url", required=True)
    p_spon.add_argument("--promo-code", default="PIQ")
    p_spon.add_argument("--duration-sec", type=float, default=75.0)
    p_spon.add_argument("--after-chapter", type=int, default=3)
    p_spon.add_argument("--docx", default="")
    p_spon.add_argument("--blueprint", default="")
    p_spon.add_argument("--build-root", default="./build_assets")

    p_aud = sub.add_parser("audit-blueprint", help="Run Showrunner Table-Read & High-CPM Auction Gate")
    p_aud.add_argument("--slug", required=True)
    p_aud.add_argument("--blueprint", default="")
    p_aud.add_argument("--min-words", type=int, default=2500)
    p_aud.add_argument("--max-words", type=int, default=3650)
    p_aud.add_argument("--build-root", default="./build_assets")

    p_comp = sub.add_parser("compile-docx", help="Compile piq_engine-compatible .docx screenplay")
    p_comp.add_argument("--slug", required=True)
    p_comp.add_argument("--blueprint", default="")
    p_comp.add_argument("--out", default="")
    p_comp.add_argument("--build-root", default="./build_assets")

    p_spl = sub.add_parser("splice-soundbites", help="Splice Tier 2 48kHz archival soundbites into chapter WAVs")
    p_spl.add_argument("--slug", required=True)
    p_spl.add_argument("--blueprint", default="")
    p_spl.add_argument("--soundbites-dir", default="")
    p_spl.add_argument("--build-root", default="./build_assets")

    p_trig = sub.add_parser("trigger-preflight", help="Auto-trigger piq_engine.cli preflight + soundbite splice")
    p_trig.add_argument("--docx", required=True)
    p_trig.add_argument("--slug", default="")
    p_trig.add_argument("--build-root", default="./build_assets")

    p_run = sub.add_parser("run-pipeline", help="Audit blueprint -> Compile .docx -> Trigger preflight + splice")
    p_run.add_argument("--slug", required=True)
    p_run.add_argument("--blueprint", default="")
    p_run.add_argument("--out", default="")
    p_run.add_argument("--min-words", type=int, default=2500)
    p_run.add_argument("--max-words", type=int, default=3650)
    p_run.add_argument("--script-only", action="store_true")
    p_run.add_argument("--build-root", default="./build_assets")

    args = parser.parse_args()
    if args.command == "harvest":
        return cmd_harvest(args)
    if args.command == "scrub-videos":
        return cmd_scrub_videos(args)
    if args.command == "inject-sponsor":
        return cmd_inject_sponsor(args)
    if args.command == "audit-blueprint":
        return cmd_audit_blueprint(args)
    if args.command == "compile-docx":
        return cmd_compile_docx(args)
    if args.command == "splice-soundbites":
        return cmd_splice_soundbites(args)
    if args.command == "trigger-preflight":
        return cmd_trigger_preflight(args)
    if args.command == "run-pipeline":
        return cmd_run_pipeline(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
