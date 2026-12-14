"""`video-studio director run | list | status | log | approve | download`: Agentic Director CLI.

Calls the real HTTP API (`/v1/director/runs`) via `Client`, supports `--json` (one JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with semantic non-zero codes on error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

FORMATS: tuple[str, ...] = ("16:9", "9:16")
MUSIC_MODES: tuple[str, ...] = ("auto", "fal", "cc0", "off")
DECISIONS: tuple[str, ...] = ("approve", "reject", "revise")
LOG_SECTIONS: tuple[str, ...] = (
    "all",
    "topic_gate",
    "factcheck",
    "critiques",
    "costs",
    "audio",
    "publish",
    "not_verified",
)


def _emit_run(run: dict[str, Any], args: argparse.Namespace, *, title: str | None = None) -> None:
    from rich.table import Table

    from video_studio import cli, cli_output

    def _human() -> None:
        t = Table(title=title or f"Director Run {run['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("id", str(run["id"]))
        t.add_row("status", str(run["status"]))
        t.add_row("stage", str(run.get("stage") or "—"))
        t.add_row("format", f"{run['format']} ({run['target_duration_s']}s)")
        t.add_row("model", str(run.get("model") or "—"))
        t.add_row("budget", f"${float(run.get('spent_usd', 0.0)):.4f} / ${float(run.get('budget_usd', 0.0)):.2f}")
        t.add_row("tasks", str(len(run.get("task_list") or [])))
        t.add_row("artifacts", ", ".join(sorted((run.get("artifact_manifest") or {}).keys())) or "—")
        if run.get("error"):
            t.add_row("error", str(run["error"]))
        cli._console().print(t)

    cli_output.emit(run, _human, args=args, quiet_value=str(run["id"]))


def _confirm_decision(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _run(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    body: dict[str, Any] = {
        "brief": args.brief,
        "format": args.format,
        "duration_s": args.duration,
        "voice_model": args.voice_model,
        "voice_id": args.voice,
        "music_mode": args.music,
        "max_review_passes": args.max_review_passes,
        "research_confirmed": bool(args.research_confirmed),
        "allow_colab": bool(args.allow_colab),
        "offline_fixture": bool(args.offline_fixture),
    }
    if args.channel:
        body["channel_id"] = args.channel
    if args.style:
        body["style"] = args.style
    if args.budget is not None:
        body["budget_usd"] = args.budget
    if args.model:
        body["model"] = args.model
    if args.provider:
        body["providers"] = list(args.provider)

    try:
        data = cli._client().director_run_create(body)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    _emit_run(data, args, title=f"Agentic Director Run {data['id']}")
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().director_runs(status=args.status, limit=args.limit)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit_table(
        rows,
        ("id", "format", "status", "stage", "spent", "brief"),
        lambda r: (
            str(r["id"]),
            str(r["format"]),
            str(r["status"]),
            str(r.get("stage") or "—"),
            f"${float(r.get('spent_usd', 0.0)):.3f}",
            str(r["brief"])[:48],
        ),
        id_key="id",
        args=args,
    )
    return 0


def _status(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        client = cli._client()
        run = client.director_run_status(args.run_id)
        if args.events:
            events = client.director_run_events(args.run_id, after=args.after)
            payload = {"run": run, "events": events}
            if cli_output.is_machine_output(args):
                cli_output.emit_json(payload)
                return 0
            _emit_run(run, args)
            for ev in events:
                cli._console().print(f"  [dim]#{ev['id']}[/dim] {ev['event_type']} ({ev.get('stage') or '-'})")
            return 0
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    _emit_run(run, args)
    return 0


def _log(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        full_log = cli._client().director_run_log(args.run_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    section = args.section
    if section == "all":
        data: Any = full_log
    elif section == "critiques":
        data = {
            "run_id": full_log.get("run_id"),
            "vision_passes": full_log.get("vision_passes") or [],
            "whole_video_review": full_log.get("whole_video_review"),
        }
    elif section == "costs":
        data = {
            "run_id": full_log.get("run_id"),
            "total_cost_usd": full_log.get("total_cost_usd", 0.0),
            "cost_log": full_log.get("cost_log") or [],
        }
    elif section == "audio":
        data = {"run_id": full_log.get("run_id"), "audio_qc": full_log.get("audio_qc")}
    elif section == "publish":
        data = {"run_id": full_log.get("run_id"), "publish_kit": full_log.get("publish_kit")}
    else:
        data = {"run_id": full_log.get("run_id"), section: full_log.get(section)}

    if cli_output.is_machine_output(args):
        cli_output.emit_json(data)
        return 0

    import json

    cli._console().print_json(json.dumps(data, default=str))
    return 0


def _approve(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_decision(f"Record '{args.decision}' decision for director run {args.run_id}?", args):
        return cli_output.EXIT_INTERRUPTED
    try:
        data = cli._client().director_run_approve(
            args.run_id,
            decision=args.decision,
            note=args.note,
            revision_instructions=args.instructions,
        )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    _emit_run(data, args, title=f"Director Run {data['id']} ({data['status']})")
    return 0


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        out_path = cli._client().director_run_download(args.run_id, args.filename, Path(args.output))
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    payload = {
        "run_id": args.run_id,
        "filename": args.filename,
        "path": str(out_path),
        "bytes": out_path.stat().st_size,
    }
    cli_output.emit(payload, lambda: cli._console().print(f"Saved {out_path} ({payload['bytes']} bytes)"), args=args)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub, "director", help="Agentic Director: open loop production, vision critiques, cost log, approval"
    )

    p = g.add_parser("run", help="Start an Agentic Director production run")
    p.add_argument("brief", help="Video topic/creative brief")
    p.add_argument("--format", default="16:9", choices=FORMATS, help="Aspect format: 16:9 (long-form) or 9:16 (shorts)")
    p.add_argument(
        "--duration", type=int, default=300, help="Target duration in seconds (16:9 up to 720s, 9:16 up to 90s)"
    )
    p.add_argument("--channel", help="Optional channel profile UUID")
    p.add_argument("--style", help="Visual style frame name")
    p.add_argument("--budget", type=float, help="USD budget cap for this run")
    p.add_argument("--model", help="Override frontier director model (default anthropic/claude-opus-5.5)")
    p.add_argument(
        "--provider", action="append", help="Preferred media provider (fal, higgsfield, gemini, colab); repeatable"
    )
    p.add_argument("--voice-model", dest="voice_model", default="fal-ai/gemini-tts:gemini-2.5-pro-tts")
    p.add_argument("--voice", default="Charon", help="Stock synthetic voice id (no marketplace clones)")
    p.add_argument(
        "--music",
        default="auto",
        choices=MUSIC_MODES,
        help="Act music bed mode: auto (fal elevenlabs/music with CC0 fallback), fal, cc0, or off",
    )
    p.add_argument("--max-review-passes", dest="max_review_passes", type=int, default=3)
    p.add_argument("--research-confirmed", dest="research_confirmed", action="store_true")
    p.add_argument("--allow-colab", dest="allow_colab", action="store_true", help="Owner-only Colab GPU backend")
    p.add_argument(
        "--offline-fixture", dest="offline_fixture", action="store_true", help="Run deterministic offline fixture"
    )
    p.set_defaults(func=_run)

    p = g.add_parser("list", help="List Agentic Director runs")
    p.add_argument("--status", help="Filter by status (e.g. awaiting_approval, approved, failed)")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=_list)

    p = g.add_parser("status", help="Inspect one Agentic Director run (and optionally live events)")
    p.add_argument("run_id")
    p.add_argument("--events", action="store_true", help="Include live events stream")
    p.add_argument("--after", type=int, default=0, help="Return events after this event id")
    p.set_defaults(func=_status)

    p = g.add_parser(
        "log", help="Inspect the full production log (factcheck, vision critiques, costs, audio, not_verified)"
    )
    p.add_argument("run_id")
    p.add_argument("--section", default="all", choices=LOG_SECTIONS)
    p.set_defaults(func=_log)

    p = g.add_parser("approve", help="Approve, reject, or request revision on a run awaiting approval")
    p.add_argument("run_id")
    p.add_argument("--decision", default="approve", choices=DECISIONS)
    p.add_argument("--note", default="", help="Approval or rejection note")
    p.add_argument("--instructions", help="Revision instructions when --decision revise")
    p.add_argument("--yes", "-y", action="store_true", help="Confirm without prompting")
    p.set_defaults(func=_approve)

    p = g.add_parser(
        "download", help="Download a publish-kit artifact (output.mp4, thumbnail.jpg, captions_en.srt, SOURCES.md)"
    )
    p.add_argument("run_id")
    p.add_argument("filename")
    p.add_argument("-o", "--output", required=True, help="Destination file path")
    p.set_defaults(func=_download)
