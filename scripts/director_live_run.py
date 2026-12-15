#!/usr/bin/env python3
"""Run the Agentic Director engine in-process (no HTTP server) against real providers.

Writes the verified publish kit (`output.mp4`, `thumbnail.jpg`, `captions_en.srt`, `metadata.json`,
`youtube_metadata.md`, `SOURCES.md`, `overview.jpg`), `production_log.json`, `budget_ledger.json`,
and `run_summary.json` into `--out-dir`.

Example (live run):
    uv run python scripts/director_live_run.py \\
      --brief "Why the U.S. House has been frozen at 435 seats since 1929" \\
      --format 16:9 --duration 180 --budget 15 --out-dir ./var/director-live-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from video_studio.agentic_director.brain import BrainError, OpenRouterDirectorBrain
from video_studio.agentic_director.engine import (
    AgenticDirectorEngine,
    DirectorRunResult,
    FactCheckerProtocol,
    TopicGateError,
)
from video_studio.agentic_director.factcheck import IndependentFactChecker
from video_studio.agentic_director.live_audio import (
    ActMusicBedProvider,
    LiveASRProvider,
    LiveTTSProvider,
    resolve_live_asr_provider,
    resolve_live_music_provider,
    resolve_live_tts_provider,
)
from video_studio.agentic_director.models import LONGFORM_MAX_S, SHORTS_MAX_S, DirectorRunSpec
from video_studio.agentic_director.motion_sandbox import ChromiumCaptureFn, MotionSandboxError
from video_studio.agentic_director.providers import (
    CommercialLicenseError,
    PremiumGenerator,
    VoicePolicyError,
)
from video_studio.agentic_director.vision_critic import OpenRouterVisionCritic
from video_studio.config import Settings
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import BudgetCapExceeded, CostBudget


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "run").lower()).strip("-")
    return (slug[:40] or "run").strip("-")


def _resolve_openrouter_key(settings: Settings) -> str:
    return (
        settings.openrouter_api_key.strip()
        or os.environ.get("VS_OPENROUTER_API_KEY", "").strip()
        or os.environ.get("OPENROUTER_API_KEY", "").strip()
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="director_live_run.py",
        description="Run the Agentic Director engine in-process against live providers and write the publish kit.",
    )
    p.add_argument("--brief", required=True, help="Video topic / creative brief")
    p.add_argument("--format", default="16:9", choices=("16:9", "9:16"), help="Video aspect format")
    p.add_argument("--duration", type=int, default=180, help="Target duration in seconds (16:9 <= 720, 9:16 <= 90)")
    p.add_argument("--budget", type=float, default=15.0, help="Hard USD budget cap across LLM + vision + media calls")
    p.add_argument("-o", "--out-dir", dest="out_dir", type=Path, default=None, help="Output directory for publish kit")
    p.add_argument(
        "--model",
        default=None,
        help="OpenRouter director model (default: VS_AGENTIC_DIRECTOR_MODEL or anthropic/claude-opus-5.5)",
    )
    p.add_argument(
        "--repair-model",
        dest="repair_model",
        default=None,
        help=(
            "OpenRouter repair/refine model after first Opus draft "
            "(default: VS_AGENTIC_DIRECTOR_REPAIR_MODEL or anthropic/claude-sonnet-5.5)"
        ),
    )
    p.add_argument(
        "--vision-model",
        dest="vision_model",
        default=None,
        help="OpenRouter vision critic model (default: VS_AGENTIC_DIRECTOR_VISION_MODEL or --model)",
    )
    p.add_argument(
        "--renderer",
        choices=("auto", "chromium", "pillow"),
        default=None,
        help="Motion renderer backend (default: VS_AGENTIC_DIRECTOR_RENDERER or auto -> chromium when installed)",
    )
    p.add_argument(
        "--provider",
        action="append",
        dest="providers",
        help="Preferred premium media provider (fal, higgsfield, gemini); repeatable",
    )
    p.add_argument(
        "--voice-model",
        dest="voice_model",
        default="fal-ai/gemini-tts:gemini-2.5-pro-tts",
        help=(
            "TTS voice model: fal-ai/gemini-tts:gemini-2.5-pro-tts (default), "
            "fish_audio:s2-pro, deepgram:aura-2-thalia-en, gemini:gemini-2.5-pro-tts"
        ),
    )
    p.add_argument("--voice", default="Charon", help="Stock synthetic voice ID (no marketplace clones)")
    p.add_argument(
        "--music",
        choices=("auto", "fal", "cc0", "off"),
        default="auto",
        help="Act music beds: auto (fal elevenlabs/music with CC0 fallback), fal, cc0, or off",
    )
    p.add_argument(
        "--max-narration-attempts",
        dest="max_narration_attempts",
        type=int,
        default=3,
        help="Bounded TTS attempts per scene when Whisper transcript-vs-script diff fails (1-5)",
    )
    p.add_argument("--style", default=None, help="Optional style frame name hint")
    p.add_argument("--max-review-passes", dest="max_review_passes", type=int, default=3)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--knowledge-cutoff", dest="knowledge_cutoff", default="2026-06-01")
    p.add_argument("--research-confirmed", dest="research_confirmed", action="store_true")
    p.add_argument(
        "--offline-fixture",
        dest="offline_fixture",
        action="store_true",
        help="Run deterministic offline fixture without external API spend",
    )
    p.add_argument("--json", dest="as_json", action="store_true", help="Print one JSON summary document on stdout")
    return p


def run_live_director(
    args: argparse.Namespace,
    *,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    audio_http_client: httpx.Client | None = None,
    research_http_client: httpx.Client | None = None,
    media_provider: PremiumGenerator | None = None,
    tts_provider: LiveTTSProvider | None = None,
    asr_provider: LiveASRProvider | None = None,
    music_provider: ActMusicBedProvider | None = None,
    fact_checker: FactCheckerProtocol | None = None,
    chromium_capture_fn: ChromiumCaptureFn | None = None,
) -> DirectorRunResult:
    """Execute one in-process Agentic Director run and write publish kit + production log to disk."""
    if args.format == "9:16" and args.duration > SHORTS_MAX_S:
        raise ValueError(f"9:16 duration must be <= {SHORTS_MAX_S}s (got {args.duration}s)")
    if args.format == "16:9" and args.duration > LONGFORM_MAX_S:
        raise ValueError(f"16:9 duration must be <= {LONGFORM_MAX_S}s (got {args.duration}s)")
    if args.budget <= 0:
        raise ValueError("--budget must be > 0")

    cfg = settings or Settings()
    if args.renderer is not None:
        cfg = cfg.model_copy(update={"agentic_director_renderer": args.renderer})

    api_key = _resolve_openrouter_key(cfg)
    if not args.offline_fixture and not api_key:
        raise BrainError(
            "OpenRouter API key required for live runs (set VS_OPENROUTER_API_KEY or OPENROUTER_API_KEY, "
            "or pass --offline-fixture for a zero-spend dry run)."
        )

    out_dir: Path = args.out_dir or (
        Path("var") / "director_live_runs" / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{_slugify(args.brief)}"
    )
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    chosen_model = (args.model or cfg.agentic_director_model or "anthropic/claude-opus-5.5").strip()
    chosen_repair_model = (
        getattr(args, "repair_model", None) or cfg.agentic_director_repair_model or "anthropic/claude-sonnet-5.5"
    ).strip()
    chosen_vision = (args.vision_model or cfg.agentic_director_vision_model or chosen_model).strip()
    style_profile = {"name": args.style} if args.style else {}

    spec = DirectorRunSpec(
        brief=args.brief,
        format=args.format,
        target_duration_s=int(args.duration),
        style_profile=style_profile,
        budget_usd=float(args.budget),
        model=chosen_model,
        repair_model=chosen_repair_model,
        vision_model=chosen_vision,
        provider_preferences=list(args.providers) if args.providers else ["fal", "higgsfield", "gemini"],
        voice_model=args.voice_model,
        voice_id=args.voice,
        music_mode=args.music,
        max_narration_attempts=max(1, min(5, int(args.max_narration_attempts))),
        knowledge_cutoff=args.knowledge_cutoff,
        max_review_passes=max(1, min(5, int(args.max_review_passes))),
        fps=int(args.fps),
        offline_fixture=bool(args.offline_fixture),
    )

    budget_ledger = CostBudget(
        max_usd=float(args.budget),
        provider="director",
        model=chosen_model,
        ledger_path=out_dir / "budget_ledger.json",
    )

    brain = None
    critic = None
    resolved_fact_checker = fact_checker
    resolved_tts = tts_provider
    resolved_asr = asr_provider
    resolved_music = music_provider
    if not spec.offline_fixture:
        brain = OpenRouterDirectorBrain(
            api_key,
            model_name=chosen_model,
            repair_model=chosen_repair_model,
            http_client=http_client,
        )
        critic = OpenRouterVisionCritic(
            api_key,
            model=chosen_vision,
            http_client=http_client,
        )
        if resolved_fact_checker is None:
            resolved_fact_checker = IndependentFactChecker(
                api_key=api_key,
                model=chosen_model,
                http_client=http_client,
                research_http_client=research_http_client,
                cache_dir=out_dir / "research_cache",
            )
        if resolved_tts is None:
            resolved_tts = resolve_live_tts_provider(
                cfg,
                voice_model=spec.voice_model,
                voice_id=spec.voice_id,
                http_client=audio_http_client,
                offline_fixture=False,
            )
        if resolved_asr is None:
            resolved_asr = resolve_live_asr_provider(
                cfg,
                http_client=audio_http_client,
                offline_fixture=False,
            )
        if resolved_music is None:
            resolved_music = resolve_live_music_provider(
                cfg,
                music_mode=spec.music_mode,
                http_client=audio_http_client,
                offline_fixture=False,
            )

    engine = AgenticDirectorEngine(
        settings=cfg,
        brain=brain,
        fact_checker=resolved_fact_checker,
        media_provider=media_provider,
        vision_critic=critic,
        chromium_capture_fn=chromium_capture_fn,
        tts_provider=resolved_tts,
        asr_provider=resolved_asr,
        music_provider=resolved_music,
    )

    events: list[dict[str, Any]] = []

    def _on_event(event_type: str, stage: str | None, payload: dict[str, Any]) -> None:
        events.append({"event_type": event_type, "stage": stage, "payload": payload})
        if not args.as_json:
            sys.stderr.write(f"[director] {event_type} ({stage or '-'})\n")

    result = engine.run(
        spec,
        output_dir=out_dir,
        budget=budget_ledger,
        emit_event=_on_event,
        research_confirmed=bool(args.research_confirmed),
    )
    plog = result.production_log
    summary = {
        "run_id": result.run_id,
        "status": result.status,
        "stage": result.stage,
        "model": chosen_model,
        "repair_model": chosen_repair_model,
        "vision_model": chosen_vision,
        "max_repairs_per_scene": spec.max_repairs_per_scene,
        "format": spec.format,
        "target_duration_s": spec.target_duration_s,
        "finished_duration_s": plog.get("finished_duration_s"),
        "budget_usd": spec.budget_usd,
        "spent_usd": result.spent_usd,
        "cost_per_finished_minute_usd": plog.get("cost_per_finished_minute_usd"),
        "cost_by_step": plog.get("cost_by_step", {}),
        "pacing_summary": plog.get("pacing_summary", {}),
        "output_dir": result.output_dir,
        "artifact_manifest": result.artifact_manifest,
        "events_count": len(events),
    }
    (out_dir / "run_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return result


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    audio_http_client: httpx.Client | None = None,
    research_http_client: httpx.Client | None = None,
    media_provider: PremiumGenerator | None = None,
    tts_provider: LiveTTSProvider | None = None,
    asr_provider: LiveASRProvider | None = None,
    music_provider: ActMusicBedProvider | None = None,
    fact_checker: FactCheckerProtocol | None = None,
    chromium_capture_fn: ChromiumCaptureFn | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_live_director(
            args,
            settings=settings,
            http_client=http_client,
            audio_http_client=audio_http_client,
            research_http_client=research_http_client,
            media_provider=media_provider,
            tts_provider=tts_provider,
            asr_provider=asr_provider,
            music_provider=music_provider,
            fact_checker=fact_checker,
            chromium_capture_fn=chromium_capture_fn,
        )
    except (
        BrainError,
        TopicGateError,
        MotionSandboxError,
        VoicePolicyError,
        CommercialLicenseError,
        BudgetCapExceeded,
        ProviderError,
        ValueError,
    ) as exc:
        err_doc = {"error": str(exc), "type": type(exc).__name__}
        if args.as_json:
            sys.stderr.write(json.dumps(err_doc) + "\n")
        else:
            sys.stderr.write(f"Error ({type(exc).__name__}): {exc}\n")
        return 1

    payload = {
        "run_id": result.run_id,
        "status": result.status,
        "stage": result.stage,
        "spent_usd": result.spent_usd,
        "finished_duration_s": result.production_log.get("finished_duration_s"),
        "cost_per_finished_minute_usd": result.production_log.get("cost_per_finished_minute_usd"),
        "cost_by_step": result.production_log.get("cost_by_step", {}),
        "pacing_summary": result.production_log.get("pacing_summary", {}),
        "output_dir": result.output_dir,
        "artifact_manifest": result.artifact_manifest,
        "not_verified": result.production_log.get("not_verified", []),
    }
    if args.as_json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(f"Run {result.run_id} finished -> {result.status}\n")
        sys.stdout.write(f"Output dir: {result.output_dir}\n")
        sys.stdout.write(f"Spent: ${result.spent_usd:.4f} / ${args.budget:.2f}\n")
        for name, path in sorted(result.artifact_manifest.items()):
            sys.stdout.write(f"  - {name}: {path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
