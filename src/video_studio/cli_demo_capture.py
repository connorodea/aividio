"""`video-studio demo-capture`: repeatable Playwright demo capture with synthetic data (VS-12-006).

Every command calls the real HTTP API via `Client`, supports `--json` (one valid JSON document on
stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active,
and exits with a non-zero status code on error.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from video_studio.cli import subcommands

VARIANTS: tuple[str, ...] = ("vertical", "landscape")


def _fail(exc: Exception | str) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)))


def _load_json_file(raw_path: str, label: str) -> Any:
    path = Path(raw_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"{label} not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {label} ({path}): {exc}") from exc


def _write_text_atomic(dest: Path, content: str, *, overwrite: bool) -> Path:
    resolved = dest.expanduser()
    if resolved.exists():
        if resolved.is_dir():
            raise ValueError(f"output path is a directory: {resolved}")
        if not overwrite:
            raise FileExistsError(f"output already exists: {resolved} (pass --yes to overwrite)")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_raw = tempfile.mkstemp(prefix=f".{resolved.stem}.", suffix=".tmp", dir=resolved.parent)
    staging = Path(staging_raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(staging, resolved)
    finally:
        staging.unlink(missing_ok=True)
    return resolved


def _fixture(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().demo_capture_fixture(seed=args.seed)
    except ClientError as exc:
        return _fail(exc)

    def _human() -> None:
        t = Table(title=f"Synthetic fixture (seed={data.get('seed')})", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        t.add_row("workspace_name", str(data.get("workspace_name", "")))
        t.add_row("operator_email", str(data.get("operator_email", "")))
        t.add_row("projects", str(len(data.get("projects") or ())))
        t.add_row("ui_elements", str(len(data.get("ui_elements") or ())))
        cli._console().print(t)

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("seed", "")))
    return cli_output.EXIT_OK


def _script(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        plan = _load_json_file(args.plan_file, "plan file") if args.plan_file else None
        if plan is not None and not isinstance(plan, dict):
            raise ValueError("plan file must contain a JSON object")
        data = cli._client().demo_capture_script(
            seed=args.seed,
            plan=plan,
            step_duration_ms=args.step_duration_ms,
        )
        saved_path: str | None = None
        if args.out:
            saved = _write_text_atomic(Path(args.out), str(data.get("script", "")), overwrite=bool(args.yes))
            saved_path = str(saved)
    except (ClientError, FileNotFoundError, FileExistsError, OSError, ValueError) as exc:
        return _fail(exc)

    payload = dict(data)
    if saved_path is not None:
        payload["written_to"] = saved_path

    def _human() -> None:
        if saved_path is not None:
            cli._console().print(f"wrote Playwright runner ({data.get('script_sha256', '')[:12]}) -> {saved_path}")
        else:
            cli._console().print(str(data.get("script", "")))

    cli_output.emit(payload, _human, args=args, quiet_value=saved_path or str(data.get("script_sha256", "")))
    return cli_output.EXIT_OK


def _plan_crop(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        boxes = _load_json_file(args.boxes_file, "boxes file")
        if not isinstance(boxes, list) or not boxes:
            raise ValueError("boxes file must contain a non-empty JSON array of {x, y, width, height} objects")
        data = cli._client().demo_capture_plan_crop(
            boxes,
            src_width=args.src_width,
            src_height=args.src_height,
            dst_width=args.dst_width,
            dst_height=args.dst_height,
            safe_margin_px=args.safe_margin,
        )
    except (ClientError, FileNotFoundError, OSError, ValueError) as exc:
        return _fail(exc)

    def _human() -> None:
        t = Table("step", "crop_x", "crop_y", "scale", "in_frame")
        for idx, win in enumerate(data.get("crop_windows") or ()):
            t.add_row(
                str(idx),
                str(win.get("crop_x", "")),
                str(win.get("crop_y", "")),
                f"{win.get('scaled_w', '')}x{win.get('scaled_h', '')}",
                str(win.get("control_in_frame_ratio", "")),
            )
        cli._console().print(t)

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("all_controls_in_frame", "")))
    return cli_output.EXIT_OK


def _run(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        plan = _load_json_file(args.plan_file, "plan file") if args.plan_file else None
        if plan is not None and not isinstance(plan, dict):
            raise ValueError("plan file must contain a JSON object")
        data = cli._client().demo_capture_run(
            seed=args.seed,
            plan=plan,
            run_id=args.run_id,
            step_duration_ms=args.step_duration_ms,
            render_landscape=not bool(args.no_landscape),
            safe_margin_px=args.safe_margin,
        )
        downloaded: str | None = None
        if args.download_vertical:
            dest = Path(args.download_vertical).expanduser()
            if dest.exists() and not args.yes:
                raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
            saved = cli._client().demo_capture_download_artifact(
                str(data["run_id"]),
                "demo_vertical_1080x1920.mp4",
                dest,
            )
            downloaded = str(saved)
    except (ClientError, FileNotFoundError, FileExistsError, OSError, ValueError) as exc:
        return _fail(exc)

    payload = dict(data)
    if downloaded is not None:
        payload["downloaded_vertical_to"] = downloaded

    def _human() -> None:
        console = cli._console()
        console.print(f"demo run {data.get('run_id')} [{data.get('status')}] (seed={data.get('seed')})")
        vert = (data.get("verification") or {}).get("vertical") or {}
        if vert:
            console.print(
                f"  vertical: {vert.get('width')}x{vert.get('height')} @ {vert.get('fps')} fps, "
                f"mean_vol={vert.get('mean_volume_db')} dB, caption_cov={vert.get('caption_word_coverage')}"
            )
        if downloaded is not None:
            console.print(f"  saved vertical MP4 -> {downloaded}")

    cli_output.emit(payload, _human, args=args, quiet_value=str(data.get("run_id", "")))
    return cli_output.EXIT_OK


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().demo_capture_runs(limit=args.limit, offset=args.offset)
    except ClientError as exc:
        return _fail(exc)

    cli_output.emit_table(
        rows,
        ("run_id", "status", "seed", "title", "vertical", "landscape"),
        lambda r: (
            str(r.get("run_id", "")),
            str(r.get("status", "")),
            str(r.get("seed", "")),
            str(r.get("title", "")),
            "yes" if r.get("has_vertical_mp4") else "no",
            "yes" if r.get("has_landscape_mp4") else "no",
        ),
        title="Demo capture runs",
        empty_message="No demo capture runs yet; start one with `video-studio demo-capture run`.",
        id_key="run_id",
        args=args,
        raw_data=rows,
    )
    return cli_output.EXIT_OK


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().demo_capture_get_run(args.run_id)
    except ClientError as exc:
        return _fail(exc)

    def _human() -> None:
        t = Table(title=f"Demo capture {data.get('run_id')}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in ("run_id", "status", "seed", "title", "created_at", "finished_at"):
            t.add_row(key, str(data.get(key, "")))
        t.add_row("artifacts", ", ".join(data.get("artifacts") or ()))
        if data.get("error"):
            t.add_row("error", json.dumps(data["error"]))
        cli._console().print(t)

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("run_id", "")))
    return cli_output.EXIT_OK


def _timeline(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().demo_capture_timeline(args.run_id, variant=args.variant)
        saved_path: str | None = None
        if args.out:
            saved = _write_text_atomic(
                Path(args.out),
                json.dumps(data, indent=2) + "\n",
                overwrite=bool(args.yes),
            )
            saved_path = str(saved)
    except (ClientError, FileExistsError, OSError, ValueError) as exc:
        return _fail(exc)

    payload = dict(data)
    if saved_path is not None:
        payload["written_to"] = saved_path

    def _human() -> None:
        if saved_path is not None:
            cli._console().print(f"wrote {args.variant} timeline -> {saved_path}")
        else:
            cli._console().print(
                f"timeline {data.get('width')}x{data.get('height')} @ {data.get('fps')} fps, "
                f"{data.get('duration_ms')} ms, {len(data.get('assets') or ())} assets"
            )

    cli_output.emit(payload, _human, args=args, quiet_value=saved_path or str(data.get("duration_ms", "")))
    return cli_output.EXIT_OK


def _verify(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().demo_capture_verify(args.run_id)
    except ClientError as exc:
        return _fail(exc)

    def _human() -> None:
        vert = data.get("vertical") or {}
        cli._console().print(
            f"verify ok={data.get('ok')} run={data.get('run_id')} "
            f"vertical={vert.get('width')}x{vert.get('height')}@{vert.get('fps')}fps "
            f"mean_db={vert.get('mean_volume_db')} coverage={vert.get('caption_word_coverage')}"
        )

    cli_output.emit(data, _human, args=args, quiet_value=str(data.get("ok", "")))
    return cli_output.EXIT_OK


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser()
    try:
        if dest.exists() and not args.yes:
            raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
        saved = cli._client().demo_capture_download_artifact(args.run_id, args.artifact, dest)
    except (ClientError, FileExistsError, OSError, ValueError) as exc:
        return _fail(exc)

    payload = {
        "run_id": args.run_id,
        "artifact": args.artifact,
        "path": str(saved),
        "size_bytes": saved.stat().st_size if saved.is_file() else 0,
    }
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"saved {args.artifact} -> {saved} ({payload['size_bytes']} bytes)"),
        args=args,
        quiet_value=str(saved),
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    g = subcommands(
        sub,
        "demo-capture",
        help="Repeatable Playwright demo capture with synthetic data, provenance timelines, and 9:16 control framing",
    )

    p = g.add_parser("fixture", help="Build a deterministic synthetic demo fixture for a seed")
    p.add_argument("--seed", type=int, default=42, help="deterministic fixture seed (default: 42)")
    p.set_defaults(func=_fixture)

    p = g.add_parser("script", help="Generate a Playwright .mjs capture runner script from a synthetic plan")
    p.add_argument("--seed", type=int, default=42, help="deterministic fixture seed (default: 42)")
    p.add_argument("--plan-file", metavar="PATH", help="optional JSON DemoCapturePlan file")
    p.add_argument("--step-duration-ms", type=int, default=2000, help="default step duration in ms (default: 2000)")
    p.add_argument("-o", "--out", metavar="PATH", help="write generated .mjs script to PATH")
    p.add_argument("--yes", action="store_true", help="overwrite existing --out file without prompting")
    p.set_defaults(func=_script)

    p = g.add_parser("plan-crop", help="Compute control-tracked 1080x1920 vertical crop windows for target boxes")
    p.add_argument("--boxes-file", required=True, metavar="PATH", help="JSON array of {x, y, width, height} boxes")
    p.add_argument("--src-width", type=int, default=1920, help="source capture width (default: 1920)")
    p.add_argument("--src-height", type=int, default=1080, help="source capture height (default: 1080)")
    p.add_argument("--dst-width", type=int, default=1080, help="vertical output width (default: 1080)")
    p.add_argument("--dst-height", type=int, default=1920, help="vertical output height (default: 1920)")
    p.add_argument("--safe-margin", type=int, default=48, help="safe horizontal margin in px (default: 48)")
    p.set_defaults(func=_plan_crop)

    p = g.add_parser("run", help="Run a synthetic demo capture, verify narration/framing, and render MP4s")
    p.add_argument("--seed", type=int, default=42, help="deterministic fixture seed (default: 42)")
    p.add_argument("--plan-file", metavar="PATH", help="optional JSON DemoCapturePlan file")
    p.add_argument("--run-id", help="optional caller-chosen run slug")
    p.add_argument("--step-duration-ms", type=int, default=2000, help="default step duration in ms (default: 2000)")
    p.add_argument("--no-landscape", action="store_true", help="render only the 1080x1920 vertical MP4")
    p.add_argument("--safe-margin", type=int, default=48, help="safe horizontal margin in px (default: 48)")
    p.add_argument(
        "--download-vertical",
        "-o",
        metavar="PATH",
        help="download demo_vertical_1080x1920.mp4 to PATH after completion",
    )
    p.add_argument("--yes", action="store_true", help="overwrite existing --download-vertical target without prompting")
    p.set_defaults(func=_run)

    p = g.add_parser("list", help="List demo capture runs for the authenticated tenant")
    p.add_argument("--limit", type=int, default=50, help="max runs to return (default: 50)")
    p.add_argument("--offset", type=int, default=0, help="pagination offset (default: 0)")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Inspect one demo capture run, its artifacts, and verification summary")
    p.add_argument("run_id", help="demo capture run ID")
    p.set_defaults(func=_show)

    p = g.add_parser("timeline", help="Fetch the canonical Timeline JSON (with Asset Provenance) for a run")
    p.add_argument("run_id", help="demo capture run ID")
    p.add_argument("--variant", choices=VARIANTS, default="vertical", help="timeline variant (default: vertical)")
    p.add_argument("-o", "--out", metavar="PATH", help="write timeline JSON to PATH")
    p.add_argument("--yes", action="store_true", help="overwrite existing --out file without prompting")
    p.set_defaults(func=_timeline)

    p = g.add_parser("verify", help="Inspect the ffprobe, audio, caption, and control-framing verification report")
    p.add_argument("run_id", help="demo capture run ID")
    p.set_defaults(func=_verify)

    p = g.add_parser("download", help="Download a run artifact (MP4, diagnostic PNG, .mjs script, SRT, JSON)")
    p.add_argument("run_id", help="demo capture run ID")
    p.add_argument("artifact", help="artifact filename (e.g. demo_vertical_1080x1920.mp4, diagnostic_frame.png)")
    p.add_argument("-o", "--out", required=True, metavar="PATH", help="destination file path")
    p.add_argument("--yes", action="store_true", help="overwrite destination file if it exists")
    p.set_defaults(func=_download)
