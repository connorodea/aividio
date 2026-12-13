"""`video-studio film ...`: no-voiceover animated film workflow, 23-style catalog, and shot frame gates.

Commands:
  video-studio film styles [--json]
  video-studio film style-test <style...> [--duration 10] [--wait] [--json]
  video-studio film ideas [--reference IMAGE] [--topic TEXT] [--wait] [--json]
  video-studio film list [--json]
  video-studio film show <id> [--json]
  video-studio film plan <idea> [--style STYLE] [--wait] [--json]
  video-studio film approve <id> [--json]
  video-studio film revise <id> "notes" [--wait] [--json]
  video-studio film render <id> [--wait] [--skip-frame-gate] [--json]
  video-studio film fix <id> "notes" [--wait] [--json]
  video-studio film export <id> [--wait] [--json]
  video-studio film thumbnails <id> [--wait] [--json]
  video-studio film titles <id> [--wait] [--json]
  video-studio film shot preview|show|approve|reject|render ...

Every command calls the HTTP API via Client, supports `--json` (single JSON document on stdout),
never prompts when `--yes` or non-TTY, and exits non-zero on error.
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from typing import Any


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _err(exc: Exception | str) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)))


def _maybe_wait(client, job: dict[str, Any], wait: bool, timeout_s: float = 300.0) -> dict[str, Any]:
    if not wait or job.get("status") in ("succeeded", "failed", "cancelled"):
        return job
    return client.wait_for_job(str(job["id"]), timeout_s=timeout_s)


def _job_failed(job: dict[str, Any]) -> bool:
    return job.get("status") in ("failed", "cancelled")


def _styles(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().film_styles()
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(rows)
        return 0
    table = Table(title=f"Built-in Animation Styles ({len(rows)})")
    for col in ("id", "name", "renderer", "description"):
        table.add_column(col)
    for r in rows:
        table.add_row(str(r["id"]), str(r["name"]), str(r.get("renderer", "graphics.render")), str(r["description"]))
    cli._console().print(table)
    return 0


def _style_test(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        job = client.film_style_test(
            args.styles,
            duration_s=args.duration,
            title=args.title,
            style_bible_id=args.style_bible,
        )
        job = _maybe_wait(client, job, args.wait, timeout_s=args.timeout)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
        return 1 if _job_failed(job) else 0
    cli._console().print(f"Style test job [bold]{job['id']}[/]: {job['status']}")
    if job.get("error"):
        return _err(str(job["error"]))
    return 0


def _ideas(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    b64 = None
    if args.reference is not None:
        path = args.reference.expanduser()
        if not path.is_file():
            return _err(f"reference image not found: {path}")
        try:
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError as exc:
            return _err(f"cannot read reference image: {exc}")

    client = cli._client()
    try:
        job = client.film_ideas(
            reference_image_b64=b64,
            topic_hint=args.topic or "",
            style_bible_id=args.style_bible,
            count=args.count,
        )
        job = _maybe_wait(client, job, args.wait, timeout_s=args.timeout)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
        return 1 if _job_failed(job) else 0
    if job.get("error"):
        return _err(str(job["error"]))
    ideas = (job.get("result") or {}).get("ideas") or []
    if not ideas:
        cli._console().print(f"Film ideas job [bold]{job['id']}[/]: {job['status']}")
        return 0
    table = Table(title=f"Film Ideas ({len(ideas)})")
    for col in ("#", "title", "fact-check", "summary"):
        table.add_column(col)
    for idea in ideas:
        fc = "YES" if idea.get("fact_check_required") or idea.get("true_story") else "no"
        table.add_row(str(idea.get("index", "")), str(idea.get("title", "")), fc, str(idea.get("summary", "")))
    cli._console().print(table)
    return 0


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().films(limit=args.limit)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print('No films yet. Start one with `video-studio film plan "<idea>"`.')
        return 0
    table = Table(title="Films")
    for col in ("id", "title", "status", "rev", "style", "scenes"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["id"]),
            str(r["title"]),
            str(r["status"]),
            str(r.get("revision", 1)),
            str(r.get("style_id", "")),
            str(len(r.get("scenes") or [])),
        )
    cli._console().print(table)
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        film = cli._client().film(args.film_id)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(film)
        return 0
    cli._console().print(
        f"[bold]{film['title']}[/] ({film['id']}) — status: {film['status']}, "
        f"rev {film.get('revision', 1)}, style: {film.get('style_id')}"
    )
    scenes = film.get("scenes") or []
    if scenes:
        table = Table(title=f"Scenes ({len(scenes)})")
        for col in ("id", "dur", "kind", "text", "sfx", "visual"):
            table.add_column(col)
        for s in scenes:
            table.add_row(
                str(s["id"]),
                f"{s['duration_s']}s",
                str(s.get("kind", "")),
                str(s.get("narrator_text", "")),
                ",".join(s.get("sfx") or []),
                str(s.get("visual", ""))[:80],
            )
        cli._console().print(table)
    return 0


def _plan(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    scenes = None
    if args.scenes_file is not None:
        try:
            raw = json.loads(args.scenes_file.expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return _err(f"cannot read scenes file: {exc}")
        if not isinstance(raw, list):
            return _err("scenes file must be a JSON array of scenes")
        scenes = raw

    client = cli._client()
    try:
        res = client.film_plan(
            args.idea,
            title=args.title,
            style_id=args.style,
            style_bible_id=args.style_bible,
            duration_s=args.duration,
            scenes=scenes,
        )
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    film = res["film"]
    cli._console().print(
        f"Film [bold]{film['id']}[/] ({film['title']}) status={film['status']} "
        f"scenes={len(film.get('scenes') or [])} job={res['job']['id']}"
    )
    return 0


def _approve(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        film = cli._client().film_approve(args.film_id)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(film)
        return 0
    cli._console().print(
        f"Approved film [bold]{film['id']}[/] (status={film['status']}, rev={film.get('revision', 1)})"
    )
    return 0


def _revise(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        res = client.film_revise(args.film_id, args.notes)
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    cli._console().print(
        f"Revised film [bold]{res['film_id']}[/] -> status={res['film']['status']} job={res['job']['id']}"
    )
    return 0


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        res = client.film_render(args.film_id, skip_frame_gate=args.skip_frame_gate, shot_id=args.shot_id)
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    result = res["job"].get("result") or {}
    if result.get("gate_status") == "awaiting_frame_approval":
        gate = result.get("frame_gate") or {}
        cli._console().print(
            f"Reference frame gate [bold]{gate.get('id')}[/] awaiting approval. "
            f"Approve with `video-studio film shot approve {gate.get('id')}` or re-run with `--skip-frame-gate`."
        )
        return 0
    cli._console().print(f"Render job [bold]{res['job']['id']}[/] for film {res['film_id']}: {res['job']['status']}")
    return 0


def _fix(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        res = client.film_fix(
            args.film_id,
            args.notes,
            auto_render=not args.no_render,
            skip_frame_gate=args.skip_frame_gate,
        )
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    cli._console().print(f"Fix job [bold]{res['job']['id']}[/] for film {res['film_id']}: {res['job']['status']}")
    return 0


def _export(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        res = client.film_export(args.film_id, quality=args.quality)
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    cli._console().print(f"Export job [bold]{res['job']['id']}[/] for film {res['film_id']}: {res['job']['status']}")
    return 0


def _thumbnails(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        res = client.film_thumbnails(args.film_id, offline=args.offline)
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    thumbs = (res["job"].get("result") or {}).get("thumbnails") or []
    cli._console().print(
        f"Thumbnails job [bold]{res['job']['id']}[/] ({res['job']['status']}): {len(thumbs)} generated"
    )
    for t in thumbs:
        cli._console().print(f"  {t['index']}. {t['file']} ({t['width']}x{t['height']}) — {t['text']!r}")
    return 0


def _titles(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        res = client.film_titles(args.film_id)
        job = _maybe_wait(client, res["job"], args.wait, timeout_s=args.timeout)
        res["job"] = job
        if args.wait and not _job_failed(job):
            res["film"] = client.film(res["film_id"])
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(res)
        return 1 if _job_failed(res["job"]) else 0
    if res["job"].get("error"):
        return _err(str(res["job"]["error"]))
    titles = (res["job"].get("result") or {}).get("titles") or []
    cli._console().print(f"Titles job [bold]{res['job']['id']}[/] ({res['job']['status']}):")
    for idx, title in enumerate(titles, start=1):
        cli._console().print(f"  {idx}. {title}")
    return 0


# ---------- Cinematic shot reference-frame gate subcommands ----------


def _shot_preview(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        job = client.film_shot_preview(
            film_id=args.film,
            shot_id=args.shot_id,
            style_id=args.style,
            style_bible_id=args.style_bible,
            scene_index=args.scene_index,
        )
        job = _maybe_wait(client, job, args.wait, timeout_s=args.timeout)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
        return 1 if _job_failed(job) else 0
    if job.get("error"):
        return _err(str(job["error"]))
    gate = (job.get("result") or {}).get("frame_gate") or {}
    cli._console().print(
        f"Shot preview job [bold]{job['id']}[/] ({job['status']}): "
        f"gate={gate.get('id')} reused={gate.get('reused_preview')}"
    )
    return 0


def _shot_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        gate = cli._client().film_shot_gate(args.gate_id)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(gate)
        return 0
    cli._console().print(
        f"Shot gate [bold]{gate['id']}[/] shot={gate['shot_id']} status={gate['status']} "
        f"({gate['width']}x{gate['height']}, reused={gate['reused_preview']})"
    )
    return 0


def _shot_approve(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        gate = cli._client().film_shot_approve(args.gate_id, notes=args.notes)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(gate)
        return 0
    cli._console().print(f"Approved reference frame gate [bold]{gate['id']}[/] (status={gate['status']})")
    return 0


def _shot_reject(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        gate = cli._client().film_shot_reject(args.gate_id, notes=args.notes)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(gate)
        return 0
    cli._console().print(f"Rejected reference frame gate [bold]{gate['id']}[/] (status={gate['status']})")
    return 0


def _shot_render(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    client = cli._client()
    try:
        job = client.film_shot_render(args.gate_id, skip_frame_gate=args.skip_frame_gate)
        job = _maybe_wait(client, job, args.wait, timeout_s=args.timeout)
    except ClientError as exc:
        return _err(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
        return 1 if _job_failed(job) else 0
    if job.get("error"):
        return _err(str(job["error"]))
    cli._console().print(f"Shot render job [bold]{job['id']}[/]: {job['status']}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "film", help="No-voiceover animated films: styles, ideas, plan, approve, render, export")

    p = g.add_parser("styles", help="List the 23 built-in animation styles and mapped motion engines")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_styles)

    p = g.add_parser("style-test", help="Render the same 10s test sequence in N styles side by side")
    p.add_argument("styles", nargs="+", help="one to six style ids (e.g. pixel_art paper_cutout ink_wash)")
    p.add_argument("--duration", type=float, default=10.0, help="test duration in seconds (default 10)")
    p.add_argument("--title", default="STYLE TEST", help="title card word for the test clip")
    p.add_argument("--style-bible", dest="style_bible", help="style bible id or name")
    p.add_argument("--wait", action="store_true", help="wait until the comparison render finishes")
    p.add_argument("--timeout", type=float, default=300.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_style_test)

    p = g.add_parser("ideas", help="Generate 10 no-voiceover film ideas (with vision reference image support)")
    p.add_argument("--reference", type=Path, help="channel screenshot image file (PNG/JPEG/WebP)")
    p.add_argument("--topic", default="", help="topic or niche hint")
    p.add_argument("--style-bible", dest="style_bible", help="style bible id or name")
    p.add_argument("--count", type=int, default=10, help="number of ideas (default 10)")
    p.add_argument("--wait", action="store_true", help="wait for the job to finish")
    p.add_argument("--timeout", type=float, default=180.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_ideas)

    p = g.add_parser("list", help="List this tenant's films")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show a film's status, scenes, and artifacts")
    p.add_argument("film_id")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_show)

    p = g.add_parser("plan", help="Plan a film into a scene list (status awaiting_approval)")
    p.add_argument("idea", help="film idea summary")
    p.add_argument("--title", help="working title")
    p.add_argument("--style", help="animation style id from `film styles`")
    p.add_argument("--style-bible", dest="style_bible", help="style bible id or name")
    p.add_argument("--duration", type=int, help="target duration in seconds")
    p.add_argument("--scenes-file", dest="scenes_file", type=Path, help="JSON file of explicit scenes (skips model)")
    p.add_argument("--wait", action="store_true", help="wait for the planning job to finish")
    p.add_argument("--timeout", type=float, default=180.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_plan)

    p = g.add_parser("approve", help="Approve a planned film's scene list before rendering")
    p.add_argument("film_id")
    p.add_argument("--yes", action="store_true", help="non-interactive mode")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_approve)

    p = g.add_parser("revise", help="Revise a planned film's scenes from plain-English notes")
    p.add_argument("film_id")
    p.add_argument("notes", help="plain-English revision instructions")
    p.add_argument("--wait", action="store_true", help="wait for the revision job to finish")
    p.add_argument("--timeout", type=float, default=180.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_revise)

    p = g.add_parser("render", help="Render an approved film (with reference-frame gate unless --skip-frame-gate)")
    p.add_argument("film_id")
    p.add_argument("--wait", action="store_true", help="wait for the render job to finish")
    p.add_argument(
        "--skip-frame-gate", dest="skip_frame_gate", action="store_true", help="bypass reference-frame approval gate"
    )
    p.add_argument("--shot-id", dest="shot_id", help="optional shot identifier for the frame gate")
    p.add_argument("--timeout", type=float, default=600.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_render)

    p = g.add_parser("fix", help="Iterate on a film from plain-English fix notes")
    p.add_argument("film_id")
    p.add_argument("notes", help="plain-English fix instructions")
    p.add_argument("--no-render", dest="no_render", action="store_true", help="update scenes only without re-rendering")
    p.add_argument(
        "--skip-frame-gate",
        dest="skip_frame_gate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="skip reference-frame gate during re-render (default true)",
    )
    p.add_argument("--wait", action="store_true", help="wait for the fix job to finish")
    p.add_argument("--timeout", type=float, default=600.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_fix)

    p = g.add_parser("export", help="Export the final mastered MP4 for a film")
    p.add_argument("film_id")
    p.add_argument("--quality", choices=("high", "standard"), default="high")
    p.add_argument("--wait", action="store_true", help="wait for the export job to finish")
    p.add_argument("--timeout", type=float, default=600.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_export)

    p = g.add_parser("thumbnails", help="Generate 3 thumbnails at 1280x720 (text <= 3 words)")
    p.add_argument("film_id")
    p.add_argument("--offline", action="store_true", help="use deterministic fallback thumbnail concepts without LLM")
    p.add_argument("--wait", action="store_true", help="wait for the thumbnails job to finish")
    p.add_argument("--timeout", type=float, default=180.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_thumbnails)

    p = g.add_parser("titles", help="Generate 5 title ideas for a film")
    p.add_argument("film_id")
    p.add_argument("--wait", action="store_true", help="wait for the titles job to finish")
    p.add_argument("--timeout", type=float, default=180.0, help="wait timeout in seconds")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=_titles)

    # Cinematic shot reference-frame gate commands
    shot_p = g.add_parser(
        "shot", help="Cinematic shot reference-frame approval gate (preview, show, approve, reject, render)"
    )
    shot_sub = shot_p.add_subparsers(dest="shot_cmd", required=True, metavar="COMMAND")

    sp = shot_sub.add_parser("preview", help="Render (or reuse) one full-res reference test frame for a shot")
    sp.add_argument("--film", help="optional film id")
    sp.add_argument("--shot-id", dest="shot_id", default="shot_1", help="shot identifier")
    sp.add_argument("--style", help="animation style id")
    sp.add_argument("--style-bible", dest="style_bible", help="style bible id or name")
    sp.add_argument("--scene-index", dest="scene_index", type=int, default=0)
    sp.add_argument("--wait", action="store_true", help="wait for preview job to finish")
    sp.add_argument("--timeout", type=float, default=180.0)
    sp.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sp.set_defaults(func=_shot_preview)

    sp = shot_sub.add_parser("show", help="Show a reference-frame gate status and metadata")
    sp.add_argument("gate_id")
    sp.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sp.set_defaults(func=_shot_show)

    sp = shot_sub.add_parser("approve", help="Approve a reference frame gate so full render may proceed")
    sp.add_argument("gate_id")
    sp.add_argument("--notes", default="")
    sp.add_argument("--yes", action="store_true", help="non-interactive mode")
    sp.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sp.set_defaults(func=_shot_approve)

    sp = shot_sub.add_parser("reject", help="Reject a reference frame gate with notes")
    sp.add_argument("gate_id")
    sp.add_argument("--notes", default="")
    sp.add_argument("--yes", action="store_true", help="non-interactive mode")
    sp.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sp.set_defaults(func=_shot_reject)

    sp = shot_sub.add_parser("render", help="Render the full shot MP4 (requires approval unless --skip-frame-gate)")
    sp.add_argument("gate_id")
    sp.add_argument("--skip-frame-gate", dest="skip_frame_gate", action="store_true")
    sp.add_argument("--wait", action="store_true")
    sp.add_argument("--timeout", type=float, default=600.0)
    sp.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sp.set_defaults(func=_shot_render)
