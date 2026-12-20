"""`video-studio transcript-cuts fillers | show | preview | apply`: per-language filler removal and word-deletion cuts.

Every command delegates to the live HTTP API through `Client`, supports `--json` (exactly one JSON document on stdout),
never prompts when `--yes` / `--no-input` / non-TTY is active, and returns semantic non-zero exit codes on error.
"""

from __future__ import annotations

import argparse
import logging
import time
from contextlib import contextmanager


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


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


class _UsageError(ValueError):
    code = "usage_error"


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _parse_word_indices(raw_values: list[str] | None) -> list[int]:
    """Parse `--delete-words` values like `3,4,5` or `3-5` into sorted unique 0-based indices."""
    out: set[int] = set()
    for raw in raw_values or []:
        for token in raw.split(","):
            part = token.strip()
            if not part:
                continue
            if "-" in part:
                a_str, b_str = part.split("-", 1)
                a, b = int(a_str.strip()), int(b_str.strip())
                if a < 0 or b < a:
                    raise ValueError(f"invalid word index range {part!r}; expected start-end with 0 <= start <= end")
                out.update(range(a, b + 1))
            else:
                idx = int(part)
                if idx < 0:
                    raise ValueError(f"word index must be >= 0, got {idx}")
                out.add(idx)
    return sorted(out)


def _parse_time_ranges(raw_values: list[str] | None) -> list[list[int]]:
    """Parse `--delete-range START:END` (milliseconds) into `[[start_ms, end_ms], ...]`."""
    ranges: list[list[int]] = []
    for raw in raw_values or []:
        if ":" not in raw:
            raise ValueError(f"invalid range {raw!r}; expected START_MS:END_MS")
        a_str, b_str = raw.split(":", 1)
        a, b = int(a_str.strip()), int(b_str.strip())
        if a < 0 or b <= a:
            raise ValueError(f"invalid range {raw!r}; expected 0 <= start_ms < end_ms")
        ranges.append([a, b])
    return ranges


def _build_cut_payload(args: argparse.Namespace) -> dict:
    payload: dict = {}
    deleted_words = _parse_word_indices(args.delete_words)
    if deleted_words:
        payload["deleted_word_indices"] = deleted_words
    deleted_ranges = _parse_time_ranges(args.delete_ranges)
    if deleted_ranges:
        payload["deleted_time_ranges_ms"] = deleted_ranges
    if args.remove_fillers:
        payload["remove_fillers"] = True
    if args.filler_words:
        payload["filler_words"] = list(args.filler_words)
        payload["remove_fillers"] = True
    if args.replace_default_fillers:
        payload["replace_default_fillers"] = True
    if args.filler_language:
        payload["filler_language"] = args.filler_language
    if args.max_phrase_gap_ms is not None:
        payload["max_phrase_gap_ms"] = args.max_phrase_gap_ms
    if args.remove_retakes:
        payload["remove_retakes"] = True
    if args.remove_silences:
        payload["remove_silences"] = True
    if args.min_silence_ms is not None:
        payload["min_silence_ms"] = args.min_silence_ms
    if args.keep_pad_ms is not None:
        payload["keep_pad_ms"] = args.keep_pad_ms
    if getattr(args, "no_captions", False):
        payload["burn_captions"] = False
    if getattr(args, "style", None):
        payload["style"] = args.style
    if getattr(args, "fps", None) is not None:
        payload["fps"] = args.fps
    if not any(
        payload.get(k)
        for k in (
            "deleted_word_indices",
            "deleted_time_ranges_ms",
            "remove_fillers",
            "remove_retakes",
            "remove_silences",
        )
    ):
        raise ValueError(
            "specify at least one cut option: --delete-words, --delete-range, "
            "--remove-fillers, --filler-word, --remove-retakes, or --remove-silences"
        )
    return payload


