"""`video-studio publish-adapter ...`: CLI group covering the Studio publish & media compatibility adapter routes
(`/v1/descript/*`, `/v1/studio/drive-media/*`, `/v1/studio/published/*`, `/v1/studio/shared/*`,
`/v1/studio/projects/{id}/private-publications`, `/v1/studio/partner-handoffs/*`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_CONTENT_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_ADAPTER_TERMINAL = {"stopped", "cancelled"}


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _fail(message: str, *, code: str | None = None, rc: int = 1) -> int:
    from video_studio import cli_output

    if cli_output.is_json():
        emitted_rc = cli_output.emit_error(RuntimeError(message), json_mode=True, code=code)
        return emitted_rc if code is not None else rc
    print(f"error: {message}", file=sys.stderr)
    return rc


def _load_json_arg(raw: str) -> dict:
    if raw.startswith("@"):
        text = Path(raw[1:]).expanduser().read_text(encoding="utf-8")
    else:
        text = raw
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("expected a JSON object")
    return parsed


def _load_json_file(path: Path) -> dict:
    parsed = json.loads(path.expanduser().read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return parsed


def _parse_kv_pairs(entries: list[str], flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in entries:
        key, sep, value = entry.partition("=")
        if not sep or not key or not value:
            raise ValueError(f"each {flag} must be NAME=VALUE")
        if key in out:
            raise ValueError(f"duplicate name {key!r} in {flag}")
        out[key] = value
    return out


def _guess_content_type(name: str, path: Path, overrides: dict[str, str]) -> str:
    if name in overrides:
        return overrides[name]
    ext = Path(name).suffix.lower() or path.suffix.lower()
    if ext in _CONTENT_TYPES:
        return _CONTENT_TYPES[ext]
    raise ValueError(f"cannot infer content type for {name!r}; pass --content-type {name}=MIME")


def _wait_adapter_job(client, job_id: str, *, poll_s: float, timeout_s: float, json_lines: bool) -> int:
    from video_studio import cli

    if poll_s < 0 or timeout_s <= 0:
        return _fail("--poll-interval must be >= 0 and --timeout must be > 0")
    deadline = cli.time.monotonic() + timeout_s
    last_key: tuple | None = None
    while True:
        job = client.descript_job(job_id)
        state = job.get("job_state")
        progress = job.get("progress") or {}
        key = (state, progress.get("label"), progress.get("percent"))
        if state in _ADAPTER_TERMINAL:
            if json_lines:
                print(json.dumps({"event": "final", **job}, ensure_ascii=False), flush=True)
            else:
                _emit_json(job)
            result = job.get("result") or {}
            if state == "cancelled" or result.get("status") == "error":
                msg = result.get("error_message") or state
                print(f"error: adapter job {job_id} {state}: {msg}", file=sys.stderr)
                return 1
            return 0
        if key != last_key:
            last_key = key
            if json_lines:
                print(json.dumps({"event": "progress", **job}, ensure_ascii=False), flush=True)
            else:
                pct = f" {progress['percent']}%" if "percent" in progress else ""
                lbl = f" ({progress['label']})" if progress.get("label") else ""
                print(f"job {job_id}: {state}{pct}{lbl}", file=sys.stderr, flush=True)
        if cli.time.monotonic() >= deadline:
            if json_lines:
                print(json.dumps({"event": "timeout", **job}, ensure_ascii=False), flush=True)
            print(f"error: adapter job {job_id} timed out after {timeout_s:g}s", file=sys.stderr)
            return 1
        cli.time.sleep(poll_s)


def _status(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_status()
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(f"drive: [bold]{data.get('drive_name')}[/] ({data.get('drive_id')})  api={data.get('api_version')}")
    return 0


def _projects_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    page = cli._client().descript_projects(
        name=args.name,
        folder_path=args.folder_path,
        created_after=args.created_after,
        created_before=args.created_before,
        updated_after=args.updated_after,
        updated_before=args.updated_before,
        sort=args.sort,
        direction=args.direction,
        cursor=args.cursor,
        limit=args.limit,
    )
    if args.json:
        _emit_json(page)
        return 0
    console = cli._console()
    rows = page.get("data") or []
    if not rows:
        console.print("no projects")
        return 0
    t = Table(title=f"Adapter Projects ({len(rows)})")
    for col in ("id", "name", "folder_path", "updated_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("name", "")),
            str(row.get("folder_path") or ""),
            str(row.get("updated_at") or ""),
        )
    console.print(t)
    if next_cursor := (page.get("pagination") or {}).get("next_cursor"):
        console.print(f"next_cursor: {next_cursor}")
    return 0


def _projects_show(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_project(args.project_id)
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _search(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    data = cli._client().descript_search(
        args.query,
        types=args.type or None,
        match=args.match or None,
        updated_after=args.updated_after,
        updated_before=args.updated_before,
        sort=args.sort,
        limit=args.limit,
    )
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    rows = data.get("results") or []
    if not rows:
        console.print("no matches")
        return 0
    t = Table(title=f"Search Results ({len(rows)})")
    for col in ("type", "id", "name", "updated_at", "url"):
        t.add_column(col)
    for hit in rows:
        item_id = hit.get("project_id") or hit.get("asset_id") or hit.get("folder_id") or ""
        t.add_row(
            str(hit.get("type", "")),
            str(item_id),
            str(hit.get("name", "")),
            str(hit.get("updated_at") or ""),
            str(hit.get("url") or ""),
        )
    console.print(t)
    return 0


def _jobs_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    page = cli._client().descript_jobs(
        project_id=args.project_id,
        job_type=args.type,
        cursor=args.cursor,
        limit=args.limit,
        created_after=args.created_after,
        created_before=args.created_before,
    )
    if args.json:
        _emit_json(page)
        return 0
    console = cli._console()
    rows = page.get("data") or []
    if not rows:
        console.print("no jobs")
        return 0
    t = Table(title=f"Adapter Jobs ({len(rows)})")
    for col in ("job_id", "job_type", "job_state", "project_id", "created_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("job_id", "")),
            str(row.get("job_type", "")),
            str(row.get("job_state", "")),
            str(row.get("project_id") or ""),
            str(row.get("created_at") or ""),
        )
    console.print(t)
    if next_cursor := (page.get("pagination") or {}).get("next_cursor"):
        console.print(f"next_cursor: {next_cursor}")
    return 0


def _jobs_show(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    if args.wait:
        return _wait_adapter_job(
            client, args.job_id, poll_s=args.poll_interval, timeout_s=args.timeout, json_lines=bool(args.json)
        )
    data = client.descript_job(args.job_id)
    if args.json:
        _emit_json(data)
        return 0
    cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _jobs_cancel(args: argparse.Namespace) -> int:
    from video_studio import cli

    cli._client().descript_cancel_job(args.job_id)
    if args.json:
        _emit_json({"job_id": args.job_id, "cancelled": True})
    else:
        cli._console().print(f"cancelled adapter job {args.job_id}")
    return 0


def _import_project(args: argparse.Namespace) -> int:
    from video_studio import cli

    local_files: dict[str, Path] = {}
    try:
        if args.request is not None:
            body = _load_json_file(args.request)
        else:
            body = {}
            if args.project_id is not None:
                body["project_id"] = args.project_id
            if args.project_name is not None:
                body["project_name"] = args.project_name
            if args.folder_name is not None:
                body["folder_name"] = args.folder_name
            if args.callback_url is not None:
                body["callback_url"] = args.callback_url
            add_media: dict[str, dict] = {}
            for name, url in _parse_kv_pairs(args.media_urls, "--url").items():
                entry: dict = {"url": url}
                if args.language:
                    entry["language"] = args.language
                add_media[name] = entry
            ct_overrides = _parse_kv_pairs(args.content_type, "--content-type")
            for name, raw_path in _parse_kv_pairs(args.file, "--file").items():
                if name in add_media:
                    raise ValueError(f"media name {name!r} supplied in both --url and --file")
                p = Path(raw_path).expanduser()
                if not p.is_file():
                    raise ValueError(f"no such file: {p}")
                local_files[name] = p
                entry = {
                    "content_type": _guess_content_type(name, p, ct_overrides),
                    "file_size": p.stat().st_size,
                }
                if args.language:
                    entry["language"] = args.language
                add_media[name] = entry
            if add_media:
                body["add_media"] = add_media
            if args.composition:
                body["add_compositions"] = [_load_json_arg(item) for item in args.composition]
            if not body.get("add_media") and not body.get("add_compositions"):
                raise ValueError("provide --request FILE or at least one --url, --file, or --composition")
        if args.upload and args.request is not None:
            for name, raw_path in _parse_kv_pairs(args.file, "--file").items():
                p = Path(raw_path).expanduser()
                if not p.is_file():
                    raise ValueError(f"no such file: {p}")
                local_files[name] = p
    except (OSError, ValueError) as exc:
        return _fail(str(exc))

    client = cli._client()
    receipt = client.descript_import_project_media(body, idempotency_key=args.idempotency_key)
    if args.upload and receipt.get("upload_urls"):
        uploads_done: dict[str, dict] = {}
        for name, target in receipt["upload_urls"].items():
            if name not in local_files:
                return _fail(f"--upload requested but no local --file provided for {name!r}")
            uploads_done[name] = client.put_direct_upload(target["upload_url"], local_files[name])
        receipt = {**receipt, "uploaded": uploads_done}
    if args.wait:
        return _wait_adapter_job(
            client,
            str(receipt["job_id"]),
            poll_s=args.poll_interval,
            timeout_s=args.timeout,
            json_lines=bool(args.json),
        )
    if args.json:
        _emit_json(receipt)
    else:
        cli._console().print_json(json.dumps(receipt, ensure_ascii=False))
    return 0


def _import_drive(args: argparse.Namespace) -> int:
    from video_studio import cli

    local_files: dict[str, Path] = {}
    try:
        if args.request is not None:
            body = _load_json_file(args.request)
        else:
            body = {}
            if args.folder_id is not None:
                body["folder_id"] = args.folder_id
            if args.callback_url is not None:
                body["callback_url"] = args.callback_url
            add_media: dict[str, dict] = {}
            for ref, url in _parse_kv_pairs(args.media_urls, "--url").items():
                add_media[ref] = {"url": url}
            ct_overrides = _parse_kv_pairs(args.content_type, "--content-type")
            for ref, raw_path in _parse_kv_pairs(args.file, "--file").items():
                if ref in add_media:
                    raise ValueError(f"media ref {ref!r} supplied in both --url and --file")
                p = Path(raw_path).expanduser()
                if not p.is_file():
                    raise ValueError(f"no such file: {p}")
                local_files[ref] = p
                add_media[ref] = {
                    "content_type": _guess_content_type(ref, p, ct_overrides),
                    "file_size": p.stat().st_size,
                }
            if not add_media:
                raise ValueError("provide --request FILE or at least one --url or --file")
            body["add_media"] = add_media
        if args.upload and args.request is not None:
            for ref, raw_path in _parse_kv_pairs(args.file, "--file").items():
                p = Path(raw_path).expanduser()
                if not p.is_file():
                    raise ValueError(f"no such file: {p}")
                local_files[ref] = p
    except (OSError, ValueError) as exc:
        return _fail(str(exc))

    client = cli._client()
    receipt = client.descript_import_drive_media(body, rights=args.rights, idempotency_key=args.idempotency_key)
    if args.upload and receipt.get("upload_urls"):
        uploads_done: dict[str, dict] = {}
        for ref, target in receipt["upload_urls"].items():
            if ref not in local_files:
                return _fail(f"--upload requested but no local --file provided for {ref!r}")
            uploads_done[ref] = client.put_direct_upload(target["upload_url"], local_files[ref])
        receipt = {**receipt, "uploaded": uploads_done}
    if args.wait:
        return _wait_adapter_job(
            client,
            str(receipt["job_id"]),
            poll_s=args.poll_interval,
            timeout_s=args.timeout,
            json_lines=bool(args.json),
        )
    if args.json:
        _emit_json(receipt)
    else:
        cli._console().print_json(json.dumps(receipt, ensure_ascii=False))
    return 0


def _drive_folder(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_drive_folder(args.folder_id)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _drive_import_assets(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().descript_drive_import_assets(args.job_id)
    if args.json:
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("no assets")
        return 0
    t = Table(title=f"Drive Import Assets ({len(rows)})")
    for col in ("reference", "folder_id", "state", "asset_id"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("reference", "")),
            str(row.get("folder_id", "")),
            str(row.get("state", "")),
            str(row.get("asset_id") or ""),
        )
    console.print(t)
    return 0


def _drive_asset(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_drive_asset(args.asset_id)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _drive_download(args: argparse.Namespace) -> int:
    from video_studio import cli

    info = cli._client().descript_drive_asset_download(args.asset_id, Path(args.out).expanduser())
    if args.json:
        _emit_json(info)
    else:
        cli._console().print(f"saved {info['path']} ({info['bytes']} bytes)")
    return 0


def _agent_models(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    data = cli._client().descript_agent_models()
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    models = data.get("availableModels") or []
    aliases = data.get("aliases") or []
    if not models and not aliases:
        console.print("no editing models available")
        return 0
    t = Table(title="Adapter Editing Models")
    for col in ("id", "cost", "resolves_to", "description"):
        t.add_column(col)
    for m in models:
        t.add_row(str(m.get("id", "")), str(m.get("cost", "")), "", "")
    for a in aliases:
        t.add_row(
            str(a.get("id", "")),
            str(a.get("cost", "")),
            str(a.get("resolvesTo", "")),
            str(a.get("description", "")),
        )
    console.print(t)
    return 0


def _agent_run(args: argparse.Namespace) -> int:
    from video_studio import cli

    if bool(args.project_id) == bool(args.project_name):
        return _fail("specify exactly one of --project-id or --project-name")
    body: dict = {"prompt": args.prompt}
    if args.project_id is not None:
        body["project_id"] = args.project_id
    if args.project_name is not None:
        body["project_name"] = args.project_name
    if args.conversation_id is not None:
        body["conversation_id"] = args.conversation_id
    if args.composition_id is not None:
        body["composition_id"] = args.composition_id
    if args.model is not None:
        body["model"] = args.model
    if args.team_access is not None:
        body["team_access"] = args.team_access
    if args.callback_url is not None:
        body["callback_url"] = args.callback_url
    client = cli._client()
    receipt = client.descript_agent_job(body, idempotency_key=args.idempotency_key)
    if args.wait:
        return _wait_adapter_job(
            client,
            str(receipt["job_id"]),
            poll_s=args.poll_interval,
            timeout_s=args.timeout,
            json_lines=bool(args.json),
        )
    if args.json:
        _emit_json(receipt)
    else:
        cli._console().print_json(json.dumps(receipt, ensure_ascii=False))
    return 0


def _export_transcript(args: argparse.Namespace) -> int:
    from video_studio import cli

    if args.format == "docx" and not args.out:
        return _fail("--out PATH is required for binary docx export")
    body: dict = {
        "project_id": args.project_id,
        "format": args.format,
        "include_speaker_labels": args.speaker_labels,
        "include_markers": bool(args.include_markers),
    }
    if args.composition_id is not None:
        body["composition_id"] = args.composition_id
    tc: dict = {}
    if args.timecodes_frequency is not None:
        tc["frequency_seconds"] = args.timecodes_frequency
    if args.timecodes_paragraphs:
        tc["on_paragraphs"] = True
    if args.timecodes_speakers:
        tc["on_speakers"] = True
    if args.timecodes_markers:
        tc["on_markers"] = True
    if args.timecodes_offset is not None:
        tc["offset_seconds"] = args.timecodes_offset
    if tc:
        body["timecodes"] = tc

    content, content_type, composition_id = cli._client().descript_export_transcript(body)
    if args.out:
        dest = Path(args.out).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        meta = {
            "path": str(dest),
            "bytes": len(content),
            "format": args.format,
            "content_type": content_type,
            "composition_id": composition_id,
        }
        if args.json:
            _emit_json(meta)
        else:
            cli._console().print(f"saved {dest} ({len(content)} bytes, composition={composition_id or ''})")
        return 0
    text = content.decode("utf-8", errors="replace")
    if args.json:
        _emit_json(
            {
                "format": args.format,
                "content_type": content_type,
                "composition_id": composition_id,
                "content": text,
            }
        )
    else:
        sys.stdout.write(text)
    return 0


def _publish_create(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"project_id": args.project_id, "access_level": args.access_level}
    if args.composition_id is not None:
        body["composition_id"] = args.composition_id
    if args.media_type is not None:
        body["media_type"] = args.media_type
    if args.resolution is not None:
        body["resolution"] = args.resolution
    if args.callback_url is not None:
        body["callback_url"] = args.callback_url
    client = cli._client()
    receipt = client.descript_publish(body, idempotency_key=args.idempotency_key)
    if args.wait:
        return _wait_adapter_job(
            client,
            str(receipt["job_id"]),
            poll_s=args.poll_interval,
            timeout_s=args.timeout,
            json_lines=bool(args.json),
        )
    if args.json:
        _emit_json(receipt)
    else:
        cli._console().print_json(json.dumps(receipt, ensure_ascii=False))
    return 0


def _publish_private(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_private_publish(args.project_id, args.render_job_id)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _publish_show(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_published_project(args.slug)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _publish_shared(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_shared_project(args.slug)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _publish_download(args: argparse.Namespace) -> int:
    from video_studio import cli

    info = cli._client().descript_published_download(
        args.slug,
        args.token,
        Path(args.out).expanduser(),
        shared=bool(args.shared),
        captions=bool(args.captions),
    )
    if args.json:
        _emit_json(info)
    else:
        cli._console().print(f"saved {info['path']} ({info['bytes']} bytes)")
    return 0


def _publish_playback(args: argparse.Namespace) -> int:
    from video_studio import cli

    info = cli._client().descript_published_playback(
        args.slug,
        args.revision,
        Path(args.out).expanduser(),
        shared=bool(args.shared),
        captions=bool(args.captions),
    )
    if args.json:
        _emit_json(info)
    else:
        cli._console().print(f"saved {info['path']} ({info['bytes']} bytes)")
    return 0


def _handoff_issue(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        if args.request is not None:
            body = _load_json_file(args.request)
        else:
            if not args.partner_drive_id or not args.uri:
                raise ValueError("provide --request FILE or both --partner-drive-id and --uri")
            file_entry: dict = {"uri": args.uri}
            if args.name is not None:
                file_entry["name"] = args.name
            if args.start_offset is not None:
                file_entry["start_offset"] = {"seconds": args.start_offset}
            body = {
                "partner_drive_id": args.partner_drive_id,
                "project_schema": {"schema_version": "1.0.0", "files": [file_entry]},
            }
    except (OSError, ValueError) as exc:
        return _fail(str(exc))
    data = cli._client().descript_handoff_issue(body)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print(data.get("url", ""))
    return 0


def _handoff_preview(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_handoff_preview(args.nonce)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _handoff_redeem(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().descript_handoff_redeem(args.nonce, args.drive_id, args.folder)
    if args.json:
        _emit_json(data)
    else:
        cli._console().print_json(json.dumps(data, ensure_ascii=False))
    return 0


def _add_wait_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--wait", action="store_true", help="Poll until the job stops or is cancelled")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="Seconds between polls with --wait")
    parser.add_argument("--timeout", type=float, default=3600.0, help="Maximum seconds to wait with --wait")


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import limit_1_100, subcommands

    g = subcommands(
        sub,
        "publish-adapter",
        help=(
            "Studio publish & media adapter: status, projects, search, jobs, import, drive, agent, export, "
            "publish, handoff"
        ),
    )

    # status
    p = g.add_parser("status", help="Show workspace UUID, name, and adapter API version")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_status)

    # projects
    proj = g.add_parser("projects", help="List or inspect workspace projects")
    psub = proj.add_subparsers(dest="adapter_projects_cmd", required=True, metavar="COMMAND")
    p = psub.add_parser("list", help="List workspace projects with filters and keyset cursor")
    p.add_argument("--name", help="case-insensitive substring filter")
    p.add_argument("--folder-path", help="direct folder path filter")
    p.add_argument("--created-after", help="ISO UTC lower bound")
    p.add_argument("--created-before", help="ISO UTC upper bound")
    p.add_argument("--updated-after", help="ISO UTC lower bound")
    p.add_argument("--updated-before", help="ISO UTC upper bound")
    p.add_argument("--sort", choices=("name", "created_at", "updated_at"))
    p.add_argument("--direction", choices=("asc", "desc"))
    p.add_argument("--cursor", help="opaque pagination cursor from previous page")
    p.add_argument("--limit", type=limit_1_100, help="results per page (1-100)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_projects_list)

    p = psub.add_parser("show", help="Show one project's media, compositions, and publications")
    p.add_argument("project_id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_projects_show)

    # search
    p = g.add_parser("search", help="Search projects, transcripts, media files, and folders")
    p.add_argument("query", help="search query string")
    p.add_argument(
        "--type",
        action="append",
        default=[],
        choices=("project", "video", "image", "audio", "project_folder", "media_library_folder"),
        help="restrict result types (repeatable)",
    )
    p.add_argument(
        "--match",
        action="append",
        default=[],
        choices=("name", "content"),
        help="restrict match kinds (repeatable)",
    )
    p.add_argument("--updated-after", help="inclusive ISO date or UTC timestamp")
    p.add_argument("--updated-before", help="inclusive ISO date or UTC timestamp")
    p.add_argument("--sort", choices=("relevance", "newest", "oldest"))
    p.add_argument("--limit", type=limit_1_100, help="maximum results (1-100)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_search)

    # jobs
    jobs = g.add_parser("jobs", help="List, inspect, wait on, or cancel adapter jobs")
    jsub = jobs.add_subparsers(dest="adapter_jobs_cmd", required=True, metavar="COMMAND")
    p = jsub.add_parser("list", help="List recent import, agent, and publish jobs")
    p.add_argument("--project-id", help="filter by project UUID")
    p.add_argument("--type", choices=("import/project_media", "import/drive_media", "agent", "publish"))
    p.add_argument("--created-after", help="ISO UTC lower bound (max 30 days lookback)")
    p.add_argument("--created-before", help="ISO UTC upper bound")
    p.add_argument("--cursor", help="opaque pagination cursor")
    p.add_argument("--limit", type=limit_1_100, help="results per page (1-100)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_jobs_list)

    p = jsub.add_parser("show", help="Show one adapter job's state and result")
    p.add_argument("job_id")
    _add_wait_flags(p)
    p.add_argument("--json", action="store_true", help="output JSON (JSON lines with --wait)")
    p.set_defaults(func=_jobs_show)

    p = jsub.add_parser("cancel", help="Cancel a queued or running adapter job")
    p.add_argument("job_id")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_jobs_cancel)

    # import
    imp = g.add_parser("import", help="Import project media or workspace drive media")
    isub = imp.add_subparsers(dest="adapter_import_cmd", required=True, metavar="COMMAND")
    p = isub.add_parser("project", help="Import media into a new or existing Studio project")
    p.add_argument("--request", type=Path, help="full ImportProjectMedia JSON file")
    p.add_argument("--project-id", help="existing project UUID to add media or named compositions to")
    p.add_argument("--project-name", help="name for a new private project")
    p.add_argument("--folder-name", help="project folder path (default /)")
    p.add_argument(
        "--url",
        dest="media_urls",
        action="append",
        default=[],
        metavar="NAME=HTTPS_URL",
        help="HTTPS media source (repeatable)",
    )
    p.add_argument(
        "--file", action="append", default=[], metavar="NAME=PATH", help="local file for direct PUT (repeatable)"
    )
    p.add_argument(
        "--content-type", action="append", default=[], metavar="NAME=MIME", help="override MIME type for --file"
    )
    p.add_argument("--language", help="ISO 639-1 transcription language code")
    p.add_argument(
        "--composition",
        action="append",
        default=[],
        metavar="JSON_OR_@FILE",
        help="composition object JSON or @FILE (repeatable)",
    )
    p.add_argument("--callback-url", help="public HTTPS callback URL for terminal job status")
    p.add_argument("--idempotency-key", help="Idempotency-Key header for safe retries")
    p.add_argument("--upload", action="store_true", help="immediately PUT each --file to its returned upload_url")
    _add_wait_flags(p)
    p.add_argument("--json", action="store_true", help="output JSON (JSON lines with --wait)")
    p.set_defaults(func=_import_project)

    p = isub.add_parser("drive", help="Import 1-100 files into workspace media library")
    p.add_argument(
        "--rights",
        required=True,
        choices=("customer-owned", "cleared-commercial-license", "public-domain"),
        help="X-Studio-Media-Rights attestation",
    )
    p.add_argument("--request", type=Path, help="full DriveImport JSON file")
    p.add_argument("--folder-id", help="target folder UUID or 'root'")
    p.add_argument(
        "--url",
        dest="media_urls",
        action="append",
        default=[],
        metavar="REF=HTTPS_URL",
        help="HTTPS media source (repeatable)",
    )
    p.add_argument(
        "--file", action="append", default=[], metavar="REF=PATH", help="local file for direct PUT (repeatable)"
    )
    p.add_argument(
        "--content-type", action="append", default=[], metavar="REF=MIME", help="override MIME type for --file"
    )
    p.add_argument("--callback-url", help="public HTTPS callback URL for terminal job status")
    p.add_argument("--idempotency-key", help="Idempotency-Key header for safe retries")
    p.add_argument("--upload", action="store_true", help="immediately PUT each --file to its returned upload_url")
    _add_wait_flags(p)
    p.add_argument("--json", action="store_true", help="output JSON (JSON lines with --wait)")
    p.set_defaults(func=_import_drive)

    # drive media library inspection
    drv = g.add_parser("drive", help="Inspect and download workspace drive media folders and assets")
    dsub = drv.add_subparsers(dest="adapter_drive_cmd", required=True, metavar="COMMAND")
    p = dsub.add_parser("folder", help="List contents of a workspace media library folder")
    p.add_argument("folder_id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_drive_folder)

    p = dsub.add_parser("import-assets", help="List imported assets and states for a drive import job")
    p.add_argument("job_id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_drive_import_assets)

    p = dsub.add_parser("asset", help="Show verified metadata for one workspace drive media asset")
    p.add_argument("asset_id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_drive_asset)

    p = dsub.add_parser("download", help="Download original verified bytes of a drive media asset")
    p.add_argument("asset_id")
    p.add_argument("--out", required=True, help="destination file path")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_drive_download)

    # agent
    ag = g.add_parser("agent", help="List editing models or run an adapter agent job")
    asub = ag.add_subparsers(dest="adapter_agent_cmd", required=True, metavar="COMMAND")
    p = asub.add_parser("models", help="List available Studio editing models and aliases")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_agent_models)

    p = asub.add_parser("run", help="Edit a project or create a title card via the adapter")
    p.add_argument("--prompt", required=True, help="editing or title-card instruction")
    p.add_argument("--project-id", help="existing project UUID to edit")
    p.add_argument("--project-name", help="name for a new private title-card project")
    p.add_argument("--conversation-id", help="continue an earlier editing conversation")
    p.add_argument("--composition-id", help="composition UUID, prefix, or URL")
    p.add_argument("--model", help="model id or alias from `publish-adapter agent models`")
    p.add_argument("--team-access", choices=("none", "edit", "comment", "view"))
    p.add_argument("--callback-url", help="public HTTPS callback URL")
    p.add_argument("--idempotency-key", help="Idempotency-Key header")
    _add_wait_flags(p)
    p.add_argument("--json", action="store_true", help="output JSON (JSON lines with --wait)")
    p.set_defaults(func=_agent_run)

    # export
    exp = g.add_parser("export", help="Export transcripts from a project or composition")
    esub = exp.add_subparsers(dest="adapter_export_cmd", required=True, metavar="COMMAND")
    p = esub.add_parser("transcript", help="Export transcript as txt, markdown, html, rtf, docx, or srt")
    p.add_argument("project_id")
    p.add_argument("--format", required=True, choices=("txt", "markdown", "html", "rtf", "docx", "srt"))
    p.add_argument("--composition-id", help="composition UUID, 5-char prefix, or project/composition URL")
    p.add_argument("--speaker-labels", default="changes", choices=("off", "changes", "every_paragraph"))
    p.add_argument("--include-markers", action="store_true")
    p.add_argument("--timecodes-frequency", type=float, help="interval in seconds (>0)")
    p.add_argument("--timecodes-paragraphs", action="store_true")
    p.add_argument("--timecodes-speakers", action="store_true")
    p.add_argument("--timecodes-markers", action="store_true")
    p.add_argument("--timecodes-offset", type=float, help="offset seconds for exported timecodes")
    p.add_argument("--out", help="write exported bytes to this file (required for docx)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_export_transcript)

    # publish
    pub = g.add_parser("publish", help="Publish, inspect, download, or withdraw adapter publications")
    pubsub = pub.add_subparsers(dest="adapter_publish_cmd", required=True, metavar="COMMAND")
    p = pubsub.add_parser("create", help="Queue a publication job via the publish adapter")
    p.add_argument("project_id")
    p.add_argument("--composition-id", help="composition UUID, prefix, or URL")
    p.add_argument("--media-type", choices=("Audio", "Video"))
    p.add_argument("--resolution", choices=("480p", "720p", "1080p", "1440p", "4K"))
    p.add_argument("--access-level", default="private", choices=("private", "unlisted", "public"))
    p.add_argument("--callback-url", help="public HTTPS callback URL")
    p.add_argument("--idempotency-key", help="Idempotency-Key header")
    _add_wait_flags(p)
    p.add_argument("--json", action="store_true", help="output JSON (JSON lines with --wait)")
    p.set_defaults(func=_publish_create)

    p = pubsub.add_parser("private", help="Immediately withdraw sharing / pin a finished render as private")
    p.add_argument("project_id")
    p.add_argument("--render-job-id", required=True, help="finished render job UUID to pin privately")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_publish_private)

    p = pubsub.add_parser("show", help="Fetch authenticated published project metadata and signed download URL")
    p.add_argument("slug", help="32-char hex published project slug")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_publish_show)

    p = pubsub.add_parser("shared", help="Fetch public/unlisted shared playback metadata (unauthenticated)")
    p.add_argument("slug", help="32-char hex published project slug")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_publish_shared)

    p = pubsub.add_parser("download", help="Download published or shared media (or VTT captions) using a signed token")
    p.add_argument("slug")
    p.add_argument("--token", required=True, help="signed media token")
    p.add_argument("--out", required=True, help="destination file path")
    p.add_argument("--shared", action="store_true", help="use unauthenticated /v1/studio/shared/{slug}/media/{token}")
    p.add_argument("--captions", action="store_true", help="download WebVTT subtitles instead of media")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_publish_download)

    p = pubsub.add_parser("playback", help="Download media or captions for a pinned playback revision")
    p.add_argument("slug")
    p.add_argument("revision", help="playback revision hex from X-Studio-Playback-Revision")
    p.add_argument("--out", required=True, help="destination file path")
    p.add_argument(
        "--shared", action="store_true", help="use unauthenticated /v1/studio/shared/{slug}/playback/{revision}"
    )
    p.add_argument("--captions", action="store_true", help="download WebVTT subtitles instead of media")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_publish_playback)

    # handoff
    ho = g.add_parser("handoff", help="Partner handoff links: issue, preview, redeem")
    hsub = ho.add_subparsers(dest="adapter_handoff_cmd", required=True, metavar="COMMAND")
    p = hsub.add_parser("issue", help="Issue a single-use partner import link")
    p.add_argument("--request", type=Path, help="full PartnerRequest JSON file")
    p.add_argument("--partner-drive-id", help="issuing partner tenant UUID")
    p.add_argument("--uri", help="approved public HTTPS media URL")
    p.add_argument("--name", help="optional plain display filename")
    p.add_argument("--start-offset", type=float, help="optional start offset in seconds (must be 0)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_handoff_issue)

    p = hsub.add_parser("preview", help="Preview a partner handoff nonce (POST /v1/studio/partner-handoffs/preview)")
    p.add_argument("nonce", help="43-char partner import token from the handoff URL fragment")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_handoff_preview)

    p = hsub.add_parser(
        "redeem", help="Redeem a partner handoff nonce into a workspace (POST /v1/studio/partner-handoffs/import)"
    )
    p.add_argument("nonce", help="43-char partner import token")
    p.add_argument("--drive-id", required=True, help="recipient workspace UUID")
    p.add_argument("--folder", default="/", help="destination project folder (default /)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=_handoff_redeem)
