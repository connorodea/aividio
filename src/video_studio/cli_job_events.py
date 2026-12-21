"""`video-studio jobs events <id> [--json] [--quiet] [--from-event-id ID]`: live SSE progress stream for a job, plus
the SSE-preferred watcher (with polling fallback) shared by `make --wait`, `export --wait`, and `watch`.

Exit codes for `video-studio jobs events`:
  0    job succeeded
  1    job failed or stream ended before reaching a terminal state
  3-9  semantic HTTP / network / timeout error codes (via `cli_output`)
  10   job cancelled
  130  interrupted by user (Ctrl-C)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from typing import Any

EXIT_SUCCEEDED = 0
EXIT_FAILED = 1
EXIT_CANCELLED = 10

TERMINAL_EXIT_CODES: dict[str, int] = {
    "succeeded": EXIT_SUCCEEDED,
    "failed": EXIT_FAILED,
    "cancelled": EXIT_CANCELLED,
}

_SSE_FALLBACK_STATUSES = frozenset({404, 405, 406, 501, 502, 503, 504})
_SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _fmt_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60}:{total % 60:02d}"


def _close_iter(it: object) -> None:
    close = getattr(it, "close", None)
    if callable(close):
        close()


def terminal_status(event: dict[str, Any]) -> str | None:
    """Return the canonical terminal status (`succeeded`, `failed`, `cancelled`) for an event, or None."""
    status = event.get("status")
    if isinstance(status, str) and status in TERMINAL_EXIT_CODES:
        return status
    name = event.get("event")
    if isinstance(name, str) and name.startswith("job."):
        suffix = name[4:]
        if suffix in TERMINAL_EXIT_CODES:
            return suffix
    return None


def format_event_line(job_id: str, event: dict[str, Any], started: float, tick: int):
    """Render one concise live status/stage/progress line for human mode."""
    from rich.text import Text

    status = str(event.get("status") or terminal_status(event) or "running")
    stage = event.get("stage")
    raw_progress = event.get("progress")
    try:
        progress = max(0.0, min(1.0, float(raw_progress))) if raw_progress is not None else 0.0
    except (TypeError, ValueError):
        progress = 0.0

    icon, status_style = {
        "succeeded": ("✔", "green"),
        "failed": ("✘", "red"),
        "cancelled": ("■", "yellow"),
    }.get(status, (_SPIN[tick % len(_SPIN)], "cyan"))

    parts: list[tuple[str, str] | str] = [
        (icon, status_style),
        " ",
        (job_id[:8], "bold magenta"),
        "  ",
        (status, f"bold {status_style}"),
    ]
    if stage:
        parts.extend(["  ", (str(stage), "bold")])
    parts.extend(
        [
            "  ",
            (f"{progress:>4.0%}", "bold"),
            "  ",
            (_fmt_elapsed(time.monotonic() - started), "dim"),
        ]
    )
    note = event.get("error") if status == "failed" else event.get("detail")
    if not note and status == "queued":
        note = "waiting for a worker"
    if note:
        parts.extend(["  ", (str(note), "red" if status == "failed" else "dim")])
    return Text.assemble(*parts)


def _apply_event(job: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Merge an SSE event payload onto the latest `JobOut` snapshot."""
    updated = dict(job)
    for key in ("status", "stage", "detail", "error"):
        if key in event and (key != "status" or event[key]):
            updated[key] = event[key]
    if "progress" in event and event["progress"] is not None:
        try:
            updated["progress"] = float(event["progress"])
        except (TypeError, ValueError):
            pass
    if event.get("result") is not None:
        updated["result"] = event["result"]
    term = terminal_status(event)
    if term is not None:
        updated["status"] = term
    return updated


def watch_job(client: Any, job_id: str, console: Any, *, sleep: Any = None) -> dict[str, Any]:
    """Watch a job to completion, preferring the SSE stream when the server supports it and falling back to polling."""
    import httpx
    from rich.live import Live

    from video_studio import cli
    from video_studio.client import ClientError
    from video_studio.tui import progress_panel

    sleep_fn = cli.time.sleep if sleep is None else sleep
    started, tick = time.monotonic(), 0
    job = client.job(job_id)
    with Live(progress_panel(job, started, tick), console=console, refresh_per_second=8) as live:
        if job["status"] not in cli.TERMINAL:
            stream_fn = getattr(client, "job_events", None)
            if callable(stream_fn):
                events = None
                try:
                    events = stream_fn(job_id)
                    for event in events:
                        if not isinstance(event, dict):
                            continue
                        tick += 1
                        job = _apply_event(job, event)
                        live.update(progress_panel(job, started, tick))
                        if job["status"] in cli.TERMINAL:
                            break
                except ClientError as exc:
                    if exc.status is not None and exc.status not in _SSE_FALLBACK_STATUSES:
                        raise
                except httpx.HTTPError:
                    pass
                finally:
                    _close_iter(events)
        while job["status"] not in cli.TERMINAL:
            sleep_fn(0.4)
            tick += 1
            job = client.job(job_id)
            live.update(progress_panel(job, started, tick))
    if job["status"] == "succeeded" and not job.get("result"):
        job = client.job(job_id)
    return job


