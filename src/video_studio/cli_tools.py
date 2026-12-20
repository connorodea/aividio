"""`video-studio tools list | show <name> | run <name>` — single-purpose media tools over the HTTP API or `--local`."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _print_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _fail(exc: Exception | str) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)))


def _describe_local(tool) -> dict[str, Any]:
    ok, reason = tool.available()
    return {
        "name": tool.name,
        "category": tool.category,
        "summary": tool.summary,
        "inputs": dict(tool.inputs),
        "params_schema": dict(tool.params_schema),
        "license": tool.license,
        "needs_consent": bool(tool.needs_consent),
        "needs_rights": bool(tool.needs_rights),
        "available": bool(ok),
        "unavailable_reason": reason or "",
    }


def _coerce_param_value(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except ValueError:
        return raw


def _parse_params(raw_json: str | None, kv_items: list[str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if raw_json:
        text = raw_json.strip()
        if text.startswith("@"):
            src = Path(text[1:]).expanduser()
            try:
                text = src.read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(f"cannot read params file {src}: {exc}") from exc
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"invalid --params JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError("--params must be a JSON object")
        params.update(loaded)
    for item in kv_items:
        key, sep, val = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f"--param must be KEY=VALUE, got {item!r}")
        params[key] = _coerce_param_value(val)
    return params


def _parse_inputs(entries: list[str], declared_keys: list[str], *, require_any: bool = True) -> dict[str, str]:
    """Map `--in KEY=VAL` and bare `--in VAL` arguments to an input dict."""
    if not entries:
        if require_any:
            raise ValueError("at least one --in FILE|ASSET is required")
        return {}
    mapped: dict[str, str] = {}
    positional: list[str] = []
    for raw in entries:
        if "=" in raw and not raw.startswith(("http://", "https://")):
            key, _, val = raw.partition("=")
            key = key.strip()
            if key and "/" not in key and "\\" not in key and "." not in key:
                if key in mapped:
                    raise ValueError(f"duplicate input key {key!r}")
                mapped[key] = val
                continue
        positional.append(raw)

    remaining_keys = [k for k in declared_keys if k not in mapped]
    extra_idx = len(declared_keys) + 1
    for val in positional:
        if remaining_keys:
            key = remaining_keys.pop(0)
        else:
            prefix = declared_keys[0].rstrip("0123456789_") if declared_keys else "input"
            key = f"{prefix}_{extra_idx}"
            while key in mapped:
                extra_idx += 1
                key = f"{prefix}_{extra_idx}"
            extra_idx += 1
        mapped[key] = val
    return mapped


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def _list_cmd(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if args.local:
        from video_studio.tools.registry import TOOLS, get_tool

        rows = [_describe_local(get_tool(name)) for name in sorted(TOOLS)]
        if args.category:
            rows = [r for r in rows if r["category"] == args.category]
    else:
        try:
            rows = cli._client().tools_list(category=args.category)
        except ClientError as exc:
            return _fail(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        _print_json(rows)
        return 0

    from rich.table import Table

    table = Table(title=f"Media Tools ({len(rows)})")
    for col in ("name", "category", "available", "license", "summary"):
        table.add_column(col)
    for row in rows:
        avail = "[green]yes[/]" if row.get("available") else f"[red]no[/] ({row.get('unavailable_reason') or ''})"
        table.add_row(
            str(row["name"]),
            str(row["category"]),
            avail,
            str(row.get("license") or ""),
            str(row.get("summary") or ""),
        )
    cli._console().print(table)
    return 0


def _show_cmd(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if args.local:
        from video_studio.tools.registry import TOOLS, get_tool

        if args.name not in TOOLS:
            return _fail(f"unknown tool: {args.name}")
        info = _describe_local(get_tool(args.name))
    else:
        try:
            info = cli._client().tool_info(args.name)
        except ClientError as exc:
            return _fail(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        _print_json(info)
        return 0

    console = cli._console()
    console.print(f"[bold]{info['name']}[/] ({info['category']}) — {info['summary']}")
    console.print(f"available: {info['available']}  license: {info.get('license', '')}")
    if info.get("unavailable_reason"):
        console.print(f"reason: {info['unavailable_reason']}")
    console.print(f"inputs: {json.dumps(info.get('inputs') or {}, ensure_ascii=False)}")
    console.print("params_schema:")
    console.print_json(json.dumps(info.get("params_schema") or {}, ensure_ascii=False))
    return 0


def _place_local_outputs(produced: list[Path], out_target: Path) -> list[Path]:
    """Copy/move local tool outputs to `out_target` (single file path or output directory)."""
    if len(produced) == 1 and out_target.suffix and not out_target.is_dir():
        out_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(produced[0], out_target)
        return [out_target]
    out_target.mkdir(parents=True, exist_ok=True)
    placed: list[Path] = []
    for src in produced:
        dest = out_target / src.name
        shutil.copy2(src, dest)
        placed.append(dest)
    return placed


def _run_local(args: argparse.Namespace, params: dict[str, Any]) -> int:
    from video_studio import cli
    from video_studio.tools.base import ToolInputError
    from video_studio.tools.registry import TOOLS, get_tool

    if args.name not in TOOLS:
        return _fail(f"unknown tool: {args.name}")
    tool = get_tool(args.name)
    ok, reason = tool.available()
    if not ok:
        return _fail(f"tool '{args.name}' unavailable: {reason}")
    try:
        raw_inputs = _parse_inputs(args.inputs, list(tool.inputs), require_any=bool(tool.inputs))
    except ValueError as exc:
        return _fail(str(exc))

    input_paths = {k: Path(v).expanduser() for k, v in raw_inputs.items()}
    out_target = Path(args.out).expanduser() if args.out else Path("out") / args.name
    try:
        tool.validate(input_paths, params)
        with tempfile.TemporaryDirectory(prefix=f"vs-tool-{args.name}-") as tmp:
            result = tool.run(input_paths, params, Path(tmp))
            saved = _place_local_outputs(result.files, out_target)
    except (ToolInputError, OSError, RuntimeError, ValueError) as exc:
        return _fail(str(exc))

    payload = {
        "tool": args.name,
        "mode": "local",
        "files": [str(p) for p in saved],
        "data": result.data,
    }
    from video_studio import cli_output

    if cli_output.is_json(args):
        _print_json(payload)
    else:
        console = cli._console()
        console.print(f"[green]done[/] {args.name}: {', '.join(str(p) for p in saved)}")
        if result.data:
            console.print_json(json.dumps(result.data, ensure_ascii=False))
    return 0


def _run_remote(args: argparse.Namespace, params: dict[str, Any]) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        client = cli._client()
        has_bare = any("=" not in entry or entry.startswith(("http://", "https://")) for entry in args.inputs)
        declared_keys: list[str] = []
        require_any = True
        if has_bare or not args.inputs:
            info = client.tool_info(args.name)
            declared_keys = list((info.get("inputs") or {}).keys())
            require_any = bool(declared_keys)
        raw_inputs = _parse_inputs(args.inputs, declared_keys, require_any=require_any)

        input_refs: dict[str, str] = {}
        for key, val in raw_inputs.items():
            if val.startswith(("https://", "http://", "upload:", "asset:")) or _is_uuid(val):
                input_refs[key] = val
            else:
                local_path = Path(val).expanduser()
                if local_path.is_file():
                    uploaded = client.upload(local_path)
                    if uploaded.get("status") != "ready":
                        return _fail(f"upload for input '{key}' rejected: {uploaded.get('error') or uploaded}")
                    input_refs[key] = str(uploaded["id"])
                else:
                    input_refs[key] = val

        consent = None
        if args.consent_who or args.consent_scope:
            if not (args.consent_who and args.consent_scope):
                return _fail("provide both --consent-who and --consent-scope")
            consent = {
                "who": args.consent_who,
                "when": datetime.now(UTC).isoformat(),
                "scope": args.consent_scope,
            }

        job = client.run_tool(
            args.name,
            input_refs,
            params,
            idempotency_key=args.idempotency_key,
            consent_attestation=consent,
            rights_attestation=args.rights,
        )

        downloaded: dict[str, str] = {}
        if args.wait:
            job = client.wait_for_job(job["id"], timeout_s=args.timeout)
            if job.get("status") != "succeeded":
                err = job.get("error") or job.get("detail") or job.get("status")
                return _fail(f"tool job {job['id']} {job.get('status')}: {err}")
            if args.out:
                links = client.files(job["id"])
                out_target = Path(args.out).expanduser()
                if len(links) == 1 and out_target.suffix and not out_target.is_dir():
                    only_name, only_url = next(iter(links.items()))
                    client.download(only_url, out_target)
                    downloaded[only_name] = str(out_target)
                else:
                    out_target.mkdir(parents=True, exist_ok=True)
                    for fname, url in links.items():
                        dest = out_target / fname
                        client.download(url, dest)
                        downloaded[fname] = str(dest)
    except (ClientError, ValueError, OSError) as exc:
        return _fail(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        out_obj: Any = {**job, "downloaded": downloaded} if downloaded else job
        _print_json(out_obj)
        return 0

    console = cli._console()
    console.print(f"job [magenta]{job['id']}[/] ({job.get('status')}) — tool [bold]{args.name}[/]")
    if downloaded:
        for fname, path in downloaded.items():
            console.print(f"  saved {fname} -> {path}")
    elif job.get("result"):
        console.print_json(json.dumps(job["result"], ensure_ascii=False))
    return 0


def _run_cmd(args: argparse.Namespace) -> int:
    try:
        params = _parse_params(args.params, args.param)
    except ValueError as exc:
        return _fail(str(exc))
    if args.local:
        return _run_local(args, params)
    return _run_remote(args, params)


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "tools", help="Single-purpose media tools: list, show, run")

    p_list = g.add_parser("list", help="List available media tools")
    p_list.add_argument("--category", choices=("video", "audio", "image"), help="filter by tool category")
    p_list.add_argument("--local", action="store_true", help="inspect local in-process tool registry (no API)")
    p_list.add_argument("--json", action="store_true", help="print raw JSON array on stdout")
    p_list.set_defaults(func=_list_cmd)

    p_show = g.add_parser("show", help="Show a tool's accepted inputs and parameter JSON Schema")
    p_show.add_argument("name", help="tool name (e.g. video-trim)")
    p_show.add_argument("--local", action="store_true", help="inspect local in-process tool registry (no API)")
    p_show.add_argument("--json", action="store_true", help="print raw JSON object on stdout")
    p_show.set_defaults(func=_show_cmd)

    p_run = g.add_parser("run", help="Run a media tool via the API (or in-process with --local)")
    p_run.add_argument("name", help="tool name (e.g. video-trim)")
    p_run.add_argument(
        "--in",
        dest="inputs",
        action="append",
        default=[],
        metavar="FILE|KEY=FILE|ASSET",
        help="input file path, upload UUID, asset name, or https URL (repeatable)",
    )
    p_run.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="tool parameter override (JSON-parsed value or string; repeatable)",
    )
    p_run.add_argument("--params", metavar="JSON|@FILE", help="tool parameters as JSON object or @file.json")
    p_run.add_argument("-o", "--out", metavar="PATH", help="output file path or directory")
    p_run.add_argument("--wait", action="store_true", help="wait for the remote job to finish (and download if -o)")
    p_run.add_argument("--local", action="store_true", help="run the tool locally in-process (no API)")
    p_run.add_argument("--idempotency-key", help="idempotency key for remote job submission")
    p_run.add_argument("--timeout", type=float, default=300.0, help="wait timeout in seconds (default 300)")
    p_run.add_argument("--consent-who", help="person attesting consent (for consent-gated tools)")
    p_run.add_argument("--consent-scope", help="consent scope statement (for consent-gated tools)")
    p_run.add_argument("--rights", help="rights attestation statement (for rights-gated tools)")
    p_run.add_argument("--yes", action="store_true", help="non-interactive confirmation flag")
    p_run.add_argument("--json", action="store_true", help="print one JSON document on stdout")
    p_run.set_defaults(func=_run_cmd)
