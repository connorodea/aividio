"""`video-studio researched-scripts`: cited researched script generation, structure rubric evaluation,
listing, inspection, deletion, and rendering over `/v1/researched-scripts` (VS-15-004).

Every subcommand calls the real HTTP API via `Client` (no local DB shortcuts), supports `--json`
(one JSON document on stdout, nothing else), never prompts when `--yes` or non-TTY, and exits
non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def _quiet_http(enabled: bool):
    http_logger = logging.getLogger("httpx")
    previous = http_logger.level
    if enabled:
        http_logger.setLevel(max(http_logger.getEffectiveLevel(), logging.WARNING))
    try:
        yield
    finally:
        http_logger.setLevel(previous)


def _load_json_file(path_str: str, label: str) -> Any:
    if path_str == "-":
        raw = sys.stdin.read()
    else:
        path = Path(path_str).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"{label} file not found: {path}")
        raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {label}: {exc}") from exc


def _confirm_delete(prompt: str, args: argparse.Namespace) -> bool:
    from video_studio import cli_output

    if getattr(args, "yes", False) or cli_output.is_machine_output(args) or cli_output.is_no_input(args):
        return True
    if not sys.stdin.isatty():
        return True
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def _render_run_detail(data: dict[str, Any]) -> None:
    from rich.table import Table

    from video_studio import cli

    c = cli._console()
    status_label = str(data.get("status", "unknown")).upper()
    t = Table(title=f"Researched Script {data.get('id', '')} [{status_label}]", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in (
        "id",
        "topic",
        "domain",
        "status",
        "title",
        "claims_count",
        "sources_count",
        "rubric_score",
        "job_id",
        "error",
        "created_at",
    ):
        val = data.get(key)
        if val is not None:
            t.add_row(key, str(val))
    c.print(t)

    citations = data.get("citations") or []
    if citations:
        ct = Table(title="Cited Claims")
        for col in ("claim_id", "effect/study", "author", "year", "level"):
            ct.add_column(col)
        for item in citations:
            ct.add_row(
                str(item.get("claim_id", "")),
                str(item.get("effect") or item.get("study") or "")[:50],
                str(item.get("author") or "-"),
                str(item.get("year") or "-"),
                str(item.get("evidence_level") or ""),
            )
        c.print(ct)


def _generate(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        outline = _load_json_file(args.outline_file, "outline") if args.outline_file else None
        if outline is not None and not isinstance(outline, dict):
            raise ValueError("outline must be a JSON object")
        format_profile = _load_json_file(args.format_profile, "format-profile") if args.format_profile else None
        if format_profile is not None and not isinstance(format_profile, dict):
            raise ValueError("format-profile must be a JSON object")
        inline_sources = _load_json_file(args.sources_file, "sources") if args.sources_file else None
        if inline_sources is not None and not isinstance(inline_sources, list):
            raise ValueError("sources must be a JSON array")
        fact_sheet = _load_json_file(args.fact_sheet, "fact-sheet") if args.fact_sheet else None
        if fact_sheet is not None and not isinstance(fact_sheet, dict):
            raise ValueError("fact-sheet must be a JSON object")
    except (FileNotFoundError, ValueError) as exc:
        code = "file_not_found" if isinstance(exc, FileNotFoundError) else "validation_error"
        return cli_output.emit_error(exc, args=args, code=code, status=422 if code == "validation_error" else None)

    try:
        with _quiet_http(cli_output.is_json(args)):
            data = cli._client().generate_researched_script(
                args.topic,
                domain=args.domain,
                outline=outline,
                format_profile=format_profile,
                study_chapters=args.study_chapter or None,
                source_ids=args.source_id or None,
                inline_sources=inline_sources,
                fact_sheet=fact_sheet,
                rubric_threshold=args.rubric_threshold,
                min_coverage=args.min_coverage,
                run_rubric_judge=not args.no_rubric_judge,
                strict=args.strict,
            )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(data, lambda: _render_run_detail(data), args=args, quiet_value=str(data.get("id", "")))
    if args.strict and data.get("status") != "passed":
        return cli_output.EXIT_VALIDATION
    return cli_output.EXIT_OK


def _rubric(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        script = _load_json_file(args.script_file, "script") if args.script_file else None
        if script is not None and not isinstance(script, dict):
            raise ValueError("script must be a JSON object")
        outline = _load_json_file(args.outline_file, "outline") if args.outline_file else None
        if outline is not None and not isinstance(outline, dict):
            raise ValueError("outline must be a JSON object")
        format_profile = _load_json_file(args.format_profile, "format-profile") if args.format_profile else None
        if format_profile is not None and not isinstance(format_profile, dict):
            raise ValueError("format-profile must be a JSON object")
        fact_sheet = _load_json_file(args.fact_sheet, "fact-sheet") if args.fact_sheet else None
        if fact_sheet is not None and not isinstance(fact_sheet, dict):
            raise ValueError("fact-sheet must be a JSON object")
        if not args.run_id and (script is None or fact_sheet is None or (outline is None and format_profile is None)):
            raise ValueError("pass --run-id, or pass --script-file, --fact-sheet, and --outline-file/--format-profile")
    except (FileNotFoundError, ValueError) as exc:
        code = "file_not_found" if isinstance(exc, FileNotFoundError) else "validation_error"
        return cli_output.emit_error(exc, args=args, code=code, status=422 if code == "validation_error" else None)

    try:
        with _quiet_http(cli_output.is_json(args)):
            data = cli._client().evaluate_researched_script_rubric(
                run_id=args.run_id,
                topic=args.topic,
                script=script,
                outline=outline,
                format_profile=format_profile,
                study_chapters=args.study_chapter or None,
                fact_sheet=fact_sheet,
                threshold=args.threshold,
                use_judge=args.use_judge,
                strict=args.strict,
            )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        c = cli._console()
        verdict = "PASS" if data.get("passed") else "FAIL"
        c.print(
            f"Structure rubric: [bold]{verdict}[/] "
            f"(score={data.get('overall_score', 0):.2f} / threshold={data.get('threshold', 0):.2f})"
        )
        chapters = data.get("chapters") or []
        if chapters:
            t = Table(title="Chapter Rubric")
            for col in ("chapter", "present", "expects_study", "has_study", "attribution", "score"):
                t.add_column(col)
            for ch in chapters:
                t.add_row(
                    str(ch.get("chapter_id", "")),
                    str(ch.get("present", False)),
                    str(ch.get("expects_named_effect_or_study", False)),
                    str(ch.get("has_named_effect_or_study", False)),
                    str(ch.get("attribution_complete", False)),
                    f"{float(ch.get('score', 0)):.1f}",
                )
            c.print(t)
        for prob in data.get("problems") or []:
            c.print(f"  - {prob}")

    cli_output.emit(data, _human, args=args, quiet_value="pass" if data.get("passed") else "fail")
    if args.strict and not data.get("passed"):
        return cli_output.EXIT_VALIDATION
    return cli_output.EXIT_OK


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        with _quiet_http(cli_output.is_json(args)):
            rows = cli._client().list_researched_scripts(
                status=args.status,
                domain=args.domain,
                limit=args.limit,
                offset=args.offset,
            )
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit_table(
        rows,
        ("id", "domain", "status", "claims", "rubric", "topic"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("domain", "")),
            str(r.get("status", "")),
            str(r.get("claims_count", 0)),
            f"{r['rubric_score']:.1f}" if isinstance(r.get("rubric_score"), int | float) else "-",
            str(r.get("topic", ""))[:55],
        ),
        title="Researched scripts",
        empty_message='No researched scripts yet; run `video-studio researched-scripts generate "TOPIC"`.',
        id_key="id",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        with _quiet_http(cli_output.is_json(args)):
            data = cli._client().get_researched_script(args.run_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(data, lambda: _render_run_detail(data), args=args, quiet_value=str(data.get("id", "")))
    return cli_output.EXIT_OK


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        with _quiet_http(cli_output.is_json(args)):
            client = cli._client()
            job = client.render_researched_script(
                args.run_id,
                template=args.template,
                voice=args.voice,
                speed=args.speed,
                visuals=args.visuals,
                caption_style=args.caption_style,
                channel_id=args.channel,
                preset_id=args.preset,
                brand_kit_id=args.brand_kit,
            )
            if args.wait:
                job = client.wait_for_job(str(job["id"]), timeout_s=args.wait_timeout)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    def _human() -> None:
        cli._console().print(
            f"job [magenta]{job['id']}[/] status=[bold]{job.get('status')}[/] template={job.get('template')}"
        )

    cli_output.emit(job, _human, args=args, quiet_value=str(job.get("id", "")))
    if args.wait and job.get("status") in ("failed", "cancelled"):
        return cli_output.EXIT_ERROR
    return cli_output.EXIT_OK


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not _confirm_delete(f"Delete researched script run {args.run_id}?", args):
        return cli_output.emit_error(ValueError("aborted"), args=args, code="aborted")
    try:
        with _quiet_http(cli_output.is_json(args)):
            data = cli._client().delete_researched_script(args.run_id)
    except ClientError as exc:
        return cli_output.emit_error(exc, args=args)

    cli_output.emit(
        data,
        lambda: cli_output.emit_success(f"Deleted researched script run {args.run_id}", args=args),
        args=args,
        quiet_value=str(args.run_id),
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "researched-scripts",
        help="Cited researched script generation, verification, rubric checks, and rendering",
    )

    p = g.add_parser("generate", help="Generate and verify a cited researched script for any science/psychology topic")
    p.add_argument("topic", help="Video topic (e.g. 'Why loss aversion shapes everyday choices')")
    p.add_argument("--domain", default="general", choices=("general", "medical", "auto"), help="Research domain")
    p.add_argument("--outline-file", metavar="PATH", help="ReferenceOutline JSON file with chapter structure")
    p.add_argument("--format-profile", metavar="PATH", help="FormatProfile JSON converted into a reference outline")
    p.add_argument(
        "--study-chapter",
        action="append",
        type=int,
        default=[],
        metavar="INDEX",
        help="0-based chapter index requiring a named effect or study (with --format-profile)",
    )
    p.add_argument(
        "--source-id",
        action="append",
        default=[],
        metavar="ID",
        help="Tenant-stored VS-12-005 research source_id to include in the fact sheet",
    )
    p.add_argument("--sources-file", metavar="PATH", help="Optional JSON array of inline scholarly sources")
    p.add_argument("--fact-sheet", metavar="PATH", help="Optional pre-built FactSheet JSON file")
    p.add_argument("--rubric-threshold", type=float, default=7.0, help="Minimum structure rubric score (0..10)")
    p.add_argument("--min-coverage", type=float, help="Optional override for verified sentence coverage (0..1)")
    p.add_argument("--no-rubric-judge", action="store_true", help="Use deterministic chapter/attribution rubric only")
    p.add_argument("--strict", action="store_true", help="Exit non-zero (HTTP 422) if verification fails after rewrite")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_generate)

    p = g.add_parser("rubric", help="Evaluate a script against a reference outline rubric (never word counts)")
    p.add_argument("--run-id", metavar="UUID", help="Stored researched script run UUID to evaluate")
    p.add_argument("--topic", help="Optional topic label when evaluating inline JSON files")
    p.add_argument("--script-file", metavar="PATH", help="GroundedScript JSON file (or - for stdin)")
    p.add_argument("--outline-file", metavar="PATH", help="ReferenceOutline JSON file")
    p.add_argument("--format-profile", metavar="PATH", help="FormatProfile JSON file")
    p.add_argument(
        "--study-chapter",
        action="append",
        type=int,
        default=[],
        metavar="INDEX",
        help="0-based chapter index requiring a named effect or study (with --format-profile)",
    )
    p.add_argument("--fact-sheet", metavar="PATH", help="FactSheet JSON file")
    p.add_argument("--threshold", type=float, default=7.0, help="Minimum passing rubric score (0..10)")
    p.add_argument("--use-judge", action="store_true", help="Also run the temperature-0 LLM rubric judge")
    p.add_argument("--strict", action="store_true", help="Exit non-zero (HTTP 422) when rubric fails")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_rubric)

    p = g.add_parser("list", help="List this tenant's researched script runs")
    p.add_argument("--status", choices=("passed", "failed"), help="Filter by verification status")
    p.add_argument("--domain", choices=("general", "medical"), help="Filter by research domain")
    p.add_argument("--limit", type=int, default=50, help="Maximum runs to return (1..200)")
    p.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Inspect one researched script run with fact sheet, citations, and rubric")
    p.add_argument("run_id", metavar="RUN_ID", help="Researched script run UUID")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_show)

    p = g.add_parser("render", help="Queue a video render job from a verified researched script run")
    p.add_argument("run_id", metavar="RUN_ID", help="Passed researched script run UUID")
    p.add_argument("--template", default="bold", help="Template name (default: bold)")
    p.add_argument("--voice", help="Voice id from `video-studio voices`")
    p.add_argument("--speed", type=float, help="Narration speed (0.7..1.3)")
    p.add_argument("--visuals", choices=("ai", "stock"), help="Visuals mode")
    p.add_argument("--caption-style", help="Caption style id")
    p.add_argument("--channel", metavar="UUID", help="Channel profile UUID")
    p.add_argument("--preset", metavar="UUID", help="Preset UUID")
    p.add_argument("--brand-kit", metavar="UUID", help="Brand kit UUID")
    p.add_argument("--wait", action="store_true", help="Wait for render job to finish")
    p.add_argument("--wait-timeout", type=int, default=300, help="Max wait seconds (default: 300)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_render)

    p = g.add_parser("delete", help="Delete a researched script run")
    p.add_argument("run_id", metavar="RUN_ID", help="Researched script run UUID")
    p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=_delete)
