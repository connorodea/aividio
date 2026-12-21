"""Core HTTP API CLI parity commands (`video-studio presets`, `scripts`, `jobs edit|translate`, `batches show`,
`voicebox`, `billing`, `clips suggest`, `estimate`).

Every command talks to the HTTP API through `cli._client()`, supports `--json` (one JSON document on stdout,
nothing else), never prompts when `--yes` / `--no-input` / non-TTY, and returns non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import webbrowser
from pathlib import Path
from typing import Any


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _err(message: str, code: int = 1) -> int:
    from video_studio import cli_output

    if cli_output.is_json():
        cli_output.emit_error(
            RuntimeError(message),
            json_mode=True,
            code="usage_error" if code == cli_output.EXIT_USAGE else "error",
        )
        return code
    print(f"error: {message}", file=sys.stderr)
    return code


def _is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _confirm_action(console, question: str, *, yes: bool, no_input: bool) -> bool:
    from video_studio import cli, cli_output

    if yes:
        return True
    if no_input or cli_output.current_context().explicit_no_input:
        cli_output.require_interactive("confirmation required; pass --yes in non-interactive mode")
    if not sys.stdin.isatty():
        _err("confirmation required; pass --yes in non-interactive mode", 1)
        return False
    return cli.confirm_delete(console, question, False)


def _load_json_arg(raw: str, label: str) -> Any:
    text = raw.strip()
    if not text:
        raise ValueError(f"{label} cannot be empty")
    if text.startswith("@"):
        path = Path(text[1:]).expanduser()
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read {label} file {path}: {exc}") from exc
    elif text.startswith(("{", "[")):
        content = text
    else:
        path = Path(text).expanduser()
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read {label} file {path}: {exc}") from exc
    try:
        return json.loads(content)
    except ValueError as exc:
        raise ValueError(f"invalid JSON for {label}: {exc}") from exc


def _maybe_open_browser(url: str, *, open_browser: bool, no_input: bool, as_json: bool) -> bool:
    from video_studio import cli_output

    if (
        not open_browser
        or no_input
        or as_json
        or cli_output.is_json()
        or cli_output.current_context().explicit_no_input
        or not _is_interactive_tty()
    ):
        return False
    return bool(webbrowser.open(url))


# ---------- presets (GET/POST/PATCH/DELETE /v1/presets) ----------


def _build_preset_config(args: argparse.Namespace) -> dict[str, Any] | None:
    cfg: dict[str, Any] = {}
    has_any = False
    if getattr(args, "config", None) is not None:
        loaded = _load_json_arg(args.config, "--config")
        if not isinstance(loaded, dict):
            raise ValueError("--config must be a JSON object")
        cfg.update(loaded)
        has_any = True

    scalar_fields = (
        ("template", "template"),
        ("voice", "voice"),
        ("speed", "speed"),
        ("visuals", "visuals"),
        ("visual_style", "visual_style"),
        ("quality_tier", "quality_tier"),
        ("transition", "transition"),
        ("effects", "effects"),
        ("music", "music"),
        ("caption_style", "caption_style"),
        ("caption_font", "caption_font"),
        ("caption_emoji", "caption_emoji"),
        ("logo_url", "logo_url"),
    )
    for attr, key in scalar_fields:
        val = getattr(args, attr, None)
        if val is not None:
            cfg[key] = val
            has_any = True

    primary = getattr(args, "primary_color", None)
    accent = getattr(args, "accent_color", None)
    if primary is not None or accent is not None:
        colors = dict(cfg.get("colors") or {})
        if primary is not None:
            colors["primary"] = primary
        if accent is not None:
            colors["accent"] = accent
        cfg["colors"] = colors
        has_any = True

    return cfg if has_any else None


def _presets_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().presets(kind=args.kind)
    if args.json:
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("no presets yet: create one with `video-studio presets create NAME`")
        return 0
    t = Table(title="Presets")
    for col in ("id", "kind", "name", "config", "updated"):
        t.add_column(col, overflow="fold")
    for row in rows:
        t.add_row(
            str(row["id"]),
            str(row["kind"]),
            str(row["name"]),
            json.dumps(row.get("config") or {}, ensure_ascii=False),
            str(row.get("updated_at") or "")[:19].replace("T", " "),
        )
    console.print(t)
    return 0


def _presets_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    row = cli._client().preset(args.preset_id)
    if args.json:
        _emit_json(row)
        return 0
    console = cli._console()
    t = Table(title=f"Preset {row['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value", overflow="fold")
    for key in ("id", "kind", "name", "created_at", "updated_at"):
        t.add_row(key, str(row.get(key) or ""))
    t.add_row("config", json.dumps(row.get("config") or {}, indent=2, ensure_ascii=False))
    console.print(t)
    return 0


def _presets_create(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        cfg = _build_preset_config(args) or {}
    except ValueError as exc:
        return _err(str(exc), 2)
    row = cli._client().create_preset(args.kind, args.name, cfg)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"created {row['kind']} [magenta]{row['id']}[/] ({row['name']})")
    return 0


def _presets_update(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        cfg = _build_preset_config(args)
    except ValueError as exc:
        return _err(str(exc), 2)
    if args.name is None and cfg is None:
        return _err("nothing to update: provide --name, --config, or at least one config option", 2)
    row = cli._client().update_preset(args.preset_id, name=args.name, config=cfg)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"updated {row['kind']} [magenta]{row['id']}[/] ({row['name']})")
    return 0


def _presets_delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    question = f"Delete preset {args.preset_id[:8]}? Existing jobs keep their copied values."
    if not _confirm_action(console, question, yes=args.yes, no_input=args.no_input):
        return 1
    row = cli._client().delete_preset(args.preset_id)
    if args.json:
        _emit_json(row)
        return 0
    console.print(f"deleted {row['kind']} {row['id']} ({row['name']})")
    return 0


def _add_preset_config_args(p: argparse.ArgumentParser) -> None:
    from video_studio import cli

    p.add_argument("--config", help="JSON object or @FILE with preset/brand_kit config")
    p.add_argument("--template", help="template id (preset only)")
    cli._add_voice_args(p)
    cli._add_visuals_arg(p)
    p.add_argument("--transition", help="scene transition id (preset only)")
    p.add_argument("--effects", action=argparse.BooleanOptionalAction, default=None, help="effects pack on/off")
    p.add_argument("--music", help="music track id or 'none' (preset only)")
    cli._add_caption_args(p)
    p.add_argument("--primary-color", help="primary hex color, e.g. #1a2b3c (brand_kit only)")
    p.add_argument("--accent-color", help="accent hex color, e.g. #ff9900 (brand_kit only)")
    p.add_argument("--logo-url", help="HTTPS logo URL (brand_kit only)")


# ---------- scripts (POST /v1/scripts) ----------


def _scripts_create(args: argparse.Namespace) -> int:
    from video_studio import cli

    script: str | None = None
    if args.script_file:
        script = cli.read_script_file(args.script_file)
    elif args.script is not None:
        script = args.script
    out = cli._client().create_script(args.topic, script=script)
    if args.json:
        _emit_json(out)
        return 0
    console = cli._console()
    console.print(f"[bold]{out['title']}[/]  [dim](provider: {out['provider']})[/]")
    for i, sentence in enumerate(out.get("sentences") or [], 1):
        console.print(f"  {i}. {sentence}", markup=False, highlight=False)
    return 0


# ---------- jobs edit / translate / list ----------


def _parse_caption_edit(spec: str) -> dict[str, Any]:
    idx_str, sep, text = spec.partition("=")
    if not sep or not idx_str.strip().isdigit():
        raise ValueError(f"invalid --caption {spec!r}; use INDEX=TEXT (e.g. 0='New line')")
    return {"index": int(idx_str.strip()), "text": text}


def _jobs_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().jobs(limit=args.limit, before=args.before)
    if args.json:
        _emit_json(rows)
        return 0
    console = cli._console()
    t = Table(title=f"Jobs ({len(rows)})")
    for col in ("id", "status", "progress", "topic", "created", "duration"):
        t.add_column(col)
    colors = {"succeeded": "green", "failed": "red", "cancelled": "yellow", "running": "cyan"}
    for j in rows:
        dur = f"{j['result']['duration_ms'] / 1000:.1f}s" if j.get("result") else ""
        t.add_row(
            j["id"][:8],
            f"[{colors.get(j['status'], 'white')}]{j['status']}[/]",
            f"{j['progress']:.0%}",
            j["topic"][:40],
            j["created_at"][:19].replace("T", " "),
            dur,
        )
    console.print(t)
    return 0


def _jobs_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    c = cli._client()
    job = c.job(args.job_id)
    if args.download:
        if job.get("status") != "succeeded":
            msg = f"job is {job.get('status')}: {job.get('error') or job.get('detail') or ''}".rstrip(": ")
            if cli_output.is_json(args):
                return cli_output.emit_error(RuntimeError(msg), args=args, code="job_not_succeeded")
            cli._console().print(msg)
            return 1
        files = cli._download_files(c, job, Path(args.out))
        payload: dict[str, Any] = {**job, "files": {name: str(path) for name, path in files.items()}}
    else:
        payload = job

    def _render_human() -> None:
        t = Table(title=f"Job {job['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value", overflow="fold")
        for key in (
            "id",
            "kind",
            "topic",
            "template",
            "status",
            "stage",
            "progress",
            "detail",
            "error",
            "created_at",
            "started_at",
            "finished_at",
        ):
            if key in job and job[key] is not None:
                val = f"{job[key]:.0%}" if key == "progress" else str(job[key])
                t.add_row(key, val)
        if job.get("result") is not None:
            t.add_row("result", json.dumps(job["result"], ensure_ascii=False))
        if payload.get("files"):
            t.add_row("files", json.dumps(payload["files"], ensure_ascii=False))
        cli._console().print(t)

    cli_output.emit(payload, _render_human, args=args, quiet_value=str(job["id"]))
    return 0


def _jobs_edit(args: argparse.Namespace) -> int:
    from video_studio import cli

    captions: list[dict[str, Any]] = []
    caption_style: dict[str, Any] | None = None
    try:
        if args.edits_file:
            payload = _load_json_arg(args.edits_file, "--edits-file")
            if not isinstance(payload, dict):
                raise ValueError("--edits-file must contain a JSON object with a 'captions' list")
            if not isinstance(payload.get("captions"), list):
                raise ValueError("--edits-file must contain a 'captions' list")
            captions.extend(payload["captions"])
            if payload.get("caption_style") is not None:
                caption_style = payload["caption_style"]
        for spec in args.caption or []:
            captions.append(_parse_caption_edit(spec))
        for raw in args.caption_json or []:
            item = _load_json_arg(raw, "--caption-json")
            if not isinstance(item, dict):
                raise ValueError("--caption-json must be a JSON object")
            captions.append(item)
        if args.caption_style is not None:
            loaded_style = _load_json_arg(args.caption_style, "--caption-style")
            if not isinstance(loaded_style, dict):
                raise ValueError("--caption-style must be a JSON object")
            caption_style = loaded_style
    except ValueError as exc:
        return _err(str(exc), 2)

    if not captions:
        return _err("provide at least one caption edit via --caption, --caption-json, or --edits-file", 2)

    c = cli._client()
    job = c.edit(args.job_id, captions, caption_style=caption_style)
    if args.json:
        if args.watch:
            job = c.wait_for_job(job["id"])
        _emit_json(job)
        return 0 if (not args.watch or job.get("status") == "succeeded") else 1
    console = cli._console()
    console.print(f"created edit job [magenta]{job['id']}[/] from {args.job_id}")
    if args.watch:
        return cli.finish_job(c, job["id"], console, Path(args.out), args.open)
    console.print(f"follow it with `video-studio watch {job['id']}`")
    return 0


def _read_translation_captions(path_str: str) -> list[str]:
    path = Path(path_str).expanduser()
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read captions file {path}: {exc}") from exc
    stripped = raw.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid JSON captions file {path}: {exc}") from exc
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("JSON captions file must be an array of strings")
        return parsed
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"captions file {path} has no lines")
    return lines


def _jobs_translate(args: argparse.Namespace) -> int:
    from video_studio import cli

    captions: list[str] | None = None
    try:
        if args.captions_file and args.caption:
            raise ValueError("pass either --captions-file or --caption, not both")
        if args.captions_file:
            captions = _read_translation_captions(args.captions_file)
        elif args.caption:
            captions = list(args.caption)
    except ValueError as exc:
        return _err(str(exc), 2)

    c = cli._client()
    job = c.translate_job(args.job_id, args.language, captions=captions, hook=args.hook)
    if args.json:
        if args.watch:
            job = c.wait_for_job(job["id"])
        _emit_json(job)
        return 0 if (not args.watch or job.get("status") == "succeeded") else 1
    console = cli._console()
    console.print(f"created translation job [magenta]{job['id']}[/] ({args.language}) from {args.job_id}")
    if args.watch:
        return cli.finish_job(c, job["id"], console, Path(args.out), args.open)
    console.print(f"follow it with `video-studio watch {job['id']}`")
    return 0


# ---------- batches show (GET /v1/batches/{batch_id}) ----------


def _batches_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    batch = cli._client().batch(args.batch_id)
    if args.json:
        _emit_json(batch)
        return 0
    console = cli._console()
    counts = batch.get("counts") or {}
    summary = ", ".join(f"{k}={v}" for k, v in counts.items() if v)
    console.print(
        f"batch [magenta]{batch['id']}[/]  [bold]{batch.get('name', '')}[/]  "
        f"template={batch.get('template', '')}  progress={batch.get('progress', 0):.0%}"
        + (f"  ({summary})" if summary else "")
    )
    t = Table(title=f"Batch jobs ({len(batch.get('jobs') or [])})")
    for col in ("id", "status", "progress", "stage", "topic", "error"):
        t.add_column(col, overflow="fold")
    for j in batch.get("jobs") or []:
        t.add_row(
            str(j["id"])[:8],
            str(j.get("status") or ""),
            f"{j.get('progress', 0):.0%}",
            str(j.get("stage") or ""),
            str(j.get("topic") or "")[:40],
            str(j.get("error") or "")[:60],
        )
    console.print(t)
    return 0


# ---------- voicebox (GET/PUT/DELETE /v1/integrations/voicebox, POST /v1/integrations/voicebox/test) ----------


def _voicebox_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    info = cli._client().voicebox()
    if args.json:
        _emit_json(info)
        return 0
    t = Table(title="Voicebox integration", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    t.add_row("base_url", str(info.get("base_url") or ""))
    t.add_row("has_token", "yes" if info.get("has_token") else "no")
    t.add_row("created_at", str(info.get("created_at") or ""))
    t.add_row("updated_at", str(info.get("updated_at") or ""))
    cli._console().print(t)
    return 0


def _voicebox_set(args: argparse.Namespace) -> int:
    from video_studio import cli

    token: str | None = args.token
    if args.token_env:
        token = os.environ.get(args.token_env)
        if not token:
            return _err(f"environment variable {args.token_env} is not set or empty", 2)
    info = cli._client().set_voicebox(args.base_url, token=token, clear_token=args.clear_token)
    if args.json:
        _emit_json(info)
        return 0
    tok = "set" if info.get("has_token") else "none"
    cli._console().print(f"voicebox connected: {info['base_url']} (token: {tok})")
    return 0


def _voicebox_delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    question = "Disconnect your Voicebox server? Future jobs will not be able to use voicebox: profiles."
    if not _confirm_action(console, question, yes=args.yes, no_input=args.no_input):
        return 1
    cli._client().delete_voicebox()
    if args.json:
        _emit_json({"disconnected": True})
        return 0
    console.print("voicebox disconnected")
    return 0


def _voicebox_test(args: argparse.Namespace) -> int:
    from video_studio import cli

    res = cli._client().test_voicebox()
    ok = bool(res.get("ok"))
    if args.json:
        _emit_json(res)
        return 0 if ok else 1
    console = cli._console()
    if ok:
        console.print(f"[green]ok[/]  host={res.get('host', '')}  profiles={res.get('profiles', 0)}")
        return 0
    console.print(f"[red]failed[/]  host={res.get('host', '')}  error={res.get('error', '')}")
    return 1


# ---------- billing (POST /v1/billing/checkout, POST /v1/billing/portal) ----------


_CHECKOUT_PLAN_CHOICES = (
    "creator",
    "creator_annual",
    "pro",
    "pro_annual",
    "business",
    "business_annual",
    "self_hosted",
)


def _billing_checkout(args: argparse.Namespace) -> int:
    from video_studio import cli

    plan = args.plan or args.plan_pos
    if not plan:
        return _err(
            "plan is required: pass creator, pro, business, *_annual, or self_hosted (e.g. --plan pro)",
            2,
        )
    if plan not in _CHECKOUT_PLAN_CHOICES:
        return _err(f"plan must be one of {', '.join(_CHECKOUT_PLAN_CHOICES)}", 2)
    interval = getattr(args, "interval", None)
    if interval:
        res = cli._client().billing_checkout_v2(plan, interval=interval)
    else:
        res = cli._client().billing_checkout(plan)
    url = res["url"]
    if args.json:
        _emit_json(res)
        return 0
    console = cli._console()
    console.print(url, markup=False, highlight=False, soft_wrap=True)
    _maybe_open_browser(url, open_browser=args.open, no_input=args.no_input, as_json=False)
    return 0


def _billing_portal(args: argparse.Namespace) -> int:
    from video_studio import cli

    res = cli._client().billing_portal()
    url = res["url"]
    if args.json:
        _emit_json(res)
        return 0
    console = cli._console()
    console.print(url, markup=False, highlight=False, soft_wrap=True)
    _maybe_open_browser(url, open_browser=args.open, no_input=args.no_input, as_json=False)
    return 0


# ---------- clips suggest (POST /v1/clips/suggest) ----------


def _clips_suggest(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    srt_path = args.srt_file_opt or args.srt_file
    sources = sum(x is not None for x in (srt_path, args.srt_text, args.segments_file))
    if sources != 1:
        return _err("give exactly one source: SRT_FILE, --srt-file, --srt, or --segments-file", 2)

    srt_text: str | None = None
    segments: list[dict] | None = None
    if srt_path is not None:
        path = Path(srt_path).expanduser()
        try:
            srt_text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            return _err(f"cannot read SRT file {path}: {exc}", 1)
    elif args.srt_text is not None:
        srt_text = args.srt_text
    else:
        try:
            loaded = _load_json_arg(args.segments_file, "--segments-file")
        except ValueError as exc:
            return _err(str(exc), 2)
        if not isinstance(loaded, list):
            return _err("--segments-file must contain a JSON array of {start_ms, end_ms, text} objects", 2)
        segments = loaded

    res = cli._client().suggest_clips(
        srt=srt_text,
        segments=segments,
        min_seconds=args.min,
        max_seconds=args.max,
        count=args.count,
    )
    if args.json:
        _emit_json(res)
        return 0
    clips = res.get("clips") or []
    t = Table(title=f"Suggested clips ({len(clips)})")
    for col in ("start", "end", "len", "score", "virality", "title", "why"):
        t.add_column(col, overflow="fold")
    for c in clips:
        vir = (c.get("virality") or {}).get("total")
        t.add_row(
            f"{c['start_ms'] / 1000:.1f}s",
            f"{c['end_ms'] / 1000:.1f}s",
            f"{(c['end_ms'] - c['start_ms']) / 1000:.0f}s",
            f"{c['score']:.2f}",
            "" if vir is None else str(vir),
            str(c.get("title") or "")[:60],
            ", ".join(c.get("reasons") or []),
        )
    cli._console().print(t)
    return 0


# ---------- estimate / make --dry-run (POST /v1/jobs/estimate) ----------


def render_estimate(est: dict, *, as_json: bool) -> int:
    """Format a POST /v1/jobs/estimate response for either `estimate` or `make --dry-run`."""
    from rich.table import Table

    from video_studio import cli

    if as_json:
        _emit_json(est)
        return 0
    console = cli._console()
    resolved = est.get("resolved") or {}
    quota = est.get("quota") or {}
    duration = est.get("duration") or {}
    cost = est.get("cost") or {}

    console.print(
        f"[bold]Dry-run estimate[/]  kind={resolved.get('kind', '')}  template={resolved.get('template', '')}  "
        f"pipeline={resolved.get('pipeline', '')}  visuals={resolved.get('visuals', '')}"
    )
    if resolved.get("visuals_warning"):
        console.print(f"[yellow]warning:[/] {resolved['visuals_warning']}")

    qt = Table(title="Quota", show_header=False)
    qt.add_column("field", style="bold")
    qt.add_column("value")
    allowed = quota.get("allowed")
    qt.add_row("plan", str(quota.get("plan", "")))
    qt.add_row("allowed", "[green]yes[/]" if allowed else f"[red]no[/] ({quota.get('reason') or ''})")
    qt.add_row(
        "monthly render seconds",
        f"{quota.get('render_seconds_used', 0)} / {quota.get('monthly_render_seconds', 0)} "
        f"(remaining {quota.get('render_seconds_remaining', 0)} s)",
    )
    qt.add_row("concurrent jobs", f"{quota.get('jobs_running', 0)} / {quota.get('max_concurrent_jobs', 0)}")
    console.print(qt)

    exp_s = duration.get("expected_seconds")
    dur_str = "unknown" if exp_s is None else f"{exp_s:g} s"
    console.print(f"expected duration: [bold]{dur_str}[/]  [dim]{duration.get('basis', '')}[/]")

    ct = Table(title="Estimated provider cost")
    for col in ("component", "provider", "estimated USD", "max USD", "note"):
        ct.add_column(col, overflow="fold")
    for name, item in (cost.get("breakdown") or {}).items():
        est_u = "n/a" if item.get("estimated_usd") is None else f"${item['estimated_usd']:.4f}"
        max_u = "n/a" if item.get("max_usd") is None else f"${item['max_usd']:.4f}"
        ct.add_row(name, str(item.get("provider") or ""), est_u, max_u, str(item.get("reason") or ""))
    tot_est = "n/a" if cost.get("estimated_usd") is None else f"${cost['estimated_usd']:.4f}"
    tot_max = "n/a" if cost.get("max_usd") is None else f"${cost['max_usd']:.4f}"
    ct.add_row("[bold]total[/]", "", f"[bold]{tot_est}[/]", f"[bold]{tot_max}[/]", str(cost.get("reason") or ""))
    console.print(ct)
    return 0


def _estimate(args: argparse.Namespace) -> int:
    from video_studio import cli

    if not args.topic and not args.source_upload_id:
        return _err("provide a topic or --source-upload-id", 2)
    extra: dict[str, Any] = {}
    if args.script_file:
        extra["script"] = cli.read_script_file(args.script_file)
    if args.transition:
        extra["transition"] = args.transition
    if args.no_effects:
        extra["effects"] = False
    if args.visuals:
        extra["visuals"] = args.visuals
    if getattr(args, "visual_style", None):
        extra["visual_style"] = args.visual_style
    if getattr(args, "quality_tier", None):
        extra["quality_tier"] = args.quality_tier
    if args.voiceover_upload_id:
        extra["voiceover_upload_id"] = args.voiceover_upload_id
    if args.source_upload_id:
        extra["source_upload_id"] = args.source_upload_id
    if args.channel_id:
        extra["channel_id"] = args.channel_id
    if args.preset_id:
        extra["preset_id"] = args.preset_id
    if args.brand_kit_id:
        extra["brand_kit_id"] = args.brand_kit_id
    if args.webhook_url:
        extra["webhook_url"] = args.webhook_url

    est = cli._client().estimate_job(
        args.topic,
        args.template,
        **extra,
        **cli._voice_kwargs(args),
        **cli._caption_kwargs(args),
    )
    return render_estimate(est, as_json=args.json)


# ---------- registration ----------


def _register_jobs_subcommands(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    jobs_parser = sub.choices.get("jobs")
    if jobs_parser is None:
        return
    jobs_sub = next((a for a in jobs_parser._actions if isinstance(a, argparse._SubParsersAction)), None)
    if jobs_sub is None:
        jobs_sub = jobs_parser.add_subparsers(dest="jobs_cmd", metavar="COMMAND")

    p_list = jobs_sub.add_parser("list", help="List recent jobs")
    p_list.add_argument("--limit", type=cli.limit_1_100, default=20)
    p_list.add_argument("--before", help="ISO 8601 timestamp cursor")
    p_list.add_argument("--json", action="store_true", help="print raw JSON")
    p_list.set_defaults(func=_jobs_list)

    p_show = jobs_sub.add_parser("show", help="Show one job's status and metadata (optionally download files)")
    p_show.add_argument("job_id")
    p_show.add_argument("--download", action="store_true", help="download finished job files into --out")
    p_show.add_argument("--out", default="videos", help="destination directory with --download")
    p_show.add_argument("--json", action="store_true", help="print raw JSON")
    p_show.set_defaults(func=_jobs_show)

    p_edit = jobs_sub.add_parser("edit", help="Re-render a finished job with edited captions")
    p_edit.add_argument("job_id")
    p_edit.add_argument("--edits-file", help="JSON file (or inline JSON) matching EditRequest")
    p_edit.add_argument("--caption", action="append", metavar="INDEX=TEXT", help="edit one caption's text (repeatable)")
    p_edit.add_argument("--caption-json", action="append", help="JSON object for one CaptionEdit (repeatable)")
    p_edit.add_argument("--caption-style", help="JSON object or @FILE replacing the caption style")
    p_edit.add_argument("--watch", action="store_true", help="wait for the edit job to finish")
    p_edit.add_argument("--out", default="videos")
    p_edit.add_argument("--open", action="store_true")
    p_edit.add_argument("--json", action="store_true", help="print raw JSON")
    p_edit.set_defaults(func=_jobs_edit)

    p_tr = jobs_sub.add_parser("translate", help="Re-render a finished job with captions in another language")
    p_tr.add_argument("job_id")
    p_tr.add_argument("-l", "--language", required=True, help="ISO 639-1 caption language code (e.g. es, fr, de)")
    p_tr.add_argument("--captions-file", help="JSON array or line-per-caption text file of translated captions")
    p_tr.add_argument("--caption", action="append", help="one translated caption line (repeatable)")
    p_tr.add_argument("--hook", help="translated hook title (for upload jobs with a hook)")
    p_tr.add_argument("--watch", action="store_true", help="wait for the translation job to finish")
    p_tr.add_argument("--out", default="videos")
    p_tr.add_argument("--open", action="store_true")
    p_tr.add_argument("--json", action="store_true", help="print raw JSON")
    p_tr.set_defaults(func=_jobs_translate)


def _register_clips_suggest(sub: argparse._SubParsersAction) -> None:
    clips_parser = sub.choices.get("clips")
    if clips_parser is None:
        return
    suggest = argparse.ArgumentParser(
        prog="video-studio clips suggest",
        description="Suggest the best clip windows via POST /v1/clips/suggest (HTTP API).",
    )
    suggest.add_argument("srt_file", nargs="?", help="SRT transcript file")
    suggest.add_argument("--srt-file", dest="srt_file_opt", help="SRT transcript file")
    suggest.add_argument("--srt", dest="srt_text", help="inline SRT transcript text")
    suggest.add_argument("--segments-file", help="JSON file (or inline JSON) of {start_ms, end_ms, text} segments")
    suggest.add_argument("--min", type=int, default=20, help="minimum clip seconds (15-300, default 20)")
    suggest.add_argument("--max", type=int, default=60, help="maximum clip seconds (15-300, default 60)")
    suggest.add_argument("--count", type=int, default=5, help="number of clips (1-20, default 5)")
    suggest.add_argument("--json", action="store_true", help="print raw JSON")
    suggest.set_defaults(func=_clips_suggest)

    orig_parse_known = clips_parser.parse_known_args

    def _patched_parse_known(args=None, namespace=None):
        if args and args[0] == "suggest":
            return suggest.parse_known_args(args[1:], namespace)
        return orig_parse_known(args, namespace)

    clips_parser.parse_known_args = _patched_parse_known  # type: ignore[method-assign]
    clips_parser.epilog = "HTTP API mode: video-studio clips suggest --help"


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    # presets: list, create, show, update, delete
    g_presets = cli.subcommands(sub, "presets", help="Saved presets and brand kits: list, create, show, update, delete")
    p = g_presets.add_parser("list", help="List presets and brand kits")
    p.add_argument("--kind", choices=("preset", "brand_kit"), help="filter by kind")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_presets_list)

    p = g_presets.add_parser("show", help="Show one preset or brand kit")
    p.add_argument("preset_id")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_presets_show)

    p = g_presets.add_parser("create", help="Create a preset or brand kit")
    p.add_argument("name")
    p.add_argument("--kind", choices=("preset", "brand_kit"), default="preset")
    _add_preset_config_args(p)
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_presets_create)

    p = g_presets.add_parser("update", help="Rename or replace a preset or brand kit config")
    p.add_argument("preset_id")
    p.add_argument("--name", help="new name")
    _add_preset_config_args(p)
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_presets_update)

    p = g_presets.add_parser("delete", help="Delete a preset or brand kit")
    p.add_argument("preset_id")
    p.add_argument("--yes", action="store_true", help="delete without prompting")
    p.add_argument("--no-input", action="store_true", help="never prompt")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_presets_delete)

    # scripts: create
    g_scripts = cli.subcommands(sub, "scripts", help="Generate or normalize narration scripts via POST /v1/scripts")
    p = g_scripts.add_parser("create", help="Generate narration sentences for a topic without starting a job")
    p.add_argument("topic")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--script", help="inline script text (normalized with markup stripped)")
    src.add_argument("--script-file", help="UTF-8 script file")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_scripts_create)

    # batches: show
    g_batches = cli.subcommands(sub, "batches", help="Inspect batch campaigns")
    p = g_batches.add_parser("show", help="Show one batch and all of its jobs")
    p.add_argument("batch_id")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_batches_show)

    # voicebox: show, set, delete, test
    g_vb = cli.subcommands(sub, "voicebox", help="Bring-your-own Voicebox server: show, set, delete, test")
    p = g_vb.add_parser("show", aliases=["status"], help="Show the configured Voicebox connection")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_voicebox_show)

    p = g_vb.add_parser("set", aliases=["connect"], help="Connect or update your Voicebox server URL and token")
    p.add_argument("base_url", help="Public HTTPS base URL of your Voicebox server")
    tok = p.add_mutually_exclusive_group()
    tok.add_argument("--token", help="Bearer token sent to Voicebox")
    tok.add_argument("--token-env", help="Read bearer token from this environment variable")
    tok.add_argument("--clear-token", action="store_true", help="Remove the stored bearer token")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_voicebox_set)

    p = g_vb.add_parser("delete", aliases=["disconnect"], help="Disconnect your Voicebox server")
    p.add_argument("--yes", action="store_true", help="disconnect without prompting")
    p.add_argument("--no-input", action="store_true", help="never prompt")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_voicebox_delete)

    p = g_vb.add_parser("test", help="Test reachability and profile listing on the saved Voicebox server")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_voicebox_test)

    # billing: checkout, portal
    g_bill = cli.subcommands(sub, "billing", help="Polar/Stripe billing: checkout and customer portal URLs")
    p = g_bill.add_parser("checkout", help="Create a Polar/Stripe checkout session URL for a paid plan or license")
    p.add_argument(
        "plan_pos",
        nargs="?",
        choices=_CHECKOUT_PLAN_CHOICES,
        metavar="PLAN",
        help="creator, pro, business, *_annual, or self_hosted",
    )
    p.add_argument(
        "--plan",
        choices=_CHECKOUT_PLAN_CHOICES,
        help="plan to subscribe to (creator, pro, business, *_annual, or self_hosted)",
    )
    p.add_argument(
        "--interval",
        choices=("month", "year"),
        default=None,
        help="billing interval override (month or year)",
    )
    p.add_argument("--open", action="store_true", help="open URL in browser (interactive TTY only)")
    p.add_argument("--no-input", action="store_true", help="never prompt or open a browser")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_billing_checkout)

    p = g_bill.add_parser("portal", help="Create a Polar/Stripe customer billing portal URL")
    p.add_argument("--open", action="store_true", help="open URL in browser (interactive TTY only)")
    p.add_argument("--no-input", action="store_true", help="never prompt or open a browser")
    p.add_argument("--json", action="store_true", help="print raw JSON")
    p.set_defaults(func=_billing_portal)

    # estimate: dry-run quota, duration, and provider cost estimation
    p_est = sub.add_parser(
        "estimate",
        help="Validate a job request and estimate quota, duration and provider cost without creating a job",
    )
    p_est.add_argument("topic", nargs="?", help="video topic (required unless --source-upload-id is set)")
    p_est.add_argument("--template", default="bold", help="template id or auto")
    p_est.add_argument("--script-file", help="UTF-8 script file")
    p_est.add_argument("--transition", help="scene transition id")
    p_est.add_argument("--no-effects", action="store_true", help="disable effects pack")
    cli._add_voice_args(p_est)
    cli._add_caption_args(p_est)
    cli._add_visuals_arg(p_est)
    p_est.add_argument("--voiceover-upload-id", help="ready audio upload UUID")
    p_est.add_argument("--source-upload-id", help="ready video upload UUID for captioning")
    p_est.add_argument("--channel-id", help="channel profile UUID")
    p_est.add_argument("--preset-id", help="saved preset UUID")
    p_est.add_argument("--brand-kit-id", help="saved brand kit UUID")
    p_est.add_argument("--webhook-url", help="HTTPS completion webhook URL")
    p_est.add_argument("--json", action="store_true", help="print raw JSON")
    p_est.set_defaults(func=_estimate)

    # Extend existing built-in commands cleanly
    _register_jobs_subcommands(sub)
    _register_clips_suggest(sub)
