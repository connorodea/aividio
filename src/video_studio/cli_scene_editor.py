"""`video-studio scene-editor list | reorder | replace | regenerate | edit | versions`:
Scene-level editor for finished video jobs via the HTTP API (VS-08-004).

Every command calls the real HTTP API via `cli._client()`, supports `--json` (one JSON document
on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY, and returns
semantic non-zero exit codes on error.
"""

from __future__ import annotations

import argparse
import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MOTION_CHOICES = ("none", "zoom_in", "zoom_out", "push_in", "pull_out", "pan_left", "pan_right", "parallax")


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


def _failed(exc: Exception, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc, args=args)


def _usage_error(message: str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    cli_output.emit_usage_error(message, json_mode=cli_output.is_machine_output(args))
    return cli_output.EXIT_USAGE


def _parse_order(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("--order must be a comma-separated list of scene indices, e.g. 2,0,1")
    order: list[int] = []
    for p in parts:
        try:
            idx = int(p)
        except ValueError as exc:
            raise ValueError(f"invalid scene index {p!r} in --order; expected non-negative integers") from exc
        if idx < 0:
            raise ValueError(f"scene index {idx} in --order must be >= 0")
        order.append(idx)
    if len(set(order)) != len(order):
        raise ValueError("--order must not contain duplicate scene indices")
    return order


def _load_ops_arg(raw: str) -> list[dict[str, Any]]:
    text = raw
    if raw.startswith("@"):
        path = Path(raw[1:]).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read --ops file {path}: {exc}") from exc
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"invalid JSON for --ops: {exc}") from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("ops"), list):
        parsed = parsed["ops"]
    if not isinstance(parsed, list) or not parsed or not all(isinstance(x, dict) for x in parsed):
        raise ValueError("--ops must be a non-empty JSON array of scene-edit op objects (or {'ops': [...]})")
    return parsed


def _submit_ops(args: argparse.Namespace, ops: list[dict[str, Any]]) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    idempotency_key = getattr(args, "idempotency_key", None)
    with _quiet_http(as_json):
        try:
            client = cli._client()
            job = client.edit_job_scenes(args.job_id, ops, idempotency_key=idempotency_key)
            if getattr(args, "wait", False):
                job = client.wait_for_job(job["id"])
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc, args)
    if as_json:
        _emit_json(job)
        return 0 if (not getattr(args, "wait", False) or job.get("status") == "succeeded") else 1
    console = cli._console()
    meta = ((job.get("options") or {}).get("scene_edit") or (job.get("result") or {}).get("scene_edit")) or {}
    ver = f" (v{meta['version_number']})" if meta.get("version_number") else ""
    console.print(
        f"[green]created[/] scene-edit child job [magenta]{job['id']}[/]{ver} "
        f"from {args.job_id} (status: [bold]{job.get('status')}[/])"
    )
    if meta.get("reused_asset_ids") is not None:
        console.print(
            f"  reused assets: {len(meta.get('reused_asset_ids') or [])}, "
            f"new assets: {len(meta.get('created_asset_ids') or [])}"
        )
    if not getattr(args, "wait", False):
        console.print(f"  follow it with `video-studio watch {job['id']}`")
    return 0 if (not getattr(args, "wait", False) or job.get("status") == "succeeded") else 1


