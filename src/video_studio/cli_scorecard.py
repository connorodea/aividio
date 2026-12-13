"""`video-studio scorecard show | run | verdict`: the quality scorecard and publish gate of a finished job (VS-15-007).

A scorecard measures the video against its template's reference profile (pace, cuts per minute, words per minute,
chapters, resolution), the director's script rubric, claim check and final QA, the numeric checks and the technical
checks. A video that misses the bar is `needs_review` and cannot be published. A person can reject it, which
closes the gate; nothing here uploads or publishes.
"""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import contextmanager

VERDICTS = {"accept": "accepted", "reject": "rejected", "pending": "pending"}


@contextmanager
def _quiet_http(enabled: bool):
    """Keep httpx INFO logs off stdout/stderr when emitting machine-readable JSON."""
    http_logger = logging.getLogger("httpx")
    previous = http_logger.level
    if enabled:
        http_logger.setLevel(max(http_logger.getEffectiveLevel(), logging.WARNING))
    try:
        yield
    finally:
        http_logger.setLevel(previous)


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _mark(ok: bool | None) -> str:
    if ok is None:
        return "-"
    return "pass" if ok else "FAIL"


def _render(card: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    status = card.get("status", "?")
    console.print(f"scorecard for job {card.get('job_id', '?')}: [bold]{status.upper()}[/]")
    gate = card.get("publish_gate") or {}
    if gate:
        console.print(f"publish gate: {'open' if gate.get('open') else 'closed: ' + str(gate.get('reason'))}")
    measured = card.get("measured") or {}
    if card.get("pacing"):
        table = Table(title="Pacing against the reference profile", show_header=True)
        for col in ("check", "result", "measured", "band", "reference"):
            table.add_column(col)
        for check in card["pacing"]:
            band = check.get("band")
            table.add_row(
                check["name"],
                _mark(check.get("passed")),
                str(check.get("measured")),
                str(band) if band is not None else "-",
                str(check.get("reference")),
            )
        console.print(table)
    elif measured:
        console.print("pacing: not compared (no reference profile for this template)")
    for label in ("rubric", "claims", "final_qa"):
        part = card.get(label) or {}
        if part.get("applicable"):
            console.print(f"{label}: {_mark(part.get('passed'))}")
        else:
            console.print(f"{label}: not applicable (no director record for this job)")
    numeric = card.get("numeric") or {}
    console.print(f"numeric checks: {_mark(numeric.get('passed'))}")
    for check in numeric.get("checks") or []:
        console.print(f"  {_mark(check.get('passed'))}  {check.get('name')}: {check.get('detail')}")
    technical = card.get("technical") or {}
    console.print(f"technical checks: {_mark(technical.get('passed'))}")
    for problem in technical.get("problems") or []:
        console.print(f"  FAIL  {problem}")
    for defect in card.get("defects") or []:
        console.print(f"defect: {defect}")
    verdict = card.get("human_verdict") or {}
    console.print(
        f"human verdict: {verdict.get('verdict', 'pending')}" + (f" ({verdict['note']})" if verdict.get("note") else "")
    )


def _show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            card = cli._client().scorecard(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(card)
        return 0
    _render(card)
    return 0


def _run(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            card = cli._client().run_scorecard(args.job_id, args.reference)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(card)
    else:
        _render(card)
    if args.strict and card.get("status") != "pass":
        return 1
    return 0


def _verdict(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    verdict = VERDICTS[args.verdict]
    if not args.yes and not as_json and sys.stdin.isatty():
        answer = input(f"Record '{verdict}' for job {args.job_id}? [y/N]: ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("aborted", file=sys.stderr)
            return 1
    with _quiet_http(as_json):
        try:
            card = cli._client().scorecard_verdict(args.job_id, verdict, args.note or "")
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(card)
        return 0
    gate = card.get("publish_gate") or {}
    cli._console().print(
        f"recorded [bold]{verdict}[/] for job {args.job_id}; publish gate {'open' if gate.get('open') else 'closed'}"
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "scorecard", help="Quality scorecard and publish gate for a finished job: show, run, verdict")

    p = g.add_parser("show", help="Show a job's saved scorecard and whether publishing is open")
    p.add_argument("job_id", help="finished job UUID")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_show)

    p = g.add_parser("run", help="Score a finished job against its template's reference profile")
    p.add_argument("job_id", help="finished job UUID")
    p.add_argument(
        "--reference",
        metavar="PROFILE_ID",
        help="reference profile id to score against (default: the job's template)",
    )
    p.add_argument("--strict", action="store_true", help="exit 1 when the video is needs_review")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_run)

    p = g.add_parser("verdict", help="Record a human verdict on the scorecard (reject closes the publish gate)")
    p.add_argument("job_id", help="finished job UUID")
    p.add_argument("verdict", choices=sorted(VERDICTS), help="accept, reject or pending")
    p.add_argument("--note", default="", help="reason kept with the verdict (up to 500 characters)")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_verdict)