def _wait_job(client, job_id: str, *, timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    while True:
        job = client.job(job_id)
        if job.get("status") in {"succeeded", "failed", "cancelled"} or time.monotonic() >= deadline:
            return job
        time.sleep(2.0)


def _fillers(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().filler_words(language=args.language)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(data)
        return 0
    console = cli._console()
    table = Table(title="Configurable Filler Lexicons")
    for col in ("language", "words", "phrases"):
        table.add_column(col)
    for lang, spec in (data.get("fillers") or {}).items():
        table.add_row(
            lang,
            ", ".join(spec.get("words") or []),
            ", ".join(spec.get("phrases") or []),
        )
    console.print(table)
    return 0


def _show(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().job_transcript(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(data)
        return 0
    console = cli._console()
    before_ms = data.get("before_duration_ms", 0)
    after_ms = data.get("after_duration_ms", 0)
    console.print(
        f"Job {data.get('job_id', args.job_id)} ({data.get('language', 'en')}) — "
        f"{before_ms}ms -> {after_ms}ms (removed {data.get('removed_duration_ms', 0)}ms)"
    )
    table = Table(title="Transcript Words")
    for col in ("idx", "word", "start_ms", "end_ms", "status"):
        table.add_column(col)
    for w in data.get("words") or []:
        state = "kept" if w.get("kept") else f"cut ({w.get('removed_reason') or 'removed'})"
        table.add_row(str(w["index"]), str(w["text"]), str(w["start_ms"]), str(w["end_ms"]), state)
    console.print(table)
    return 0


def _preview(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        payload = _build_cut_payload(args)
    except ValueError as exc:
        return cli_output.emit_error(_UsageError(str(exc)), args=args)

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().preview_transcript_cuts(args.job_id, payload)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(
        f"Preview {data.get('job_id', args.job_id)}: {data.get('before_duration_ms')}ms -> "
        f"{data.get('after_duration_ms')}ms (removed {data.get('removed_duration_ms')}ms, "
        f"max drift {data.get('max_boundary_drift_ms')}ms)"
    )
    removals = (data.get("cut_list") or {}).get("removals") or []
    if removals:
        table = Table(title=f"Planned Removals ({len(removals)})")
        for col in ("start_ms", "end_ms", "reason"):
            table.add_column(col)
        for rem in removals:
            table.add_row(str(rem["start_ms"]), str(rem["end_ms"]), str(rem["reason"]))
        console.print(table)
    return 0


def _apply(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        payload = _build_cut_payload(args)
    except ValueError as exc:
        return cli_output.emit_error(_UsageError(str(exc)), args=args)

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            client = cli._client()
            job = client.create_transcript_cut(args.job_id, payload)
            if args.wait:
                job = _wait_job(client, job["id"], timeout_s=args.wait_timeout)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        _emit_json(job)
    else:
        cli._console().print(
            f"Queued cut child job {job.get('id')} (source={job.get('source_job_id')}, status={job.get('status')})"
        )
    if args.wait and job.get("status") not in {"succeeded"}:
        return cli_output.EXIT_ERROR
    return 0


def _add_cut_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--delete-words",
        dest="delete_words",
        action="append",
        metavar="INDICES",
        help="0-based word indices or ranges to delete (e.g. 3,4,5 or 3-5; repeatable)",
    )
    p.add_argument(
        "--delete-range",
        dest="delete_ranges",
        action="append",
        metavar="START_MS:END_MS",
        help="explicit source millisecond range to cut (e.g. 2000:4000; repeatable)",
    )
    p.add_argument("--remove-fillers", action="store_true", help="remove filler words/phrases for the language")
    p.add_argument(
        "--filler-word",
        dest="filler_words",
        action="append",
        metavar="WORD_OR_PHRASE",
        help="extra filler word or multi-word phrase to remove (repeatable; implies --remove-fillers)",
    )
    p.add_argument(
        "--replace-default-fillers",
        action="store_true",
        help="remove only --filler-word entries instead of built-in defaults",
    )
    p.add_argument(
        "--filler-language",
        metavar="LANG",
        help="language tag for built-in filler list (e.g. en, es, fr, de, pt, it, ja)",
    )
    p.add_argument("--max-phrase-gap-ms", type=int, default=None, help="max inter-word gap in ms for filler phrases")
    p.add_argument("--remove-retakes", action="store_true", help="remove abandoned repeated takes")
    p.add_argument("--remove-silences", action="store_true", help="shorten long silences between words")
    p.add_argument("--min-silence-ms", type=int, default=None, help="minimum pause length in ms to shorten")
    p.add_argument("--keep-pad-ms", type=int, default=None, help="breathing room in ms kept on each side of a cut")
    p.add_argument("--fps", type=int, choices=(24, 25, 30, 50, 60), default=None, help="output frame rate")


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "transcript-cuts",
        help="Remove filler words/retakes or delete transcript words to cut uploaded videos",
    )

    p = g.add_parser("fillers", help="List built-in per-language filler words and multi-word phrases")
    p.add_argument("--language", metavar="LANG", help="filter to one language code (e.g. en, es, fr, de, pt, it, ja)")
    p.set_defaults(func=_fillers)

    p = g.add_parser("show", help="Show a job's indexed transcript words, cut status, and durations")
    p.add_argument("job_id", help="finished upload or transcript-cut job UUID")
    p.set_defaults(func=_show)

    p = g.add_parser("preview", help="Dry-run filler/retake/word-deletion cuts without queueing a render")
    p.add_argument("job_id", help="finished upload or transcript-cut job UUID")
    _add_cut_args(p)
    p.set_defaults(func=_preview)

    p = g.add_parser("apply", help="Delete transcript words or fillers to queue a frame-synced cut child job")
    p.add_argument("job_id", help="finished upload or transcript-cut job UUID")
    _add_cut_args(p)
    p.add_argument("--no-captions", action="store_true", help="do not burn captions into the rendered cut MP4")
    p.add_argument("--style", metavar="STYLE", help="caption style id from `video-studio caption-styles`")
    p.add_argument("--wait", action="store_true", help="wait for the cut child job to finish")
    p.add_argument("--wait-timeout", type=float, default=600.0, help="seconds to wait when --wait is set")
    p.add_argument("--yes", "-y", action="store_true", help="non-interactive confirmation flag")
    p.set_defaults(func=_apply)
