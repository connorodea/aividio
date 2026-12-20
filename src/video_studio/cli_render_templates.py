"""`video-studio render-templates`: tenant-scoped parameterized RenderSpec ``{{merge}}`` templates CLI.

Subcommands:
  list      List saved render templates (GET /v1/render-templates)
  create    Create a new template from a RenderSpec blueprint JSON file (POST /v1/render-templates)
  show      Inspect one template and its typed variables (GET /v1/render-templates/{id})
  update    Update template metadata, blueprint, or variables (PATCH /v1/render-templates/{id})
  delete    Delete a template (DELETE /v1/render-templates/{id}; never prompts with --yes/--json/non-TTY)
  preview   Dry-run ``{{merge}}`` substitution and validate (POST /v1/render-templates/{id}/preview)
  render    Merge variables and enqueue a render job (POST /v1/render-templates/{id}/render)
  batch     Stamp JSON rows or CSV data into batch renders (POST /v1/render-templates/{id}/batch)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from video_studio.cli_renders import (
    MAX_LOCAL_SPEC_BYTES,
    TERMINAL_STATUSES,
    _download_render_output,
    _emit_json,
    _err,
    _print_job_summary,
    _read_spec_file,
)


def _read_text_file(arg: str) -> str:
    if arg == "-":
        raw = sys.stdin.buffer.read(MAX_LOCAL_SPEC_BYTES + 1)
        if len(raw) > MAX_LOCAL_SPEC_BYTES:
            raise ValueError(f"input on stdin exceeds {MAX_LOCAL_SPEC_BYTES} bytes")
    else:
        path = Path(arg)
        if not path.is_file():
            raise FileNotFoundError(f"file not found: {arg}")
        if path.stat().st_size > MAX_LOCAL_SPEC_BYTES:
            raise ValueError(f"file {arg} exceeds {MAX_LOCAL_SPEC_BYTES} bytes")
        raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"file must be valid UTF-8: {exc}") from exc


def _parse_var_value(raw: str) -> Any:
    """Parse ``KEY=VAL`` values: JSON scalars (bool/int/float) decode cleanly; everything else stays str."""
    stripped = raw.strip()
    if stripped in ("true", "false"):
        return stripped == "true"
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
            return parsed
    except ValueError:
        pass
    return raw


def _collect_merge_variables(args: argparse.Namespace) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if getattr(args, "vars_file", None):
        loaded = _read_spec_file(str(args.vars_file))
        if not isinstance(loaded, dict):
            raise ValueError("--vars-file must contain a JSON object")
        merged.update(loaded)
    if getattr(args, "vars_json", None):
        try:
            loaded = json.loads(args.vars_json)
        except ValueError as exc:
            raise ValueError(f"invalid --vars-json: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError("--vars-json must be a JSON object")
        merged.update(loaded)
    for entry in getattr(args, "var", None) or ():
        key, sep, val = entry.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"invalid --var {entry!r}; expected KEY=VALUE")
        merged[key.strip()] = _parse_var_value(val)
    for entry in getattr(args, "var_str", None) or ():
        key, sep, val = entry.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"invalid --var-str {entry!r}; expected KEY=VALUE")
        merged[key.strip()] = val
    return merged


def _load_var_specs(vars_file: str | None) -> list[dict[str, Any]] | None:
    if not vars_file:
        return None
    loaded = _read_spec_file(vars_file)
    if not isinstance(loaded, list):
        raise ValueError("--vars-file must contain a JSON array of variable declarations")
    return loaded


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().list_render_templates(limit=args.limit, offset=args.offset)
    if args.json:
        _emit_json(rows)
        return 0
    table = Table(title=f"Render templates ({len(rows)})")
    for col in ("id", "name", "version", "variables", "updated_at"):
        table.add_column(col)
    for tpl in rows:
        var_names = ", ".join(v.get("name", "") for v in (tpl.get("variables") or []))
        table.add_row(
            str(tpl.get("id", "")),
            str(tpl.get("name", "")),
            f"v{tpl.get('version', 1)}",
            var_names,
            str(tpl.get("updated_at", "")),
        )
    cli._console().print(table)
    return 0


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli

    spec_template = _read_spec_file(args.spec)
    if not isinstance(spec_template, dict):
        return _err("template spec file must contain a JSON object")
    variables = _load_var_specs(args.vars_file)
    tpl = cli._client().create_render_template(
        name=args.name,
        spec_template=spec_template,
        description=args.description,
        variables=variables,
    )
    if args.json:
        _emit_json(tpl)
        return 0
    cli._console().print(
        f"Created render template [bold]{tpl['name']}[/] (id={tpl['id']}, v{tpl.get('version', 1)}, "
        f"{len(tpl.get('variables') or [])} variable(s))"
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    tpl = cli._client().get_render_template(args.template_id)
    if args.json:
        _emit_json(tpl)
        return 0
    console = cli._console()
    table = Table(title=f"Render template {tpl['id']}", show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    for key in ("id", "name", "description", "version", "created_at", "updated_at"):
        if tpl.get(key) is not None:
            table.add_row(key, str(tpl[key]))
    console.print(table)
    variables = tpl.get("variables") or []
    if variables:
        vt = Table(title="Variables")
        for col in ("name", "type", "required", "default", "description"):
            vt.add_column(col)
        for v in variables:
            vt.add_row(
                str(v.get("name", "")),
                str(v.get("type", "string")),
                "yes" if v.get("required", True) else "no",
                "" if v.get("default") is None else str(v.get("default")),
                str(v.get("description") or ""),
            )
        console.print(vt)
    return 0


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli

    spec_template = None
    if args.spec is not None:
        spec_template = _read_spec_file(args.spec)
        if not isinstance(spec_template, dict):
            return _err("template spec file must contain a JSON object")
    variables = _load_var_specs(args.vars_file)
    if args.name is None and args.description is None and spec_template is None and variables is None:
        return _err("supply at least one of --name, --description, --spec, or --vars-file")
    tpl = cli._client().update_render_template(
        args.template_id,
        name=args.name,
        description=args.description,
        spec_template=spec_template,
        variables=variables,
    )
    if args.json:
        _emit_json(tpl)
        return 0
    cli._console().print(f"Updated render template [bold]{tpl['name']}[/] (id={tpl['id']}, v{tpl.get('version', 1)})")
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    if not (args.yes or args.json or not sys.stdin.isatty()):
        ans = input(f"Delete render template {args.template_id}? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            return _err("cancelled")
    cli._client().delete_render_template(args.template_id)
    if args.json:
        _emit_json({"deleted": True, "id": args.template_id})
        return 0
    cli._console().print(f"Deleted render template {args.template_id}")
    return 0


def _preview(args: argparse.Namespace) -> int:
    from video_studio import cli

    variables = _collect_merge_variables(args)
    res = cli._client().preview_render_template(args.template_id, variables)
    if args.json:
        _emit_json(res)
        return 0 if (res.get("validation") or {}).get("valid") else 7
    valid = bool((res.get("validation") or {}).get("valid"))
    cli._console().print(
        f"[{'green' if valid else 'red'}]{'VALID' if valid else 'INVALID'}[/] "
        f"template {res.get('template_id')} v{res.get('template_version')}"
    )
    return 0 if valid else 7


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli

    variables = _collect_merge_variables(args)
    client = cli._client()
    job = client.render_from_template(
        args.template_id,
        variables,
        idempotency_key=args.idempotency_key,
    )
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
    return 0


def _batch(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    fmt = args.format
    if fmt is None:
        if args.data != "-" and Path(args.data).suffix.lower() == ".csv":
            fmt = "csv"
        else:
            fmt = "json"

    rows: list[dict[str, Any]] | None = None
    csv_data: str | None = None
    if fmt == "csv":
        csv_data = _read_text_file(args.data)
    else:
        parsed = _read_spec_file(args.data)
        if not isinstance(parsed, list):
            return _err("JSON batch data must be a JSON array of variable objects")
        rows = parsed

    res = cli._client().batch_render_from_template(
        args.template_id,
        rows=rows,
        csv_data=csv_data,
        name=args.name,
        strict=bool(args.strict),
        idempotency_key=args.idempotency_key,
    )
    if args.json:
        _emit_json(res)
        return 0

    console = cli._console()
    queued = res.get("queued_count", 0)
    rejected = res.get("rejected_count", 0)
    table = Table(title=f"Template batch {res.get('id')} ({queued} queued, {rejected} rejected)")
    for col in ("row", "status", "job_id", "error"):
        table.add_column(col)
    for row in res.get("rows") or []:
        table.add_row(
            str(row.get("row", "")),
            str(row.get("status", "")),
            str(row.get("job_id") or ""),
            str(row.get("error") or ""),
        )
    console.print(table)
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
        "render-templates",
        help="Parameterized RenderSpec merge templates: list, create, show, update, delete, preview, render, batch",
    )

    p = g.add_parser("list", help="List this tenant's parameterized render templates")
    p.add_argument("--limit", type=int, default=50, help="maximum templates to return (1-100, default: 50)")
    p.add_argument("--offset", type=int, default=0, help="pagination offset (default: 0)")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_list))

    p = g.add_parser("create", help="Create a new parameterized render template from a blueprint JSON file")
    p.add_argument("spec", help="path to RenderSpec blueprint JSON file (or '-' for stdin)")
    p.add_argument("--name", required=True, help="unique template name within this tenant")
    p.add_argument("--description", help="optional template description")
    p.add_argument("--vars-file", help="optional JSON file declaring typed variables (array of variable specs)")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_create))

    p = g.add_parser("show", help="Show a render template and its typed variable definitions")
    p.add_argument("template_id", help="render template UUID")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_show))

    p = g.add_parser("update", help="Update a render template and bump its version")
    p.add_argument("template_id", help="render template UUID")
    p.add_argument("--name", help="new template name")
    p.add_argument("--description", help="new description")
    p.add_argument("--spec", help="path to updated RenderSpec blueprint JSON file (or '-' for stdin)")
    p.add_argument("--vars-file", help="path to updated JSON array of variable declarations")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_update))

    p = g.add_parser("delete", help="Delete a render template")
    p.add_argument("template_id", help="render template UUID")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation prompt")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_delete))

    for sub_name, sub_help in (
        ("preview", "Dry-run merge variable substitution and validate without queuing a job"),
        ("render", "Merge typed variables into a template and enqueue one deterministic render job"),
    ):
        p = g.add_parser(sub_name, help=sub_help)
        p.add_argument("template_id", help="render template UUID")
        p.add_argument("--var", action="append", default=[], metavar="KEY=VALUE", help="merge variable (repeatable)")
        p.add_argument(
            "--var-str",
            action="append",
            default=[],
            metavar="KEY=VALUE",
            help="merge variable forced as string (repeatable)",
        )
        p.add_argument("--vars-file", help="JSON file containing a variable object")
        p.add_argument("--vars-json", help="inline JSON object of variable values")
        if sub_name == "render":
            p.add_argument("--idempotency-key", help="idempotency key for safe retries (1-128 ASCII chars)")
            p.add_argument("--wait", action="store_true", help="poll until the render reaches a terminal state")
            p.add_argument("--timeout", type=float, default=600.0, help="wait timeout in seconds (default: 600)")
            p.add_argument("--download", type=Path, metavar="PATH", help="wait and download the rendered file to PATH")
            p.set_defaults(func=_dispatch(_render))
        else:
            p.set_defaults(func=_dispatch(_preview))
        p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")

    p = g.add_parser("batch", help="Stamp JSON rows or CSV data through a render template to enqueue batch renders")
    p.add_argument("template_id", help="render template UUID")
    p.add_argument("data", help="path to JSON rows array or CSV file (or '-' for stdin)")
    p.add_argument("--format", choices=("json", "csv"), help="input format (auto-detected from file extension)")
    p.add_argument("--name", help="optional batch display name")
    p.add_argument("--strict", action="store_true", help="fail the whole batch if any row fails validation")
    p.add_argument("--idempotency-key", help="idempotency key for safe batch retries (1-128 ASCII chars)")
    p.add_argument("--json", action="store_true", help="emit one JSON document on stdout")
    p.set_defaults(func=_dispatch(_batch))
