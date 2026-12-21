"""
Non-Interactive Autonomous CLI for PIQ DaVinci Resolve 21.1+ Editing Subagent (v2)
Zero `input()` prompts — auto-adjusts and keeps working, logging receipts to JSON.

Commands:
  plan        -> Builds EditDecisionPlan + runs AutonomousSelfHealer + writes mid-roll slots
  stage       -> Synthesizes 3-Act score + sidechain-ducked A2 stem + 30fps CSS ProRes 4444 + FCPXML 1.10
  assemble    -> Populates Resolve 21.1+ multi-track timeline + AddTransition + live still QA (optional --render)
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from . import verify_gate_compliance
from .autonomous_healer import AutonomousSelfHealer
from .cpm_retention_planner import (
    CPMRetentionPlanner,
    EditDecisionPlan,
    MidRollSlot,
    ResolveTransformSpec,
    TrackClipPlacement,
)
from .fcpxml_exporter import export_fcpxml_1_10
from .overlay_choreographer import OverlayChoreographer, TactileSoundDesigner
from .resolve_timeline_director import ResolveTimelineDirector


def _load_plan_from_json(plan_path: Path) -> EditDecisionPlan:
    raw = json.loads(plan_path.read_text(encoding="utf-8"))
    placements = []
    for p in raw["placements"]:
        tf = ResolveTransformSpec(**p["transform"]) if p.get("transform") else None
        placements.append(TrackClipPlacement(**{**p, "transform": tf}))
    slots = [MidRollSlot(**s) for s in raw.get("midroll_slots", [])]
    return EditDecisionPlan(
        project_name=raw["project_name"],
        episode_stem=raw["episode_stem"],
        fps=raw["fps"],
        resolution=raw["resolution"],
        total_duration_sec=raw["total_duration_sec"],
        total_frames=raw["total_frames"],
        midroll_eligible=raw["midroll_eligible"],
        cpm_diagnostics=raw["cpm_diagnostics"],
        placements=placements,
        midroll_slots=slots,
        retention_markers=raw.get("retention_markers", []),
    )


def cmd_plan(args: argparse.Namespace) -> int:
    build_dir = Path(args.build_dir).resolve()
    audio_mf = build_dir / "audio" / "audio_manifest.json"
    broll_mf = build_dir / "broll_manifest.json"
    assert audio_mf.exists(), f"Missing Stage 1 audio_manifest.json: {audio_mf}"
    assert broll_mf.exists(), f"Missing Stage 2 broll_manifest.json: {broll_mf}"

    srt_candidates = list(build_dir.glob("*.srt"))
    srt_path = srt_candidates[0] if srt_candidates else None

    out_dir = build_dir / "resolve_edit"
    out_dir.mkdir(parents=True, exist_ok=True)

    planner = CPMRetentionPlanner(fps=30)
    plan = planner.build_plan(
        episode_stem=build_dir.name,
        audio_manifest=json.loads(audio_mf.read_text(encoding="utf-8")),
        broll_manifest=json.loads(broll_mf.read_text(encoding="utf-8")),
        srt_path=srt_path,
        graphics_dir=out_dir / "graphics_prores4444",
        sfx_dir=out_dir / "sfx_48k",
    )

    # Run Zero-Halt Autonomous Self-Healer ("auto adjust and keep working")
    receipts_file = out_dir / "autonomous_qa_receipts.json"
    healer = AutonomousSelfHealer(fps=30)
    receipts = healer.heal_plan(plan, receipts_out=receipts_file)

    plan_file = out_dir / "edit_decision_plan.json"
    plan.to_json(plan_file)

    midroll_file = out_dir / "youtube_studio_midroll_timecodes.json"
    midroll_file.write_text(
        json.dumps(
            {
                "episode_stem": plan.episode_stem,
                "total_duration_sec": plan.total_duration_sec,
                "midroll_eligible_8min": plan.midroll_eligible,
                "cpm_diagnostics": plan.cpm_diagnostics,
                "youtube_studio_manual_slots": [dataclasses.asdict(s) for s in plan.midroll_slots],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"✅ Edit Decision Plan written: {plan_file}")
    print(f"🛠️ Autonomous Self-Healer applied {len(receipts)} silent fixes -> {receipts_file}")
    print(f"📊 CPM Diagnostics: {json.dumps(plan.cpm_diagnostics, indent=2)}")
    return 0


def cmd_stage(args: argparse.Namespace) -> int:
    build_dir = Path(args.build_dir).resolve()
    out_dir = build_dir / "resolve_edit"
    plan_file = out_dir / "edit_decision_plan.json"
    assert plan_file.exists(), f"Run 'plan' first. Missing {plan_file}"

    plan = _load_plan_from_json(plan_file)
    master_vo = build_dir / "master_episode_narration_48k.wav"

    sfx_outputs = TactileSoundDesigner.generate_sfx_pack(
        out_dir / "sfx_48k",
        episode_duration_sec=plan.total_duration_sec,
        midroll_seconds=[s.timeline_sec for s in plan.midroll_slots],
        master_dialogue_wav=master_vo if master_vo.exists() else None,
    )
    print(f"🔊 Generated {len(sfx_outputs)} 48kHz stereo SFX + sidechain-ducked 3-Act score stems.")

    if not args.skip_overlays:
        tpl_dir = Path(args.templates_dir).resolve() if args.templates_dir else (Path.cwd() / "piq_engine" / "templates")
        assert tpl_dir.exists(), f"Templates directory not found: {tpl_dir}"
        choreo = OverlayChoreographer(tpl_dir, smooth_30fps_transitions=not args.fast_static_overlays)
        rendered_movs = choreo.render_all_overlays(plan, force=args.force)
        print(f"🎨 Rendered {len(rendered_movs)} 30fps CSS-eased ProRes 4444 overlays on V3.")

    fcpxml_path = export_fcpxml_1_10(plan, out_dir / "episode_master_multitrack.fcpxml")
    print(f"🎬 Exported offline-importable FCPXML 1.10 timeline: {fcpxml_path}")
    return 0


def cmd_assemble(args: argparse.Namespace) -> int:
    build_dir = Path(args.build_dir).resolve()
    out_dir = build_dir / "resolve_edit"
    plan_file = out_dir / "edit_decision_plan.json"
    assert plan_file.exists(), f"Run 'plan' first. Missing {plan_file}"

    plan = _load_plan_from_json(plan_file)
    srt_candidates = list(build_dir.glob("*.srt"))
    srt_path = srt_candidates[0] if srt_candidates else None

    director = ResolveTimelineDirector()
    director.connect(launch_headless_if_closed=args.headless)
    summary = director.assemble_timeline(
        plan=plan,
        srt_path=srt_path,
        fairlight_preset_name=args.fairlight_preset,
        still_qa_dir=out_dir / "live_resolve_qa_stills",
    )
    print(f"🎞️ DaVinci Resolve 21.1+ Assembly Result:\n{json.dumps(summary, indent=2)}")

    if summary.get("connected") and args.render:
        out_mp4 = Path(args.output_mp4).resolve() if args.output_mp4 else (Path.cwd() / "exports" / f"{plan.episode_stem}_CPM_Master_1080p.mp4")
        rendered = director.render_master_mp4(out_mp4, fps=plan.fps)
        print(f"🎉 Master MP4 rendered & audited: {rendered}")
    return 0


def main() -> int:
    verify_gate_compliance()
    parser = argparse.ArgumentParser(description="PIQ DaVinci Resolve 21.1+ Autonomous Editing Subagent CLI (v2)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Generate EditDecisionPlan + run AutonomousSelfHealer")
    p_plan.add_argument("--build-dir", required=True, help="Path to ./build_assets/<script_stem>")
    p_plan.add_argument("--script", required=False, help="Optional path to source .docx")

    p_stage = sub.add_parser("stage", help="Render 30fps CSS ProRes 4444 overlays, sidechain-ducked score, and FCPXML 1.10")
    p_stage.add_argument("--build-dir", required=True, help="Path to ./build_assets/<script_stem>")
    p_stage.add_argument("--templates-dir", required=False, help="Override path to piq_engine/templates")
    p_stage.add_argument("--skip-overlays", action="store_true", help="Skip Chromium ProRes rendering")
    p_stage.add_argument("--fast-static-overlays", action="store_true", help="Disable 30fps cubic-bezier entrance/exit capture")
    p_stage.add_argument("--force", action="store_true", help="Re-render existing overlay .mov files")

    p_asm = sub.add_parser("assemble", help="Populate Resolve 21.1+ timeline + AddTransition + live still QA")
    p_asm.add_argument("--build-dir", required=True, help="Path to ./build_assets/<script_stem>")
    p_asm.add_argument("--headless", action="store_true", help="Auto-launch DaVinci Resolve with -nogui if closed")
    p_asm.add_argument("--fairlight-preset", default=None, help="Optional Fairlight preset name")
    p_asm.add_argument("--render", action="store_true", help="Queue Deliver render and run PostAuditGate")
    p_asm.add_argument("--output-mp4", default=None, help="Custom output MP4 path")

    args = parser.parse_args()
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "stage":
        return cmd_stage(args)
    if args.command == "assemble":
        return cmd_assemble(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
