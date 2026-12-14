"""`video-studio intel`: trend & idea research, YouTube outliers, reference, quota, and keys (VS-09-008).

Every command talks to the HTTP API via ``Client`` — no local DB shortcuts. Supports ``--json``
(one valid JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY, and
exits non-zero on error.
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

_SHORTS_CHOICES = ("include", "exclude", "only")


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


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _render_trend_report(report: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    console.print(
        f"trend report [bold]{report.get('id', '?')}[/]  "
        f"source={report.get('source_provider', '?')} ({report.get('source_license', '?')})  "
        f"quota_units={report.get('quota_units_used', 0)}"
    )
    suggestions = report.get("suggestions") or []
    if not suggestions:
        console.print("no topic suggestions matched the filters")
        return
    table = Table(title="Suggested topics", show_header=True)
    for col in ("score", "topic", "angle", "source", "views"):
        table.add_column(col)
    for item in suggestions:
        src = item.get("source") or {}
        src_label = f"{src.get('provider', '?')}: {src.get('channel_title', '?')} ({src.get('video_id', '?')})"
        table.add_row(
            f"{item.get('score', 0):.1f}",
            str(item.get("topic", "")),
            str(item.get("angle", "")),
            src_label,
            f"{int(src.get('views', 0)):,}",
        )
    console.print(table)


def _render_outlier_report(report: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    console.print(f"outlier report [bold]{report.get('id', '?')}[/]  quota_units={report.get('quota_units_used', 0)}")
    candidates = report.get("candidates") or []
    if not candidates:
        console.print("no outlier videos matched the filters")
        return
    table = Table(title="YouTube outlier candidates", show_header=True)
    for col in ("outlier", "views", "channel", "title", "video_id"):
        table.add_column(col)
    for cand in candidates:
        score = cand.get("outlier_score")
        table.add_row(
            f"{score:.1f}x" if isinstance(score, int | float) else "-",
            f"{int(cand.get('views', 0)):,}",
            str(cand.get("channel_title", "")),
            str(cand.get("title", "")),
            str(cand.get("video_id", "")),
        )
    console.print(table)


def _trends_suggest(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_trends_create(
                args.queries,
                per_query=args.per_query,
                min_views=args.min_views,
                shorts=args.shorts,
                max_topics=args.max_topics,
                channel_id=args.channel_id,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_trend_report(report)
    return 0


def _trends_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_trends_list()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "source", "queries", "suggestions", "quota", "created"),
        lambda row: (
            str(row.get("id", "")),
            str(row.get("source_provider", "")),
            ", ".join(row.get("queries") or []),
            str(row.get("suggestion_count", 0)),
            str(row.get("quota_units_used", 0)),
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _trends_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_trends_get(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_trend_report(report)
    return 0


def _trends_delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete trend report {args.report_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_trends_delete(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "report_id": args.report_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted trend report {args.report_id}"),
        args=args,
        quiet_value=args.report_id,
    )
    return 0


def _outliers_discover(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_outliers_create(
                args.queries,
                per_query=args.per_query,
                min_views=args.min_views,
                shorts=args.shorts,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_outlier_report(report)
    return 0


def _outliers_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_outliers_list()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "queries", "candidates", "quota", "created"),
        lambda row: (
            str(row.get("id", "")),
            ", ".join(row.get("queries") or []),
            str(row.get("candidate_count", 0)),
            str(row.get("quota_units_used", 0)),
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _outliers_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            report = cli._client().intel_outliers_get(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(report)
        return 0
    _render_outlier_report(report)
    return 0


def _outliers_delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete outlier report {args.report_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_outliers_delete(args.report_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "report_id": args.report_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted outlier report {args.report_id}"),
        args=args,
        quiet_value=args.report_id,
    )
    return 0


def _reference(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            meta = cli._client().intel_reference(args.video_url)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(meta)
        return 0
    console = cli._console()
    console.print(f"[bold]{meta.get('title', '?')}[/] ({meta.get('video_id', '?')})")
    console.print(
        f"channel: {meta.get('channel_title', '?')}  views={meta.get('views')}  "
        f"duration_s={meta.get('duration_s')}  quota_units={meta.get('quota_units_used')}"
    )
    for chapter in meta.get("chapters") or []:
        console.print(f"  {chapter.get('start_s', 0):>5}s  {chapter.get('title', '')}")
    return 0


def _quota(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().intel_quota()
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    console = cli._console()
    console.print(
        f"day={data.get('utc_day')}  key_source={data.get('key_source') or 'unconfigured'}  "
        f"used={data.get('units_used')}  reserved={data.get('units_reserved')}  "
        f"left={data.get('units_left')}  daily_limit={data.get('daily_limit')}"
    )
    return 0


def _youtube_key_set(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    raw_key: str | None = None
    if args.key_file:
        try:
            raw_key = Path(args.key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            return _failed(ValueError(f"could not read key file: {exc}"))
    elif args.key_stdin:
        raw_key = sys.stdin.read().strip()
    elif args.from_env:
        raw_key = os.environ.get("VS_YOUTUBE_DATA_API_KEY", "").strip()
    elif cli_rails.is_interactive_tty(args):
        raw_key = getpass.getpass("YouTube Data API key: ").strip()
    else:
        return _failed(ValueError("pass --key-file, --key-stdin, or --from-env when running non-interactively"))

    if not raw_key:
        return _failed(ValueError("YouTube Data API key must not be empty"))

    with _quiet_http(as_json):
        try:
            cli._client().intel_youtube_key_set(raw_key)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"configured": True, "key_source": "tenant"}
    cli_output.emit(
        payload,
        lambda: cli._console().print("stored sealed tenant YouTube Data API key"),
        args=args,
    )
    return 0


def _youtube_key_clear(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm("Clear the stored tenant YouTube Data API key?", "clear"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_youtube_key_set(None)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"configured": False}
    cli_output.emit(
        payload,
        lambda: cli._console().print("cleared tenant YouTube Data API key"),
        args=args,
    )
    return 0


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _render_reference_profile(data: dict, written_path: Path | None = None) -> None:
    from video_studio import cli

    console = cli._console()
    prof = data.get("profile") or {}
    shots = prof.get("shot_lengths") or {}
    wpm = f"{prof['wpm']:.1f}" if isinstance(prof.get("wpm"), int | float) else "-"
    chapters = str(prof["chapter_count"]) if prof.get("chapter_count") is not None else "-"
    console.print(f"reference profile [bold]{data.get('id', '?')}[/]  provenance={data.get('provenance', '?')}")
    console.print(
        f"geometry: {prof.get('width', '?')}x{prof.get('height', '?')} @ {prof.get('fps', '?')} fps  "
        f"duration={prof.get('duration_s', 0):.2f}s"
    )
    console.print(
        f"pace: cuts/min={prof.get('cuts_per_min', 0):.2f}  "
        f"shot median={shots.get('median', 0):.2f}s (p10={shots.get('p10', 0):.2f}s, p90={shots.get('p90', 0):.2f}s)  "
        f"wpm={wpm}  chapters={chapters}"
    )
    if written_path is not None:
        console.print(f"wrote {written_path}")


def _profile_create(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if bool(args.source) == bool(args.upload_id):
        return _failed(ValueError("provide either a video URL/file path or --upload-id"))

    transcript: str | None = args.transcript
    if args.captions_file:
        try:
            transcript = Path(args.captions_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            return _failed(ValueError(f"could not read captions file: {exc}"))
        if not transcript:
            return _failed(ValueError("captions file must not be empty"))

    chapters: list | None = None
    if args.chapters_file:
        try:
            parsed_chapters = json.loads(Path(args.chapters_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return _failed(ValueError(f"could not read chapters JSON file: {exc}"))
        if not isinstance(parsed_chapters, list):
            return _failed(ValueError("chapters file must contain a JSON array"))
        chapters = parsed_chapters

    upload_id: str | None = args.upload_id
    media_url: str | None = None
    local_path: Path | None = None
    if args.source:
        if _is_http_url(args.source):
            media_url = args.source.strip()
        else:
            local_path = Path(args.source)
            if not local_path.is_file():
                return _failed(ValueError(f"reference video file not found: {local_path}"))

    idem_key = args.idempotency_key or getattr(args, "global_idempotency_key", None)
    with _quiet_http(as_json):
        client = cli._client()
        try:
            if local_path is not None:
                uploaded = client.upload(local_path)
                upload_id = str(uploaded["id"])
            job = client.intel_profile_create(
                upload_id=upload_id,
                media_url=media_url,
                transcript=transcript,
                chapters=chapters,
                scene_threshold=args.scene_threshold,
                idempotency_key=idem_key,
            )
            if not args.wait:
                if as_json:
                    cli_output.emit_json(job)
                else:
                    cli._console().print(f"queued reference profile job [bold]{job.get('id', '?')}[/]")
                return 0
            final_job = client.wait_for_job(str(job["id"]), timeout_s=args.timeout_s)
            if final_job.get("status") != "succeeded":
                reason = final_job.get("error") or f"reference profile job ended with status {final_job.get('status')}"
                return _failed(RuntimeError(reason))
            profile_out = client.intel_profile_get(str(job["id"]))
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)

    written_path: Path | None = None
    if not args.no_write:
        written_path = Path(args.out)
        written_path.parent.mkdir(parents=True, exist_ok=True)
        written_path.write_text(
            json.dumps(profile_out.get("profile") or {}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    if as_json:
        payload = {**profile_out, **({"profile_path": str(written_path)} if written_path is not None else {})}
        cli_output.emit_json(payload)
        return 0
    _render_reference_profile(profile_out, written_path)
    return 0


def _profiles_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_profiles_list(limit=args.limit)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "duration_s", "wpm", "cuts/min", "created"),
        lambda row: (
            str(row.get("id", "")),
            f"{(row.get('media_ms') or 0) / 1000:.1f}",
            f"{row['wpm']:.1f}" if isinstance(row.get("wpm"), int | float) else "-",
            f"{row.get('cuts_per_min', 0):.2f}",
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _profiles_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().intel_profile_get(args.profile_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    written_path: Path | None = None
    if args.out:
        written_path = Path(args.out)
        written_path.parent.mkdir(parents=True, exist_ok=True)
        written_path.write_text(
            json.dumps(data.get("profile") or {}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    if as_json:
        payload = {**data, **({"profile_path": str(written_path)} if written_path is not None else {})}
        cli_output.emit_json(payload)
        return 0
    _render_reference_profile(data, written_path)
    return 0


def _profiles_delete(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    if not args.yes and cli_rails.is_interactive_tty(args):
        if not cli._confirm(f"Delete reference profile {args.profile_id}?", "delete"):
            return 1
    with _quiet_http(as_json):
        try:
            cli._client().intel_profile_delete(args.profile_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    payload = {"deleted": True, "profile_id": args.profile_id}
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"deleted reference profile {args.profile_id}"),
        args=args,
        quiet_value=args.profile_id,
    )
    return 0


def _format_profiles_analyze(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    transcript: str | None = args.transcript
    if args.transcript_file:
        try:
            transcript = Path(args.transcript_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            return _failed(ValueError(f"could not read transcript file: {exc}"))
        if not transcript:
            return _failed(ValueError("transcript file must not be empty"))
    if not args.reference_profile_id and not transcript:
        return _failed(ValueError("provide --reference-profile-id or --transcript / --transcript-file"))

    with _quiet_http(as_json):
        try:
            data = cli._client().intel_format_profile_create(
                reference_profile_id=args.reference_profile_id,
                transcript=transcript,
                url_or_id=args.url_or_id,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    prof = data.get("profile") or {}
    console = cli._console()
    console.print(f"format profile [bold]{data.get('id', '?')}[/]  hook={prof.get('hook_pattern', '?')}")
    console.print(f"tone: {prof.get('tone_voice_notes', '?')}  wpm_target={prof.get('wpm_target')}")
    for beat in prof.get("section_beats") or []:
        console.print(f"  {beat.get('runtime_pct', 0):>5.1f}%  {beat.get('beat', '')}")
    return 0


def _format_profiles_list(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_format_profiles_list(limit=args.limit)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("id", "reference_profile_id", "hook_pattern", "created"),
        lambda row: (
            str(row.get("id", "")),
            str(row.get("reference_profile_id") or "-"),
            str(row.get("hook_pattern", "")),
            str(row.get("created_at", "")),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _format_profiles_show(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            data = cli._client().intel_format_profile_get(args.profile_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    if as_json:
        cli_output.emit_json(data)
        return 0
    prof = data.get("profile") or {}
    console = cli._console()
    console.print(f"format profile [bold]{data.get('id', '?')}[/]  hook={prof.get('hook_pattern', '?')}")
    console.print(f"tone: {prof.get('tone_voice_notes', '?')}  wpm_target={prof.get('wpm_target')}")
    return 0


def _topic_demand(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_topic_demand(args.topics, geo=args.geo, timeframe=args.timeframe)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("topic", "demand", "slope", "buckets", "granularity", "stale"),
        lambda row: (
            str(row.get("topic", "")),
            f"{row.get('demand', 0):.2f}",
            f"{row.get('slope', 0):.2f}",
            str(row.get("buckets", 0)),
            str(row.get("granularity") or "-"),
            str(row.get("stale", False)),
        ),
        id_key="topic",
        args=args,
    )
    return 0


def _niche_research(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            rows = cli._client().intel_niche_research(
                args.niche,
                seeds=args.seed or [],
                forbidden_topics=args.forbid or [],
                language=args.language,
            )
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc)
    cli_output.emit_table(
        rows,
        ("topic", "score"),
        lambda row: (str(row.get("topic", "")), f"{row.get('score', 0):.2f}"),
        id_key="topic",
        args=args,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "intel",
        help=(
            "Reference profiles, format analysis, and official-API trend research: "
            "profile, profiles, format-profiles, trends, outliers, reference, quota, youtube-key"
        ),
    )

    p = g.add_parser(
        "profile",
        help="Measure a reference video URL or file and write profile.json (POST /v1/intel/reference-profiles)",
    )
    p.add_argument("source", nargs="?", metavar="URL_OR_FILE", help="reference video HTTP(S) URL or local file path")
    p.add_argument("--upload-id", metavar="UUID", help="use an existing ready upload UUID instead of URL/file")
    cap_group = p.add_mutually_exclusive_group()
    cap_group.add_argument("--captions-file", metavar="FILE", help="captions/transcript file (txt/vtt/srt) for WPM")
    cap_group.add_argument("--transcript", help="inline transcript text for measured WPM")
    p.add_argument("--chapters-file", metavar="FILE", help="JSON array of chapters for chapter counts and lengths")
    p.add_argument("--scene-threshold", type=float, help="ffmpeg hard-cut scene threshold in (0, 1] (default 0.30)")
    p.add_argument("--out", default="profile.json", metavar="FILE", help="output JSON file path (default profile.json)")
    p.add_argument("--no-write", action="store_true", help="do not write profile.json to disk")
    p.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="wait for profiling job completion (default: --wait)",
    )
    p.add_argument("--timeout-s", type=float, default=300.0, help="max seconds to wait for job completion")
    p.add_argument("--idempotency-key", metavar="KEY", help="idempotency key for safe retries")
    p.set_defaults(func=_profile_create)

    profs = g.add_parser("profiles", help="List, inspect, or delete saved measured reference profiles")
    psub = profs.add_subparsers(dest="intel_profiles_cmd", required=True)

    p = psub.add_parser("list", help="List completed reference profiles (GET /v1/intel/reference-profiles)")
    p.add_argument("--limit", type=int, default=20, help="maximum profiles to return (1-50, default 20)")
    p.set_defaults(func=_profiles_list)

    p = psub.add_parser("show", help="Inspect one saved reference profile (GET /v1/intel/reference-profiles/{id})")
    p.add_argument("profile_id", metavar="PROFILE_ID", help="reference profile UUID")
    p.add_argument("--out", metavar="FILE", help="optionally write measured profile JSON to this file")
    p.set_defaults(func=_profiles_show)

    p = psub.add_parser("delete", help="Delete one saved reference profile (DELETE /v1/intel/reference-profiles/{id})")
    p.add_argument("profile_id", metavar="PROFILE_ID", help="reference profile UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_profiles_delete)

    fmts = g.add_parser("format-profiles", help="Extract, list, or inspect reusable FormatProfiles")
    fsub = fmts.add_subparsers(dest="intel_format_profiles_cmd", required=True)

    p = fsub.add_parser("analyze", help="Extract a FormatProfile (POST /v1/intel/format-profiles)")
    p.add_argument("--reference-profile-id", metavar="UUID", help="completed reference profile UUID")
    tr_group = p.add_mutually_exclusive_group()
    tr_group.add_argument("--transcript", help="inline reference transcript")
    tr_group.add_argument("--transcript-file", metavar="FILE", help="read reference transcript from a file")
    p.add_argument("--url-or-id", metavar="URL_OR_ID", help="optional YouTube video URL/ID for chapter metadata")
    p.set_defaults(func=_format_profiles_analyze)

    p = fsub.add_parser("list", help="List saved format profiles (GET /v1/intel/format-profiles)")
    p.add_argument("--limit", type=int, default=20, help="maximum format profiles to return (1-50, default 20)")
    p.set_defaults(func=_format_profiles_list)

    p = fsub.add_parser("show", help="Inspect one saved format profile (GET /v1/intel/format-profiles/{id})")
    p.add_argument("profile_id", metavar="PROFILE_ID", help="format profile UUID")
    p.set_defaults(func=_format_profiles_show)

    p = g.add_parser("topic-demand", help="Measure search demand via paid intel provider (POST /v1/intel/topic-demand)")
    p.add_argument("topics", nargs="+", metavar="TOPIC", help="1-5 topics to measure")
    p.add_argument("--geo", default="", help="optional 2-letter uppercase region code (default global)")
    p.add_argument("--timeframe", default="today_3m", help="trend timeframe key (default today_3m)")
    p.set_defaults(func=_topic_demand)

    p = g.add_parser("niche", help="Expand and rank niche topics via paid intel provider (POST /v1/intel/niche)")
    p.add_argument("niche", metavar="NICHE", help="channel niche description")
    p.add_argument("--seed", action="append", default=[], help="topic theme seed (repeatable, up to 4)")
    p.add_argument("--forbid", action="append", default=[], help="forbidden topic phrase (repeatable, up to 10)")
    p.add_argument("--language", default="en", help="language code (default en)")
    p.set_defaults(func=_niche_research)

    trends = g.add_parser("trends", help="Suggest topics from official YouTube Data API search with source attribution")
    ts = trends.add_subparsers(dest="intel_trends_cmd", required=True)

    p = ts.add_parser("suggest", help="Run official-source topic and trend research (POST /v1/intel/trends)")
    p.add_argument("queries", nargs="+", metavar="QUERY", help="1-5 search queries")
    p.add_argument("--per-query", type=int, default=25, help="results per query (1-50, default 25)")
    p.add_argument("--min-views", type=int, default=10_000, help="minimum view count filter (default 10000)")
    p.add_argument("--shorts", default="include", choices=_SHORTS_CHOICES, help="Shorts filter (include|exclude|only)")
    p.add_argument("--max-topics", type=int, default=10, help="maximum topic suggestions returned (1-50, default 10)")
    p.add_argument("--channel-id", help="optional tenant channel profile UUID for forbidden/used topic filtering")
    p.set_defaults(func=_trends_suggest)

    p = ts.add_parser("list", help="List saved trend research reports (GET /v1/intel/trends)")
    p.set_defaults(func=_trends_list)

    p = ts.add_parser("show", help="Inspect one saved trend research report (GET /v1/intel/trends/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="trend report UUID")
    p.set_defaults(func=_trends_show)

    p = ts.add_parser("delete", help="Delete one saved trend research report (DELETE /v1/intel/trends/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="trend report UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_trends_delete)

    outliers = g.add_parser("outliers", help="Discover YouTube videos outperforming their channel median")
    osub = outliers.add_subparsers(dest="intel_outliers_cmd", required=True)

    p = osub.add_parser("discover", help="Run YouTube outlier discovery (POST /v1/intel/outliers)")
    p.add_argument("queries", nargs="+", metavar="QUERY", help="1-5 search queries")
    p.add_argument("--per-query", type=int, default=25, help="results per query (1-50, default 25)")
    p.add_argument("--min-views", type=int, default=100_000, help="minimum view count filter (default 100000)")
    p.add_argument("--shorts", default="include", choices=_SHORTS_CHOICES, help="Shorts filter (include|exclude|only)")
    p.set_defaults(func=_outliers_discover)

    p = osub.add_parser("list", help="List saved outlier reports (GET /v1/intel/outliers)")
    p.set_defaults(func=_outliers_list)

    p = osub.add_parser("show", help="Inspect one saved outlier report (GET /v1/intel/outliers/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="outlier report UUID")
    p.set_defaults(func=_outliers_show)

    p = osub.add_parser("delete", help="Delete one saved outlier report (DELETE /v1/intel/outliers/{id})")
    p.add_argument("report_id", metavar="REPORT_ID", help="outlier report UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_outliers_delete)

    p = g.add_parser("reference", help="Inspect one YouTube reference video's metadata and chapters")
    p.add_argument("video_url", metavar="URL_OR_ID", help="YouTube watch/youtu.be/Shorts URL or 11-character video ID")
    p.set_defaults(func=_reference)

    p = g.add_parser("quota", help="Show this tenant's daily YouTube Data API quota usage")
    p.set_defaults(func=_quota)

    yk = g.add_parser("youtube-key", help="Store or clear this tenant's sealed YouTube Data API key")
    yks = yk.add_subparsers(dest="intel_youtube_key_cmd", required=True)

    p = yks.add_parser("set", help="Store a tenant-owned YouTube Data API key (sealed at rest)")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--key-file", metavar="FILE", help="read the API key from a file")
    src.add_argument("--key-stdin", action="store_true", help="read the API key from stdin")
    src.add_argument("--from-env", action="store_true", help="read the API key from VS_YOUTUBE_DATA_API_KEY")
    p.set_defaults(func=_youtube_key_set)

    p = yks.add_parser("clear", help="Clear the stored tenant YouTube Data API key")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation")
    p.set_defaults(func=_youtube_key_clear)
