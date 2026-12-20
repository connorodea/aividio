"""`video-studio renders`: declarative multi-track timeline render CLI over /v1/renders.

Subcommands:
  init       Write a valid starter RenderSpec v1 JSON file (vertical, landscape, or square)
  schema     Fetch the published Draft 2020-12 JSON Schema (GET /v1/schemas/render-spec/1)
  validate   Validate a spec via POST /v1/renders/validate (JSON-pointer errors; exit 7 if invalid)
  estimate   Estimate duration, quota impact, and provider cost via POST /v1/renders/estimate
  create     Validate and enqueue a render via POST /v1/renders (--idempotency-key, --wait, --download)
  show       Fetch render status, metadata, and signed download links via GET /v1/renders/{id}
  frame      Extract a single-frame PNG preview via GET /v1/renders/{id}/frame?t=SECONDS
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
EXIT_INVALID_SPEC = 7
MAX_LOCAL_SPEC_BYTES = 1024 * 1024  # 1 MiB guard before sending to API (server enforces 256 KiB)

PRESETS: dict[str, tuple[int, int]] = {
    "vertical": (1080, 1920),
    "landscape": (1920, 1080),
    "square": (1080, 1080),
}


def build_starter_spec(
    preset: str = "vertical",
    *,
    name: str | None = None,
    duration_ms: int = 3000,
    with_fx: bool = False,
) -> dict[str, Any]:
    """Build a valid, self-contained deterministic RenderSpec v1 (or v2 FX when ``with_fx=True``) dict."""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}; choose from {', '.join(PRESETS)}")
    if duration_ms < 1000 or duration_ms > 1_800_000:
        raise ValueError("duration_ms must be between 1000 and 1800000")
    width, height = PRESETS[preset]
    half = duration_ms // 2
    second = duration_ms - half
    transition_ms = min(400, max(100, half // 2))
    card_ms = min(1200, half)
    fade_ms = min(150, duration_ms // 4)
    title = name or f"Starter {preset} render"
    spec: dict[str, Any] = {
        "schema_version": "2" if with_fx else "1",
        "name": title,
        "seed": 42,
        "output": {
            "width": width,
            "height": height,
            "fps": 30,
            "format": "mp4",
            "background": "#0B1020",
            "audio_sample_rate": 44100,
            "audio_channels": 2,
        },
        "tracks": [
            {
                "id": "visuals",
                "kind": "video",
                "z_index": 0,
                "clips": [
                    {
                        "id": "scene_1",
                        "kind": "image",
                        "solid_color": "#162447",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": half,
                        "motion": "zoom_in",
                    },
                    {
                        "id": "scene_2",
                        "kind": "image",
                        "solid_color": "#1F4068",
                        "start_ms": half,
                        "in_ms": 0,
                        "out_ms": second,
                        "motion": "none",
                    },
                ],
            },
            {
                "id": "audio_bed",
                "kind": "audio",
                "z_index": 0,
                "clips": [
                    {
                        "id": "tone_1",
                        "kind": "audio",
                        "tone_hz": 440.0,
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": duration_ms,
                        "gain_db": -12.0,
                        "fade_in_ms": fade_ms,
                        "fade_out_ms": fade_ms,
                    }
                ],
            },
            {
                "id": "captions",
                "kind": "caption",
                "z_index": 10,
                "clips": [
                    {
                        "id": "cap_1",
                        "kind": "caption",
                        "text": "Declarative timeline render",
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": half,
                    },
                    {
                        "id": "cap_2",
                        "kind": "caption",
                        "text": "Deterministic FFmpeg output",
                        "start_ms": half,
                        "in_ms": 0,
                        "out_ms": second,
                    },
                ],
            },
            {
                "id": "titles",
                "kind": "text",
                "z_index": 20,
                "clips": [
                    {
                        "id": "title_1",
                        "kind": "text",
                        "role": "text",
                        "text": title,
                        "start_ms": 0,
                        "in_ms": 0,
                        "out_ms": card_ms,
                    }
                ],
            },
        ],
        "transitions": [
            {
                "at_ms": half,
                "name": "fade",
                "duration_ms": transition_ms,
            }
        ],
    }
    if with_fx:
        spec["tracks"][0]["clips"][0]["filters"] = [{"name": "vignette", "strength": 0.4}]
        spec["tracks"].append(
            {
                "id": "badge",
                "kind": "shape",
                "z_index": 15,
                "clips": [
                    {
                        "id": "badge_pill",
                        "kind": "shape",
                        "shape": "pill",
                        "width": min(420, width - 40),
                        "height": 84,
                        "fill_color": "#22DD88",
                        "start_ms": 0,
                        "duration_ms": card_ms,
                        "transform": {"anchor": "top_center", "y": 80},
                        "transition_in": {"type": "fade", "duration_ms": 200},
                        "transition_out": {"type": "slide_up", "duration_ms": 200},
                    }
                ],
            }
        )
    return spec


def _emit_json(data: Any, *, pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(data, ensure_ascii=False))


def _err(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _read_spec_file(spec_arg: str) -> Any:
    if spec_arg == "-":
        raw = sys.stdin.buffer.read(MAX_LOCAL_SPEC_BYTES + 1)
        if len(raw) > MAX_LOCAL_SPEC_BYTES:
            raise ValueError(f"spec on stdin exceeds {MAX_LOCAL_SPEC_BYTES} bytes")
    else:
        path = Path(spec_arg)
        if not path.is_file():
            raise FileNotFoundError(f"spec file not found: {spec_arg}")
        size = path.stat().st_size
        if size > MAX_LOCAL_SPEC_BYTES:
            raise ValueError(f"spec file {spec_arg} exceeds {MAX_LOCAL_SPEC_BYTES} bytes")
        raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"spec must be valid UTF-8: {exc}") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {spec_arg}: {exc}") from exc


def _check_output_file(path: Path, *, allow_existing: bool = True) -> None:
    if path.is_symlink() or path.is_dir():
        raise ValueError(f"refusing to overwrite symlink or directory: {path}")
    if not allow_existing and path.exists():
        raise FileExistsError(f"output file already exists: {path} (pass --force or --yes to overwrite)")


def _pick_primary_file(job: dict[str, Any]) -> tuple[str, str] | None:
    files = job.get("files")
    if not isinstance(files, dict) or not files:
        return None
    result = job.get("result")
    if isinstance(result, dict):
        file_name = result.get("file")
        if isinstance(file_name, str) and file_name in files:
            return file_name, files[file_name]
    output = job.get("output")
    if isinstance(output, dict):
        fmt = output.get("format")
        if isinstance(fmt, str):
            candidate = f"output.{fmt}"
            if candidate in files:
                return candidate, files[candidate]
    if "output.mp4" in files:
        return "output.mp4", files["output.mp4"]
    first_name = next(iter(files))
    return first_name, files[first_name]


def _download_render_output(client: Any, job: dict[str, Any], target: Path) -> Path:
    picked = _pick_primary_file(job)
    if picked is None:
        raise ValueError(f"render {job.get('id')} has no downloadable files yet (status={job.get('status')})")
    file_name, url = picked
    if target.is_symlink():
        raise ValueError(f"refusing to write through symlink: {target}")
    dest = target / file_name if target.is_dir() else target
    if dest.is_symlink() or dest.is_dir():
        raise ValueError(f"refusing to overwrite symlink or directory: {dest}")
    return client.download(url, dest)


def _print_job_summary(job: dict[str, Any], *, downloaded_path: Path | None = None) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    table = Table(title=f"Render {job.get('id', '')}", show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    for key in ("id", "name", "status", "stage", "schema_version"):
        if job.get(key) is not None:
            table.add_row(key, str(job[key]))
    if job.get("progress") is not None:
        table.add_row("progress", f"{float(job['progress']) * 100:.0f}%")
    output = job.get("output")
    if isinstance(output, dict):
        w, h = output.get("width"), output.get("height")
        fps, fmt = output.get("fps"), output.get("format")
        table.add_row("output", f"{w}x{h} @ {fps}fps ({fmt})")
    if job.get("error"):
        table.add_row("error", str(job["error"]))
    result = job.get("result")
    if isinstance(result, dict):
        if result.get("duration_ms") is not None:
            table.add_row("duration", f"{result['duration_ms'] / 1000:.2f}s")
        if result.get("file"):
            table.add_row("file", str(result["file"]))
        if result.get("sha256"):
            table.add_row("sha256", str(result["sha256"]))
    for key in ("created_at", "started_at", "finished_at"):
        if job.get(key):
            table.add_row(key, str(job[key]))
    if downloaded_path is not None:
        table.add_row("downloaded", str(downloaded_path))
    console.print(table)
    files = job.get("files")
    if isinstance(files, dict) and files:
        ft = Table(title="Files")
        ft.add_column("name")
        ft.add_column("url")
        for fname, furl in files.items():
            ft.add_row(fname, str(furl))
        console.print(ft)


def _validate(args: argparse.Namespace) -> int:
    from video_studio import cli

    spec = _read_spec_file(args.spec)
    result = cli._client().validate_render(spec)
    valid = bool(result.get("valid"))
    if args.json:
        _emit_json(result)
        return 0 if valid else EXIT_INVALID_SPEC

    console = cli._console()
    if valid:
        summary = result.get("summary") or {}
        dur_s = summary.get("duration_ms", 0) / 1000
        console.print(
            f"[green]VALID[/]  {summary.get('width')}x{summary.get('height')} @ {summary.get('fps')}fps "
            f"({summary.get('format')}), {dur_s:.2f}s, "
            f"{summary.get('track_count', 0)} tracks, {summary.get('clip_count', 0)} clips"
        )
        for warning in result.get("warnings") or ():
            console.print(f"[yellow]warning:[/] {warning}", highlight=False)
        return 0

    from rich.table import Table

    errors = result.get("errors") or []
    table = Table(title=f"Validation failed ({len(errors)} error(s))")
    table.add_column("pointer", style="bold")
    table.add_column("code")
    table.add_column("message")
    for issue in errors:
        pointer = issue.get("pointer") or "/"
        table.add_row(str(pointer), str(issue.get("code") or ""), str(issue.get("message") or ""))
    console.print(table)
    return EXIT_INVALID_SPEC


def _estimate(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    spec = _read_spec_file(args.spec)
    est = cli._client().estimate_render(spec)
    if args.json:
        _emit_json(est)
        return 0

    console = cli._console()
    table = Table(title="Render estimate", show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    table.add_row("duration", f"{est.get('duration_ms', 0) / 1000:.2f}s ({est.get('duration_ms', 0)} ms)")
    table.add_row("output", f"{est.get('width')}x{est.get('height')} @ {est.get('fps')}fps ({est.get('format')})")
    table.add_row("frames", str(est.get("frame_count", "")))
    quota = est.get("quota") or {}
    if quota:
        table.add_row("plan", str(quota.get("plan", "")))
        table.add_row("quota_seconds", str(quota.get("quota_seconds", "")))
        table.add_row(
            "monthly_usage",
            f"{quota.get('render_seconds_used', 0)} / {quota.get('monthly_render_seconds', 0)} s "
            f"(remaining {quota.get('render_seconds_remaining', 0)} s)",
        )
        table.add_row("fits_quota", "yes" if quota.get("fits_quota") else "no")
        table.add_row("fits_max_video_seconds", "yes" if quota.get("fits_max_video_seconds") else "no")
    cost = est.get("provider_cost_usd")
    if cost is None:
        reason = est.get("provider_cost_reason") or "unknown"
        table.add_row("provider_cost_usd", f"unknown ({reason})")
    else:
        table.add_row("provider_cost_usd", f"${float(cost):.4f}")
    console.print(table)

    breakdown = est.get("provider_cost_breakdown") or []
    if breakdown:
        bt = Table(title="Provider cost breakdown")
        for col in ("pointer", "provider", "kind", "unit", "quantity", "cost_usd", "reason"):
            bt.add_column(col)
        for item in breakdown:
            item_cost = item.get("cost_usd")
            bt.add_row(
                str(item.get("pointer") or "/"),
                str(item.get("provider") or ""),
                str(item.get("kind") or ""),
                str(item.get("unit") or ""),
                str(item.get("quantity") if item.get("quantity") is not None else ""),
                "unknown" if item_cost is None else f"${float(item_cost):.4f}",
                str(item.get("reason") or ""),
            )
        console.print(bt)
    return 0


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli

    spec = _read_spec_file(args.spec)
    client = cli._client()
    job = client.submit_render(spec, idempotency_key=args.idempotency_key)
    should_wait = bool(args.wait or args.download)
    if should_wait and job.get("status") not in TERMINAL_STATUSES:
        job = client.wait_for_render(str(job["id"]), timeout_s=args.timeout)

    if should_wait:
        status_val = job.get("status")
        if status_val in ("failed", "cancelled"):
            if args.json:
                _emit_json(job)
            reason = job.get("error") or job.get("detail") or ""
            return _err(f"render {job.get('id')} {status_val}{f': {reason}' if reason else ''}")
        if status_val != "succeeded":
            if args.json:
                _emit_json(job)
            return _err(f"render {job.get('id')} still {status_val} after {args.timeout:g}s")

    downloaded: Path | None = None
    if args.download is not None:
        downloaded = _download_render_output(client, job, args.download)

    if args.json:
        payload = {**job, "downloaded_path": str(downloaded)} if downloaded is not None else job
        _emit_json(payload)
        return 0

    _print_job_summary(job, downloaded_path=downloaded)
    if not should_wait and job.get("status") not in TERMINAL_STATUSES:
        cli._console().print(f"check status with `video-studio renders show {job['id']}`")
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    if args.wait:
        job = client.wait_for_render(args.render_id, timeout_s=args.timeout)
    else:
        job = client.render_job(args.render_id)

    if args.wait:
        status_val = job.get("status")
        if status_val in ("failed", "cancelled"):
            if args.json:
                _emit_json(job)
            reason = job.get("error") or job.get("detail") or ""
            return _err(f"render {job.get('id')} {status_val}{f': {reason}' if reason else ''}")
        if status_val != "succeeded":
            if args.json:
                _emit_json(job)
            return _err(f"render {job.get('id')} still {status_val} after {args.timeout:g}s")

    downloaded: Path | None = None
    if args.download is not None:
        downloaded = _download_render_output(client, job, args.download)

    if args.json:
        payload = {**job, "downloaded_path": str(downloaded)} if downloaded is not None else job
        _emit_json(payload)
        return 0

    _print_job_summary(job, downloaded_path=downloaded)
    return 0


def _frame(args: argparse.Namespace) -> int:
    from video_studio import cli

    if args.t < 0:
        return _err("--t must be >= 0")
    _check_output_file(args.output, allow_existing=True)
    saved = cli._client().render_frame(args.render_id, t=args.t, dest=args.output)
    assert isinstance(saved, Path)
    size = saved.stat().st_size
    if args.json:
        _emit_json({"render_id": args.render_id, "t": args.t, "path": str(saved), "bytes": size})
        return 0
    cli._console().print(f"Saved preview frame at t={args.t:g}s to {saved} ({size} bytes)")
    return 0


def _schema(args: argparse.Namespace) -> int:
    from video_studio import cli

    schema = cli._client().render_spec_schema()
    if args.output is not None:
        _check_output_file(args.output, allow_existing=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        rendered = json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
        args.output.write_text(rendered, encoding="utf-8")
        if args.json:
            _emit_json(
                {
                    "path": str(args.output),
                    "schema_version": schema.get("schema_version"),
                    "bytes": len(rendered.encode("utf-8")),
                }
            )
            return 0
        cli._console().print(f"Saved render-spec schema v{schema.get('schema_version', '1')} to {args.output}")
        return 0

    _emit_json(schema, pretty=not args.json)
    return 0


def _init(args: argparse.Namespace) -> int:
    from video_studio import cli

    spec = build_starter_spec(
        args.preset,
        name=args.name,
        duration_ms=args.duration_ms,
        with_fx=bool(getattr(args, "with_fx", False)),
    )
    if args.output is not None:
        _check_output_file(args.output, allow_existing=bool(args.force or args.yes))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.json:
            _emit_json({"path": str(args.output), "preset": args.preset, "spec": spec})
            return 0
        out = spec["output"]
        cli._console().print(
            f"Wrote starter {args.preset} render spec ({out['width']}x{out['height']}, "
            f"{args.duration_ms / 1000:g}s) to {args.output}"
        )
        return 0

    _emit_json(spec, pretty=not args.json)
    return 0


def _dispatch(handler):
    def _wrapped(args: argparse.Namespace) -> int:
        import httpx

        from video_studio.client import ClientError

        try:
            return handler(args)
        except (ClientError, httpx.HTTPError, OSError, ValueError) as exc:
            return _err(str(exc))

    return _wrapped


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "renders",
        help=(
            "Declarative multi-track timeline renders: init, schema, validate, estimate, create, show, frame, benchmark"
        ),
    )

    p = g.add_parser("init", help="Write a valid starter RenderSpec v1 JSON file")
    p.add_argument(
        "--preset",
        choices=tuple(PRESETS),
        default="vertical",
        help="canvas preset: vertical (1080x1920), landscape (1920x1080), or square (1080x1080)",
    )
    p.add_argument("-o", "--output", type=Path, help="destination JSON file (omit to print to stdout)")
    p.add_argument("--name", help="optional render title recorded in the starter spec")
    p.add_argument("--duration-ms", type=int, default=3000, help="starter render duration in ms (default: 3000)")
    p.add_argument("--with-fx", action="store_true", help="emit a v2 starter spec with spatial FX, shape, and filter")
    p.add_argument("--force", action="store_true", help="overwrite an existing output file")
    p.add_argument("--yes", action="store_true", help="non-interactive alias for --force when overwriting")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_init))

    p = g.add_parser("schema", help="Fetch the published RenderSpec v1 JSON Schema from the API")
    p.add_argument("-o", "--output", type=Path, help="save schema JSON to this file instead of stdout")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_schema))

    p = g.add_parser(
        "validate",
        help="Validate a RenderSpec JSON file via the API (prints JSON-pointer errors, exits 7 if invalid)",
    )
    p.add_argument("spec", help="path to RenderSpec JSON file (or '-' for stdin)")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_validate))

    p = g.add_parser("estimate", help="Estimate duration, quota impact, and provider cost for a RenderSpec")
    p.add_argument("spec", help="path to RenderSpec JSON file (or '-' for stdin)")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_estimate))

    p = g.add_parser("create", help="Validate and enqueue a deterministic declarative render job")
    p.add_argument("spec", help="path to RenderSpec JSON file (or '-' for stdin)")
    p.add_argument("--idempotency-key", help="idempotency key for safe retries (1-128 ASCII chars)")
    p.add_argument("--wait", action="store_true", help="poll until the render reaches a terminal state")
    p.add_argument("--timeout", type=float, default=600.0, help="wait timeout in seconds (default: 600)")
    p.add_argument(
        "--download",
        type=Path,
        metavar="PATH",
        help="wait if needed and save the rendered video to PATH (file or directory)",
    )
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_create))

    p = g.add_parser("show", help="Show status, metadata, and signed download links for a render job")
    p.add_argument("render_id", help="render job UUID")
    p.add_argument("--wait", action="store_true", help="wait until the render finishes before printing")
    p.add_argument("--timeout", type=float, default=600.0, help="wait timeout in seconds (default: 600)")
    p.add_argument("--download", type=Path, metavar="PATH", help="download the finished video to PATH")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_show))

    p = g.add_parser("frame", help="Fetch a single-frame PNG preview at timestamp --t SECONDS")
    p.add_argument("render_id", help="render job UUID")
    p.add_argument("--t", type=float, default=0.0, metavar="SECONDS", help="timestamp in seconds (default: 0.0)")
    p.add_argument("-o", "--output", type=Path, required=True, help="destination PNG file path")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_frame))
