"""Local CLI for the native versioned design compiler and graphics renderer."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from video_studio.cli import subcommands
from video_studio.graphics.creative_files import load_design_file, read_bounded_file

if TYPE_CHECKING:
    from video_studio.graphics.creative_design import CreativeDesign, DesignValues


def _props_file(props: str | None) -> Path | None:
    if props is None or props.lstrip().startswith(("{", "[")):
        return None
    return Path(props.removeprefix("@"))


def _read_inputs(path: Path, props: str | None) -> tuple[CreativeDesign, DesignValues]:
    from video_studio.graphics.creative_design import MAX_VALUES_BYTES, DesignValues, parse_values

    design = load_design_file(path)
    if props is None:
        return design, DesignValues()
    file = _props_file(props)
    return design, parse_values(read_bounded_file(file, MAX_VALUES_BYTES, "props") if file is not None else props)


def _asset_files(entries: list[str]) -> dict[str, Path]:
    from video_studio.graphics.creative_spec import MAX_IMAGE_ASSETS

    if len(entries) > MAX_IMAGE_ASSETS:
        raise ValueError("too many active image assets")
    paths: dict[str, Path] = {}
    for entry in entries:
        name, sep, path = entry.partition("=")
        if not sep or not name or not path or name in paths:
            raise ValueError("each --asset must have a unique ID=FILE")
        paths[name] = Path(path)
    return paths


def _images(paths: dict[str, Path]) -> dict[str, bytes]:
    from video_studio.graphics.creative_spec import MAX_IMAGE_SOURCE_BYTES, MAX_TOTAL_IMAGE_SOURCE_BYTES

    images: dict[str, bytes] = {}
    for name, path in paths.items():
        images[name] = read_bounded_file(path, MAX_IMAGE_SOURCE_BYTES, "image asset")
        if sum(map(len, images.values())) > MAX_TOTAL_IMAGE_SOURCE_BYTES:
            raise ValueError("image assets exceed the total byte budget")
    return images


def _compositions(args: argparse.Namespace) -> None:
    from video_studio.graphics.creative_design import bind_design

    if args.props is not None and len(args.designs) != 1:
        raise ValueError("--props requires exactly one design")
    rows = []
    for path in args.designs:
        design, values = _read_inputs(path, args.props)
        composition, _ = bind_design(design, design.reference, values)
        rows.append(
            {
                "reference": design.reference.model_dump(),
                "width": composition.width,
                "height": composition.height,
                "fps": composition.fps,
                "frame_count": composition.frame_count,
            }
        )
    from video_studio import cli_output

    if args.quiet and not cli_output.is_json(args):
        print(" ".join(row["reference"]["design_id"] for row in rows))
    else:
        print(json.dumps(rows, ensure_ascii=False))


def _frame_ranges(selection: str, source_count: int) -> tuple[tuple[int, int], ...]:
    if len(selection) > 4096:
        raise ValueError("frame selection exceeds 4096 characters")
    ranges = []
    for item in selection.split(","):
        match = re.fullmatch(r"([0-9]+)(-([0-9]*))?", item.strip())
        if match is None:
            raise ValueError("use comma-separated frames and inclusive ranges such as 2,4-8,15-")
        start = int(match[1])
        end = source_count - 1 if match[3] == "" else int(match[3] or match[1])
        ranges.append((start, end))
    return tuple(ranges)


def _render(args: argparse.Namespace) -> None:
    from video_studio.graphics.creative_design import compile_design
    from video_studio.graphics.render import DEFAULT_TIMEOUT_S, MAX_TIMEOUT_S, render_scene

    if args.destination is not None and args.output is not None:
        raise ValueError("supply the output as a positional argument or --output")
    output = args.output if args.output is not None else args.destination
    if output is None:
        raise ValueError("an output file is required")
    still = args.creative_cmd == "still"
    suffix = output.suffix.lower()
    formats = {".png", ".jpg", ".jpeg"} if still else {".mp4"}
    if suffix not in formats:
        raise ValueError(f"output extension must be one of {', '.join(sorted(formats))}")
    if args.transparent and suffix != ".png":
        raise ValueError("--transparent requires PNG output")
    if not args.overwrite and os.path.lexists(output):
        raise FileExistsError(f"output already exists: {output}")
    if args.timeout_ms is not None and not 0 < args.timeout_ms <= int(MAX_TIMEOUT_S * 1000):
        raise ValueError(f"--timeout-ms must be between 1 and {int(MAX_TIMEOUT_S * 1000)}")

    assets = _asset_files(args.asset)
    props_file = _props_file(args.props)
    inputs = [args.design, *assets.values()]
    if props_file is not None:
        inputs.append(props_file)
    if output.exists() and any(path.exists() and output.samefile(path) for path in inputs):
        raise ValueError("output must differ from the design, props, and asset inputs")
    if args.overwrite and os.path.lexists(output) and (output.is_symlink() or not output.is_file()):
        raise ValueError("--overwrite requires a regular output file")

    design, values = _read_inputs(args.design, args.props)
    source_count = design.composition.frame_count
    frame = args.frame if still else None
    if frame is not None and frame < 0:
        frame += source_count
    ranges = None if args.frames is None else _frame_ranges(args.frames, source_count)
    spec = compile_design(
        design,
        design.reference,
        values,
        still_frame=frame,
        frame_ranges=ranges,
        resolved_images=_images(assets),
        transparent=args.transparent,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    timeout_s = DEFAULT_TIMEOUT_S if args.timeout_ms is None else args.timeout_ms / 1000
    with tempfile.TemporaryDirectory(prefix=".creative-", dir=output.parent) as directory:
        staging = Path(directory) / ("render" + suffix)
        receipt = render_scene(spec, staging, timeout_s=timeout_s)
        if args.overwrite:
            os.replace(staging, output)
        else:
            os.link(staging, output)
    result = {
        "path": str(output),
        "reference": design.reference.model_dump(),
        "frame": frame,
        "frame_count": receipt.frames,
        "width": receipt.width,
        "height": receipt.height,
        "fps": receipt.fps,
    }
    if ranges is not None:
        result["source_frame_ranges"] = ranges
    print(json.dumps(result, ensure_ascii=False))


def _run(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from video_studio.graphics.render import GraphicsRenderError

    try:
        if args.creative_cmd == "compositions":
            _compositions(args)
        elif args.creative_cmd == "batch":
            from video_studio.graphics.creative_batch import render_batch

            receipt = render_batch(
                args.design, args.data, args.destination, args.bind, _images(_asset_files(args.asset))
            )
            print(json.dumps(receipt, ensure_ascii=False))
        else:
            _render(args)
    except ValidationError as exc:
        error = "; ".join(
            f"{'.'.join(map(str, issue['loc']))}: {issue['type']}"
            for issue in exc.errors(include_input=False, include_context=False, include_url=False)[:3]
        )
    except (OSError, ValueError, GraphicsRenderError) as exc:
        error = str(exc)
    else:
        return 0
    print(f"creative {args.creative_cmd}: {error}", file=sys.stderr)
    return 1


def register(sub: argparse._SubParsersAction) -> None:
    creative = subcommands(sub, "creative", help="Inspect and render native creative designs")
    compositions = creative.add_parser("compositions", help="List metadata for local design JSON files")
    compositions.add_argument("designs", nargs="+", type=Path)
    compositions.add_argument("--props", help="Typed JSON overrides or @FILE")
    compositions.add_argument("-q", "--quiet", action="store_true", help="Print only space-separated design IDs")
    compositions.set_defaults(func=_run)
    batch = creative.add_parser("batch", help="Render one MP4 per CSV or JSON row using one saved design")
    batch.add_argument("design", type=Path)
    batch.add_argument("data", type=Path)
    batch.add_argument("destination", type=Path, help="New output directory")
    batch.add_argument("--bind", action="append", default=[], metavar="SLOT=COLUMN", help="Bind a template text slot")
    batch.add_argument("--asset", action="append", default=[], metavar="ID=FILE")
    batch.set_defaults(func=_run)
    for name, help_text in (("render", "Render a graphics MP4"), ("still", "Render one PNG or JPEG frame")):
        command = creative.add_parser(name, help=help_text)
        command.add_argument("design", type=Path)
        command.add_argument("destination", nargs="?", type=Path)
        command.add_argument("--output", type=Path)
        command.add_argument("--props", help="Typed JSON overrides or @FILE")
        command.add_argument("--asset", action="append", default=[], metavar="ID=FILE", help="Bind a local raster file")
        command.add_argument("--overwrite", action=argparse.BooleanOptionalAction, default=False)
        command.add_argument("--timeout-ms", type=int, help="Whole render timeout in milliseconds")
        if name == "still":
            command.set_defaults(frames=None)
            command.add_argument(
                "--frame", type=int, default=0, help="Zero-based frame, negative indexes count from end"
            )
            command.add_argument("--transparent", action="store_true", help="Keep PNG alpha")
        else:
            command.add_argument("--frames", help="Comma-separated zero-based frames and inclusive ranges")
            command.set_defaults(frame=None, transparent=False)
        command.set_defaults(func=_run)
    remote = creative.add_parser("remote", help="Queue and manage renders on the connected Studio server")
    calls = remote.add_subparsers(dest="remote_cmd", required=True, metavar="COMMAND")
    for name, help_text in (("render", "Queue a saved design render"), ("batch", "Queue a CSV or JSON render batch")):
        command = calls.add_parser(name, help=help_text)
        command.add_argument("request", type=Path, help="JSON request body file")
        command.add_argument("--idempotency-key", required=True, help="Reuse this key to retry the same request")
        command.add_argument("--wait", action="store_true", help="Poll until finished and report progress")
        command.add_argument("--poll-interval", type=float, default=2.0, help="Seconds between polls with --wait")
        command.add_argument("--timeout", type=float, default=3600.0, help="Maximum seconds to wait with --wait")
        command.add_argument("--json", action="store_true", help="Machine JSON output (JSON lines with --wait)")
        command.set_defaults(func=_submit_remote)
    command = calls.add_parser("estimate", help="Validate render inputs and report dimensions and quota time")
    command.add_argument("request", type=Path, help="JSON render request body file")
    command.add_argument("--json", action="store_true", help="Machine JSON output")
    command.set_defaults(func=_submit_remote)
    command = calls.add_parser("upload", help="Publish an immutable creative element revision")
    command.add_argument("manifest", type=Path, help="ElementManifest JSON file")
    command.add_argument("--json", action="store_true", help="Machine JSON output")
    command.set_defaults(func=_upload_remote)
    command = calls.add_parser("resolve", help="Resolve a saved element revision with typed value overrides")
    command.add_argument("library_id")
    command.add_argument("design_id")
    command.add_argument("revision", type=int)
    command.add_argument("--request", type=Path, help="ResolveRequest JSON file ({sha256, values})")
    command.add_argument("--sha256", help="Pinned 64-char hex digest of the design revision")
    command.add_argument("--values", help="DesignValues JSON overrides or @FILE")
    command.add_argument("--json", action="store_true", help="Machine JSON output")
    command.set_defaults(func=_resolve_remote)
    command = calls.add_parser("elements", help="List saved design revisions")
    command.add_argument("--library-id")
    command.add_argument("--offset", type=int, default=0)
    command.add_argument("--limit", type=int, default=25)
    command.add_argument("--json", action="store_true", help="Machine JSON output")
    command.set_defaults(func=_elements_remote)
    command = calls.add_parser("element", help="Fetch one saved design revision")
    command.add_argument("library_id")
    command.add_argument("design_id")
    command.add_argument("revision", type=int)
    command.add_argument("--json", action="store_true", help="Machine JSON output")
    command.set_defaults(func=_element_remote)
    command = calls.add_parser("batches", help="List your creative render batches")
    command.add_argument("--limit", type=int, default=20)
    command.add_argument("--before", help="Show batches created before this ISO timestamp")
    command.add_argument("--json", action="store_true", help="Machine JSON output")
    command.set_defaults(func=_list_remote)
    for name, help_text in (("status", "Show each row and its job status"), ("cancel", "Cancel unfinished batch jobs")):
        command = calls.add_parser(name, help=help_text)
        command.add_argument("batch_id")
        command.add_argument("--json", action="store_true", help="Machine JSON output")
        command.set_defaults(func=_batch_remote)


def _wait_remote_render(client, initial: dict, *, poll_s: float, timeout_s: float, json_lines: bool) -> int:
    from video_studio import cli

    deadline = cli.time.monotonic() + timeout_s
    job = initial
    last_key: tuple | None = None
    while True:
        status = job.get("status")
        stage = job.get("stage")
        progress = job.get("progress")
        detail = job.get("detail")
        key = (status, stage, progress, detail)
        if status in cli.TERMINAL:
            if json_lines:
                print(json.dumps({"event": "final", **job}, ensure_ascii=False), flush=True)
            else:
                print(json.dumps(job, ensure_ascii=False), flush=True)
            if status != "succeeded":
                reason = job.get("error") or detail or ""
                print(f"error: creative render {job.get('id')} {status}: {reason}".rstrip(": "), file=sys.stderr)
                return 1
            return 0
        if key != last_key:
            last_key = key
            if json_lines:
                print(json.dumps({"event": "progress", **job}, ensure_ascii=False), flush=True)
            else:
                pct = f"{float(progress):.0%}" if isinstance(progress, int | float) else ""
                stage_part = f" [{stage}]" if stage else ""
                print(f"render {job.get('id')}: {status} {pct}{stage_part}".strip(), file=sys.stderr, flush=True)
        if cli.time.monotonic() >= deadline:
            if json_lines:
                print(json.dumps({"event": "timeout", **job}, ensure_ascii=False), flush=True)
            print(f"error: creative render {job.get('id')} timed out after {timeout_s:g}s", file=sys.stderr)
            return 1
        cli.time.sleep(poll_s)
        job = client.job(str(job["id"]))


def _wait_remote_batch(client, initial: dict, *, poll_s: float, timeout_s: float, json_lines: bool) -> int:
    from video_studio import cli

    deadline = cli.time.monotonic() + timeout_s
    batch = initial
    last_key: tuple | None = None
    while True:
        status = batch.get("status")
        counts = batch.get("counts") or {}
        done = status == "completed" or (counts.get("queued", 0) == 0 and counts.get("running", 0) == 0)
        key = (status, tuple(sorted(counts.items())))
        if done:
            if json_lines:
                print(json.dumps({"event": "final", **batch}, ensure_ascii=False), flush=True)
            else:
                print(json.dumps(batch, ensure_ascii=False), flush=True)
            failed = int(counts.get("failed", 0))
            cancelled = int(counts.get("cancelled", 0))
            if failed or cancelled:
                print(
                    f"error: creative batch {batch.get('id')} finished with {failed} failed, {cancelled} cancelled",
                    file=sys.stderr,
                )
                return 1
            return 0
        if key != last_key:
            last_key = key
            if json_lines:
                event = {
                    "event": "progress",
                    "id": batch.get("id"),
                    "status": status,
                    "row_count": batch.get("row_count"),
                    "counts": counts,
                }
                print(json.dumps(event, ensure_ascii=False), flush=True)
            else:
                summary = " ".join(f"{k}={v}" for k, v in counts.items() if v)
                print(f"batch {batch.get('id')}: {status} ({summary})", file=sys.stderr, flush=True)
        if cli.time.monotonic() >= deadline:
            if json_lines:
                print(
                    json.dumps(
                        {"event": "timeout", "id": batch.get("id"), "status": status, "counts": counts},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            print(f"error: creative batch {batch.get('id')} timed out after {timeout_s:g}s", file=sys.stderr)
            return 1
        cli.time.sleep(poll_s)
        batch = client.creative_batch(str(batch["id"]))


def _fail_remote(message: str) -> int:
    from video_studio import cli_output

    if cli_output.is_json():
        return cli_output.emit_error(RuntimeError(message), json_mode=True)
    print(f"error: {message}", file=sys.stderr)
    return 1


def _submit_remote(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.graphics.creative_design import MAX_BATCH_BYTES, MAX_RENDER_REQUEST_BYTES, parse_json_object

    batch = args.remote_cmd == "batch"
    limit = MAX_BATCH_BYTES if batch else MAX_RENDER_REQUEST_BYTES
    try:
        request = parse_json_object(read_bounded_file(args.request, limit, "render request"), limit)
    except (OSError, ValueError) as exc:
        return _fail_remote(str(exc))
    client = cli._client()
    if args.remote_cmd == "estimate":
        result = client.estimate_creative_render(request)
        cli_output.emit_json(result)
        return 0
    submit = client.submit_creative_batch if batch else client.submit_creative_render
    result = submit(request, idempotency_key=args.idempotency_key)
    if args.wait:
        if args.poll_interval < 0 or args.timeout <= 0:
            return _fail_remote("--poll-interval must be >= 0 and --timeout must be > 0")
        if batch:
            return _wait_remote_batch(
                client, result, poll_s=args.poll_interval, timeout_s=args.timeout, json_lines=cli_output.is_json(args)
            )
        return _wait_remote_render(
            client, result, poll_s=args.poll_interval, timeout_s=args.timeout, json_lines=cli_output.is_json(args)
        )
    cli_output.emit_json(result)
    return 0


def _upload_remote(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.graphics.creative_design import parse_json_object
    from video_studio.graphics.creative_spec import MAX_SPEC_BYTES

    limit = MAX_SPEC_BYTES + 32 * 1024
    try:
        manifest = parse_json_object(read_bounded_file(args.manifest, limit, "element manifest"), limit)
    except (OSError, ValueError) as exc:
        return _fail_remote(str(exc))
    result = cli._client().upload_creative_element(manifest)
    cli_output.emit_json(result)
    return 0


def _resolve_remote(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.graphics.creative_design import MAX_VALUES_BYTES, parse_json_object

    try:
        if args.request is not None:
            if args.sha256 is not None or args.values is not None:
                raise ValueError("use either --request or --sha256/--values, not both")
            body = parse_json_object(
                read_bounded_file(args.request, MAX_VALUES_BYTES, "resolve request"), MAX_VALUES_BYTES
            )
        else:
            if not args.sha256:
                raise ValueError("provide --sha256 or --request FILE")
            body: dict = {"sha256": args.sha256}
            if args.values is not None:
                vfile = _props_file(args.values)
                raw = read_bounded_file(vfile, MAX_VALUES_BYTES, "values") if vfile is not None else args.values
                body["values"] = parse_json_object(raw, MAX_VALUES_BYTES)
    except (OSError, ValueError) as exc:
        return _fail_remote(str(exc))
    result = cli._client().resolve_creative_element(args.library_id, args.design_id, args.revision, body)
    cli_output.emit_json(result)
    return 0


def _elements_remote(args: argparse.Namespace) -> int:
    from video_studio import cli

    result = cli._client().creative_elements(args.library_id, offset=args.offset, limit=args.limit)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _element_remote(args: argparse.Namespace) -> int:
    from video_studio import cli

    result = cli._client().creative_element(args.library_id, args.design_id, args.revision)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _list_remote(args: argparse.Namespace) -> int:
    from video_studio import cli

    print(json.dumps(cli._client().creative_batches(limit=args.limit, before=args.before), ensure_ascii=False))
    return 0


def _batch_remote(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    call = client.cancel_creative_batch if args.remote_cmd == "cancel" else client.creative_batch
    print(json.dumps(call(args.batch_id), ensure_ascii=False))
    return 0