def watch_job_quiet(client: Any, job_id: str, *, sleep: Any = None) -> dict[str, Any]:
    """Watch a job to completion without TUI output, preferring SSE and falling back to polling."""
    import httpx

    from video_studio import cli
    from video_studio.client import ClientError

    sleep_fn = cli.time.sleep if sleep is None else sleep
    job = client.job(job_id)
    if job["status"] not in cli.TERMINAL:
        stream_fn = getattr(client, "job_events", None)
        if callable(stream_fn):
            events = None
            try:
                events = stream_fn(job_id)
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    job = _apply_event(job, event)
                    if job["status"] in cli.TERMINAL:
                        break
            except ClientError as exc:
                if exc.status is not None and exc.status not in _SSE_FALLBACK_STATUSES:
                    raise
            except httpx.HTTPError:
                pass
            finally:
                _close_iter(events)
    while job["status"] not in cli.TERMINAL:
        sleep_fn(0.4)
        job = client.job(job_id)
    if job["status"] == "succeeded" and not job.get("result"):
        job = client.job(job_id)
    return job


def _premature_eof(job_id: str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(
        RuntimeError(f"event stream for job {job_id} ended before reaching a terminal state"),
        args=args,
        code="stream_ended",
        retryable=True,
    )


def _stream_ndjson(client: Any, job_id: str, from_event_id: str | None, *, args: argparse.Namespace) -> int:
    events = client.job_events(job_id, last_event_id=from_event_id)
    term: str | None = None
    try:
        for event in events:
            if not isinstance(event, dict):
                continue
            sys.stdout.write(json.dumps(event, separators=(",", ":"), default=str) + "\n")
            sys.stdout.flush()
            term = terminal_status(event)
            if term is not None:
                break
    finally:
        _close_iter(events)
    if term is None:
        return _premature_eof(job_id, args)
    return TERMINAL_EXIT_CODES[term]


def _stream_quiet(client: Any, job_id: str, from_event_id: str | None, *, args: argparse.Namespace) -> int:
    events = client.job_events(job_id, last_event_id=from_event_id)
    term: str | None = None
    try:
        for event in events:
            if not isinstance(event, dict):
                continue
            term = terminal_status(event)
            if term is not None:
                break
    finally:
        _close_iter(events)
    if term is None:
        return _premature_eof(job_id, args)
    return TERMINAL_EXIT_CODES[term]


def _stream_human(
    client: Any, job_id: str, from_event_id: str | None, console: Any, *, args: argparse.Namespace
) -> int:
    from rich.live import Live

    started, tick = time.monotonic(), 0
    events = client.job_events(job_id, last_event_id=from_event_id)
    term: str | None = None
    try:
        it = iter(events)
        first: dict[str, Any] | None = None
        for event in it:
            if isinstance(event, dict):
                first = event
                break
        if first is None:
            return _premature_eof(job_id, args)
        term = terminal_status(first)
        with Live(format_event_line(job_id, first, started, tick), console=console, refresh_per_second=8) as live:
            if term is None:
                for event in it:
                    if not isinstance(event, dict):
                        continue
                    tick += 1
                    live.update(format_event_line(job_id, event, started, tick))
                    term = terminal_status(event)
                    if term is not None:
                        break
    finally:
        _close_iter(events)
    if term is None:
        return _premature_eof(job_id, args)
    return TERMINAL_EXIT_CODES[term]


def _events(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    use_json = cli_output.is_json(args)
    use_quiet = cli_output.is_quiet(args)
    http_logger = logging.getLogger("httpx")
    previous_level = http_logger.level
    if use_json or use_quiet:
        http_logger.setLevel(max(http_logger.getEffectiveLevel(), logging.WARNING))
    try:
        client = cli._client()
        if use_json:
            return _stream_ndjson(client, args.job_id, args.from_event_id, args=args)
        if use_quiet:
            return _stream_quiet(client, args.job_id, args.from_event_id, args=args)
        return _stream_human(client, args.job_id, args.from_event_id, cli._console(), args=args)
    except (ClientError, httpx.HTTPError, TimeoutError) as exc:
        return cli_output.emit_error(exc, args=args)
    finally:
        http_logger.setLevel(previous_level)


def _jobs_subcommands(sub: argparse._SubParsersAction) -> argparse._SubParsersAction:
    parser = sub.choices.get("jobs")
    if parser is None:
        parser = sub.add_parser("jobs", help="List recent jobs, or stream live job events")
        return parser.add_subparsers(dest="jobs_cmd", required=True, metavar="COMMAND")
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return parser.add_subparsers(dest="jobs_cmd", required=False, metavar="COMMAND")


def register(sub: argparse._SubParsersAction) -> None:
    g = _jobs_subcommands(sub)
    p = g.add_parser(
        "events",
        help="Stream live SSE events for a job (exit codes: 0 succeeded, 1 failed, 10 cancelled)",
    )
    p.add_argument("job_id", help="Job ID to stream events for")
    p.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Print NDJSON (one event JSON object per line on stdout)",
    )
    p.add_argument(
        "--from-event-id",
        metavar="ID",
        help="Resume from this SSE event ID (sent as Last-Event-ID)",
    )
    p.set_defaults(func=_events)