def _list(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            payload = cli._client().job_scenes(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc, args)
    if as_json:
        _emit_json(payload)
        return 0
    console = cli._console()
    scenes = payload.get("scenes") or []
    table = Table(
        title=(
            f"Scenes for {payload.get('job_id', args.job_id)} "
            f"({payload.get('width')}x{payload.get('height')} @ {payload.get('fps')}fps, "
            f"{payload.get('duration_ms', 0) / 1000:.2f}s)"
        )
    )
    for col in ("#", "start", "duration", "kind", "asset_id", "motion", "captions"):
        table.add_column(col)
    for sc in scenes:
        caps = " / ".join(sc.get("captions") or [])
        table.add_row(
            str(sc.get("index")),
            f"{sc.get('start_ms', 0) / 1000:.2f}s",
            f"{sc.get('duration_ms', 0) / 1000:.2f}s",
            str(sc.get("kind", "")),
            str(sc.get("asset_id", "")),
            str(sc.get("motion", "")),
            caps[:64],
        )
    console.print(table)
    return 0


def _reorder(args: argparse.Namespace) -> int:
    try:
        order = _parse_order(args.order)
    except ValueError as exc:
        return _usage_error(str(exc), args)
    return _submit_ops(args, [{"op": "reorder", "order": order}])


def _replace(args: argparse.Namespace) -> int:
    if args.scene < 0:
        return _usage_error("--scene must be >= 0", args)
    op: dict[str, Any] = {"op": "replace", "scene_index": args.scene, "upload_id": args.upload_id}
    if args.motion is not None:
        op["motion"] = args.motion
    return _submit_ops(args, [op])


def _regenerate(args: argparse.Namespace) -> int:
    if args.scene < 0:
        return _usage_error("--scene must be >= 0", args)
    prompt = " ".join((args.prompt or "").split())
    if not prompt:
        return _usage_error("--prompt must not be empty", args)
    op: dict[str, Any] = {"op": "regenerate", "scene_index": args.scene, "prompt": prompt}
    if args.motion is not None:
        op["motion"] = args.motion
    return _submit_ops(args, [op])


def _edit(args: argparse.Namespace) -> int:
    try:
        ops = _load_ops_arg(args.ops)
    except ValueError as exc:
        return _usage_error(str(exc), args)
    return _submit_ops(args, ops)


def _versions(args: argparse.Namespace) -> int:
    import httpx
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    as_json = cli_output.is_json(args)
    with _quiet_http(as_json):
        try:
            payload = cli._client().job_versions(args.job_id)
        except (ClientError, httpx.HTTPError) as exc:
            return _failed(exc, args)
    if as_json:
        _emit_json(payload)
        return 0
    console = cli._console()
    verified = "verified" if payload.get("hash_chain_verified") else "unverified"
    table = Table(title=f"Versions for root {payload.get('root_job_id', args.job_id)} ({verified})")
    for col in ("ver", "job_id", "parent", "status", "reused", "new", "edits"):
        table.add_column(col)
    for v in payload.get("versions") or []:
        parent = str(v.get("parent_job_id") or "-")
        table.add_row(
            f"v{v.get('version_number')}",
            str(v.get("job_id", ""))[:8],
            parent[:8] if parent != "-" else "-",
            str(v.get("status", "")),
            str(len(v.get("reused_asset_ids") or [])),
            str(len(v.get("created_asset_ids") or [])),
            "; ".join(v.get("edit_summary") or [])[:60],
        )
    console.print(table)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "scene-editor",
        help="Edit scenes of a finished job: list, reorder, replace, regenerate, edit, versions",
    )

    p = g.add_parser("list", help="List ordered visual scenes, assets, timings, and captions for a finished job")
    p.add_argument("job_id", help="succeeded job UUID")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_list)

    p = g.add_parser("reorder", help="Reorder scenes into a new permutation as a child job reusing all assets")
    p.add_argument("job_id", help="succeeded job UUID")
    p.add_argument(
        "--order", required=True, metavar="IDX,IDX,...", help="comma-separated scene permutation (e.g. 2,0,1)"
    )
    p.add_argument("--wait", action="store_true", help="wait until the child render finishes")
    p.add_argument("--yes", action="store_true", help="non-interactive confirmation flag")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_reorder)

    p = g.add_parser("replace", help="Replace one scene's visual media with a tenant-owned ready upload")
    p.add_argument("job_id", help="succeeded job UUID")
    p.add_argument("--scene", required=True, type=int, metavar="INDEX", help="0-based scene index to replace")
    p.add_argument("--upload-id", required=True, metavar="UUID", help="ready image or video upload UUID")
    p.add_argument("--motion", choices=MOTION_CHOICES, help="optional camera motion override")
    p.add_argument("--wait", action="store_true", help="wait until the child render finishes")
    p.add_argument("--yes", action="store_true", help="non-interactive confirmation flag")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_replace)

    p = g.add_parser("regenerate", help="Regenerate one scene's visual media from a new prompt")
    p.add_argument("job_id", help="succeeded job UUID")
    p.add_argument("--scene", required=True, type=int, metavar="INDEX", help="0-based scene index to regenerate")
    p.add_argument("--prompt", required=True, help="new visual prompt for this scene")
    p.add_argument("--motion", choices=MOTION_CHOICES, help="optional camera motion override")
    p.add_argument("--wait", action="store_true", help="wait until the child render finishes")
    p.add_argument("--yes", action="store_true", help="non-interactive confirmation flag")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_regenerate)

    p = g.add_parser("edit", help="Apply an atomic batch of scene ops (JSON array or @file) as one child job")
    p.add_argument("job_id", help="succeeded job UUID")
    p.add_argument("--ops", required=True, metavar="JSON|@FILE", help="JSON array of ops or @path/to/ops.json")
    p.add_argument("--wait", action="store_true", help="wait until the child render finishes")
    p.add_argument("--yes", action="store_true", help="non-interactive confirmation flag")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_edit)

    p = g.add_parser("versions", help="Show the verified version lineage (v1..vK) for a job and its child edits")
    p.add_argument("job_id", help="any job UUID in the version chain")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_versions)
