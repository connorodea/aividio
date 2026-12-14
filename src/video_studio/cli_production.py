"""Command line entry points for the local production planning workflow."""

import argparse
import sys
from pathlib import Path

from video_studio.cli import subcommands


def configure_plan(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("brief", type=Path, help="Episode brief with cited fact cards (JSON)")
    parser.add_argument("observations", type=Path, help="Captured search and reference observations (JSON)")
    parser.add_argument("run_dir", type=Path, help="Directory for the checkpoint and editable outputs")
    parser.add_argument(
        "--provider", choices=("openrouter", "ollama"), help="Default: OpenRouter, or Ollama with a model digest"
    )
    parser.add_argument("--model", help="OpenRouter model ID or installed Ollama name and tag")
    parser.add_argument(
        "--max-usd", type=float, default=1.0, help="Stop before the next agent call at this recorded spend"
    )
    parser.add_argument("--model-digest", help="Full SHA-256 digest of the installed model")
    parser.add_argument("--endpoint", help="Local Ollama HTTP endpoint")
    parser.add_argument(
        "--retry-stage",
        choices=("research", "keywords", "script", "storyboard", "image_prompts"),
        help="Retry an interrupted or failed role",
    )
    parser.add_argument("--feedback", default="", help="Editorial guidance for the retried role")


def configure_capture(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("output", type=Path, help="New path for the observation snapshot (JSON)")
    parser.add_argument("--seed", action="append", required=True, help="YouTube search phrase (repeatable)")
    parser.add_argument("--youtube-id", help="Include public listing metadata for a reference video")
    parser.add_argument("--local-film", type=Path, help="Measure cuts in a local reference video")


def _run(args: argparse.Namespace) -> int:
    import httpx
    from pydantic import ValidationError

    from video_studio.providers.base import ProviderError

    if args.production_cmd == "plan":
        from video_studio.production.planner import run
    elif args.production_cmd == "costs":
        from video_studio.production.costs import run
    else:
        from video_studio.production.capture import run

    try:
        return run(args)
    except ValidationError as exc:
        issues = exc.errors(include_input=False, include_url=False)
        error = ", ".join(f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}" for issue in issues[:3])
    except (ValueError, OSError, httpx.HTTPError, ProviderError) as exc:
        error = str(exc)
    print(f"production {args.production_cmd}: {error}", file=sys.stderr)
    return 1


def _styles(args: argparse.Namespace) -> int:
    import json

    from video_studio.production.styles import catalog

    print(json.dumps(catalog(), indent=2, ensure_ascii=False))
    return 0


def _run_motion_cuts(args: argparse.Namespace) -> int:
    from video_studio.production.motion import _run as run_motion

    return run_motion(args)


def _run_import_mpt(args: argparse.Namespace) -> int:
    from video_studio.production.moneyprinter import _run as run_mpt

    return run_mpt(args)


def _run_stages(args: argparse.Namespace) -> int:
    import json

    from video_studio.config import get_settings
    from video_studio.stage_runner import (
        StageApprovalError,
        StageCheckpointError,
        StageContext,
        StageExecutionError,
        StageRunner,
    )

    settings = get_settings()
    runner = StageRunner.for_settings(settings)
    ctx = StageContext(
        job_id=args.job_id,
        work_dir=args.work_dir,
        topic=args.topic or "",
        upload_approved=bool(args.upload_approved),
    )
    try:
        if args.stage:
            summary = runner.run_stage(args.stage, ctx, restore_first=bool(args.resume))
        else:
            summary = runner.run_plan(
                args.job_type,
                ctx,
                start_from=args.start_from,
                resume=bool(args.resume),
            )
    except (StageApprovalError, StageCheckpointError, StageExecutionError, ValueError, OSError) as exc:
        print(f"production stages: {exc}", file=sys.stderr)
        return 1
    payload = {
        "job_id": summary.job_id,
        "job_type": summary.job_type,
        "executed_stages": list(summary.executed_stages),
        "skipped_stages": list(summary.skipped_stages),
        "completed_stages": list(summary.completed_stages),
        "durations_s": summary.durations_s,
        "checkpoint_path": str(summary.checkpoint_path),
    }
    print(json.dumps(payload, indent=2))
    return 0


def _run_analyze_audio(args: argparse.Namespace) -> int:
    import json

    from video_studio.audio_analysis import analyze_audio_export
    from video_studio.config import get_settings
    from video_studio.path_guard import PathGuardError
    from video_studio.providers.base import ProviderError

    try:
        result = analyze_audio_export(
            args.audio_path,
            output_dir=args.output_dir,
            silence_threshold_db=args.silence_threshold_db,
            min_silence_duration_s=args.min_silence_s,
            settings=get_settings(),
        )
    except (PathGuardError, ProviderError, FileNotFoundError, RuntimeError, ValueError, OSError) as exc:
        print(f"production analyze-audio: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result.to_dict(), indent=2))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    group = subcommands(sub, "production", help="Plan a video sequence with AI production agents")
    motion = group.add_parser("motion-cuts", help="Apply Claude Motion cue windows between scenes")
    motion.add_argument("timeline", type=Path, help="Existing Studio timeline JSON")
    motion.add_argument("cues", type=Path, help="Claude Motion timing JSON in seconds")
    motion.add_argument("output", type=Path, help="New Studio timeline JSON in the same asset workspace")
    motion.add_argument("--window", metavar=("STYLE", "START_CUE", "END_CUE"), nargs=3, action="append", required=True)
    motion.set_defaults(func=_run_motion_cuts)
    mpt = group.add_parser("import-mpt", help="Import a MoneyPrinterTurbo picture, narration and timed subtitles")
    mpt.add_argument("task_dir", type=Path, help="MoneyPrinterTurbo task folder")
    mpt.add_argument("output_dir", type=Path, help="New folder for the editable Studio project")
    mpt.add_argument("--variant", type=int, default=1, help="Combined video number, starting at 1")
    mpt.add_argument("--render", action="store_true", help="Render and verify the imported timeline as output.mp4")
    mpt.set_defaults(func=_run_import_mpt)
    stages = group.add_parser("stages", help="Run or resume checkpointed production stages locally")
    stages.add_argument("work_dir", type=Path, help="Job directory holding stage_checkpoint.json and stage artifacts")
    stages.add_argument("--job-id", default="local-stage-job", help="Job identifier bound to the checkpoint")
    stages.add_argument("--topic", default="", help="Topic for script generation")
    stages.add_argument(
        "--job-type",
        default="script_only",
        choices=(
            "full_pipeline",
            "script_only",
            "tts_only",
            "video_only",
            "thumbnail_only",
            "upload_only",
            "clip_from_source",
        ),
        help="Stage plan to run",
    )
    stages.add_argument("--stage", help="Execute one named stage instead of a full plan")
    stages.add_argument("--start-from", help="Start a plan from this named stage")
    stages.add_argument("--resume", action="store_true", help="Resume from saved stage_checkpoint.json")
    stages.add_argument("--upload-approved", action="store_true", help="Explicitly approve release/upload stages")
    stages.set_defaults(func=_run_stages)
    analyze = group.add_parser("analyze-audio", help="Transcribe and analyze an audio file into reviewable JSON plans")
    analyze.add_argument("audio_path", type=Path, help="Path to the input narration audio file")
    analyze.add_argument(
        "--output-dir",
        type=Path,
        help="Directory to write transcript.json, visual_plan.json, and analysis_summary.json",
    )
    analyze.add_argument("--silence-threshold-db", type=float, default=-40.0, help="Silence threshold in dBFS")
    analyze.add_argument("--min-silence-s", type=float, default=0.5, help="Minimum silence gap duration in seconds")
    analyze.set_defaults(func=_run_analyze_audio)
    plan = group.add_parser("plan", help="Research, write and storyboard a sequence with one image style")
    configure_plan(plan)
    plan.set_defaults(func=_run)
    costs = group.add_parser("costs", help="Show actual agent charges for one episode, including retries")
    costs.add_argument("run_dirs", type=Path, nargs="+", help="One or more run directories for the same episode")
    costs.add_argument("--json", action="store_true", help="Print machine-readable receipts")
    costs.set_defaults(func=_run)
    capture = group.add_parser("capture", help="Collect search suggestions and reference observations")
    configure_capture(capture)
    capture.set_defaults(func=_run)
    group.add_parser("styles", help="List image style IDs and their prompt recipes").set_defaults(func=_styles)
