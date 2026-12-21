"""`video-studio studio`: full CLI over the Studio editing API (studio_api.py and studio_workflow_api.py).

Every command calls the HTTP API via Client (`client.studio()`, `client.studio_text()`, `client.studio_bytes()`,
`client.upload_media()`, `client.job()`, `client.wait_for_job()`, `client.files()`, `client.download()`), supports
`--json` (one valid JSON document on stdout, nothing else), never prompts when `--yes` is set or stdin is not a TTY,
and returns non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

TRANSCRIPT_FORMATS = ("json", "txt", "srt", "vtt")
TIMELINE_FORMATS = ("otio", "fcpxml", "edl")
ASPECT_CHOICES = ("source", "9:16")
ANIMATE_FORMATS = ("short_reflection", "short_reflection_vertical", "long_listicle")
ANIMATE_ASPECTS = ("16:9", "9:16")
AUDIO_EFFECT_KINDS = ("music", "sfx")
WORKFLOW_STAGES = ("cut", "beat_plan", "look", "motion", "media_sound", "qa")
APPROVABLE_STAGES = ("look", "motion", "qa")
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


def _q(segment: str) -> str:
    return quote(str(segment), safe="")


def _project_path(project_id: str, suffix: str = "") -> str:
    return f"/v1/studio/projects/{_q(project_id)}{suffix}"


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _fail(message: str, *, code: str | None = None) -> int:
    from video_studio import cli_output

    if cli_output.is_json():
        return cli_output.emit_error(RuntimeError(message), code=code)
    print(f"error: {message}", file=sys.stderr)
    return 1


def _idempotency_kwargs(key: str | None) -> dict:
    return {"headers": {"Idempotency-Key": key}} if key else {}


def _load_json_arg(raw_json: str | None, file_path: str | None, label: str) -> object:
    if raw_json is not None and file_path is not None:
        raise ValueError(f"give either --{label}-json or --{label}-file, not both")
    if file_path is not None:
        path = Path(file_path).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read {path}: {exc}") from exc
    elif raw_json is not None:
        text = raw_json
    else:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON for {label}: {exc}") from exc


def _safe_download_target(folder: Path, file_name: str) -> Path:
    if file_name in {"", ".", ".."} or "/" in file_name or "\\" in file_name or Path(file_name).name != file_name:
        raise ValueError(f"unsafe download file name: {file_name!r}")
    root = folder.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / file_name
    if dest.is_symlink() or not dest.resolve().is_relative_to(root):
        raise ValueError(f"refusing to write outside destination folder: {file_name!r}")
    return dest


def _safe_write_file(dest: Path, content: bytes) -> Path:
    target = dest.expanduser()
    if target.is_symlink() or target.is_dir():
        raise ValueError(f"refusing to overwrite symlink or directory: {dest}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


def _download_job_files(client, job_id: str, out_dir: Path, only_file: str | None = None) -> dict[str, str]:
    links = client.files(job_id)
    if not isinstance(links, dict):
        raise ValueError("unexpected response from job files endpoint")
    if only_file is not None:
        if only_file not in links:
            available = ", ".join(sorted(links)) or "(none)"
            raise ValueError(f"file {only_file!r} not found in job {job_id}; available: {available}")
        selected = {only_file: links[only_file]}
    else:
        selected = links
    saved: dict[str, str] = {}
    for name, url in selected.items():
        target = _safe_download_target(out_dir, name)
        client.download(url, target)
        saved[name] = str(target)
    return saved


def _maybe_wait_and_download(
    client,
    job: dict,
    *,
    wait: bool,
    timeout: float,
    download_dir: str | None = None,
    as_json: bool = False,
) -> tuple[dict, int]:
    """Wait for a Studio job when requested and optionally download its files. Returns (payload, exit_code)."""
    if download_dir is not None:
        wait = True
    if not wait:
        return job, 0
    finished = client.wait_for_job(str(job["id"]), timeout_s=timeout)
    status_val = finished.get("status")
    if status_val != "succeeded":
        if not as_json:
            reason = finished.get("error") or finished.get("detail") or f"status={status_val}"
            print(f"error: job {finished['id']} {status_val}: {reason}", file=sys.stderr)
        return finished, 1
    if download_dir is not None:
        saved = _download_job_files(client, str(finished["id"]), Path(download_dir))
        finished = {**finished, "downloaded": saved}
    return finished, 0


def _print_project(project: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    t = Table(title=f"Studio project {project['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in (
        "id",
        "name",
        "folder",
        "kind",
        "status",
        "duration_ms",
        "edited_duration_ms",
        "words",
        "active_edits",
        "upload_id",
        "source_job_id",
        "tts_voice",
        "created_at",
        "updated_at",
    ):
        t.add_row(key, "" if project.get(key) is None else str(project[key]))
    cli._console().print(t)


def _print_projects_table(rows: list[dict], title: str = "Studio projects") -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    if not rows:
        console.print("no studio projects found")
        return
    t = Table(title=f"{title} ({len(rows)})")
    for col in ("id", "name", "folder", "kind", "status", "words", "edits", "duration_ms"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("name", "")),
            str(row.get("folder", "")),
            str(row.get("kind", "")),
            str(row.get("status", "")),
            str(row.get("words", "")),
            str(row.get("active_edits", "")),
            "" if row.get("edited_duration_ms") is None else str(row.get("edited_duration_ms")),
        )
    console.print(t)


def _print_job(job: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    t = Table(title=f"Studio job {job.get('id', '')}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in ("id", "kind", "topic", "status", "stage", "progress", "detail", "error", "created_at"):
        if key in job and job[key] is not None:
            t.add_row(key, str(job[key]))
    if job.get("result") is not None:
        t.add_row("result", json.dumps(job["result"], ensure_ascii=False))
    if job.get("downloaded"):
        t.add_row("downloaded", json.dumps(job["downloaded"], ensure_ascii=False))
    cli._console().print(t)


def _print_edit_applied(result: dict) -> None:
    from video_studio import cli

    edit = result.get("edit") or {}
    diff = edit.get("diff") or {}
    project = result.get("project") or {}
    console = cli._console()
    console.print(
        f"edit #{edit.get('seq')} ({edit.get('label', '')}): "
        f"{diff.get('changed_ms', 0)} ms change, "
        f"project duration {project.get('edited_duration_ms')} ms, "
        f"active edits: {project.get('active_edits')}"
    )


def _print_workflow(workflow: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    console.print(
        f"workflow {workflow.get('id')}  project {workflow.get('project_id')}  "
        f"rev {workflow.get('revision')}  next: {workflow.get('next_action')}"
    )
    t = Table(title="Editing workflow stages")
    for col in ("stage", "state", "sha256", "previews"):
        t.add_column(col)
    for stage in workflow.get("stages") or []:
        record = stage.get("record") or {}
        previews = ", ".join(p.get("name", "") for p in (stage.get("previews") or []))
        t.add_row(
            str(stage.get("stage", "")),
            str(stage.get("state", "")),
            str(record.get("sha256") or "")[:16],
            previews,
        )
    console.print(t)


# ---------- media handlers ----------


def _media_add(args: argparse.Namespace) -> int:
    from video_studio import cli

    path = Path(args.file).expanduser()
    if not path.is_file():
        return _fail(f"file not found: {path}")
    project = cli._client().upload_media(path, name=args.name, folder=args.folder)
    if args.json:
        _emit_json(project)
        return 0
    _print_project(project)
    return 0


def _media_import(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"url": args.url, "folder": args.folder}
    if args.filename is not None:
        body["filename"] = args.filename
    if args.name is not None:
        body["name"] = args.name
    client = cli._client()
    job = client.studio("POST", "/v1/studio/media/import", json=body, **_idempotency_kwargs(args.idempotency_key))
    payload, rc = _maybe_wait_and_download(client, job, wait=args.wait, timeout=args.timeout, as_json=args.json)
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _media_list(args: argparse.Namespace) -> int:
    from video_studio import cli

    params: dict = {"limit": args.limit, "recursive": str(args.recursive).lower()}
    if args.folder is not None:
        params["folder"] = args.folder
    if args.query is not None:
        params["q"] = args.query
    if args.before is not None:
        params["before"] = args.before
    rows = cli._client().studio("GET", "/v1/studio/projects", params=params)
    if args.kind is not None:
        rows = [r for r in rows if r.get("kind") == args.kind]
    if args.json:
        _emit_json(rows)
        return 0
    _print_projects_table(rows, title="Studio media")
    return 0


def _media_source(args: argparse.Namespace) -> int:
    from video_studio import cli

    source = cli._client().studio("GET", _project_path(args.project_id, f"/sources/{_q(args.asset_id)}"))
    if args.json:
        _emit_json(source)
        return 0
    from rich.table import Table

    t = Table(title=f"Source {source.get('asset_id', '')}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in ("asset_id", "name", "type", "duration"):
        t.add_row(key, "" if source.get(key) is None else str(source[key]))
    cli._console().print(t)
    return 0


# ---------- projects handlers ----------


def _projects_list(args: argparse.Namespace) -> int:
    from video_studio import cli

    params: dict = {"limit": args.limit, "recursive": str(args.recursive).lower()}
    if args.folder is not None:
        params["folder"] = args.folder
    if args.query is not None:
        params["q"] = args.query
    if args.before is not None:
        params["before"] = args.before
    rows = cli._client().studio("GET", "/v1/studio/projects", params=params)
    if args.json:
        _emit_json(rows)
        return 0
    _print_projects_table(rows)
    return 0


def _projects_create(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"folder": args.folder}
    if args.upload_id is not None:
        body["upload_id"] = args.upload_id
    if args.job_id is not None:
        body["job_id"] = args.job_id
    if args.name is not None:
        body["name"] = args.name
    project = cli._client().studio("POST", "/v1/studio/projects", json=body)
    if args.json:
        _emit_json(project)
        return 0
    _print_project(project)
    return 0


def _projects_show(args: argparse.Namespace) -> int:
    from video_studio import cli

    project = cli._client().studio("GET", _project_path(args.project_id))
    if args.json:
        _emit_json(project)
        return 0
    _print_project(project)
    return 0


def _projects_update(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {}
    if args.name is not None:
        body["name"] = args.name
    if args.folder is not None:
        body["folder"] = args.folder
    if not body:
        return _fail("nothing to update: provide --name and/or --folder")
    project = cli._client().studio("PATCH", _project_path(args.project_id), json=body)
    if args.json:
        _emit_json(project)
        return 0
    _print_project(project)
    return 0


def _projects_delete(args: argparse.Namespace) -> int:
    from video_studio import cli

    if not args.yes:
        from video_studio import cli_output

        if cli_output.current_context().explicit_no_input:
            cli_output.require_interactive("confirmation required: pass --yes when running with --no-input", args=args)
        if not sys.stdin.isatty():
            return _fail("refusing to delete without --yes in non-interactive mode")
        question = f"Delete studio project {args.project_id[:8]}? Its transcript and edit history will be removed."
        if not cli.confirm_delete(cli._console(), question, False):
            return 1
    deleted = cli._client().studio("DELETE", _project_path(args.project_id))
    if args.json:
        _emit_json(deleted)
        return 0
    cli._console().print(f"deleted studio project {deleted.get('id', args.project_id)}")
    return 0


# ---------- folders handlers ----------


def _folders_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    rows = cli._client().studio("GET", "/v1/studio/folders")
    if args.json:
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("no studio folders yet")
        return 0
    t = Table(title="Studio folders")
    t.add_column("folder")
    t.add_column("projects")
    for row in rows:
        t.add_row(str(row.get("folder", "")), str(row.get("projects", 0)))
    console.print(t)
    return 0


def _folders_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    params: dict = {"limit": args.limit}
    if args.cursor is not None:
        params["cursor"] = args.cursor
    page = cli._client().studio("GET", f"/v1/studio/project-folders/{_q(args.folder_id)}", params=params)
    if args.json:
        _emit_json(page)
        return 0
    console = cli._console()
    console.print(f"folder {page.get('path')} ({page.get('id')})")
    if page.get("folders"):
        ft = Table(title="Subfolders")
        ft.add_column("id")
        ft.add_column("name")
        ft.add_column("path")
        for f in page["folders"]:
            ft.add_row(str(f["id"]), str(f["name"]), str(f["path"]))
        console.print(ft)
    if page.get("projects"):
        pt = Table(title="Projects")
        pt.add_column("id")
        pt.add_column("name")
        for p in page["projects"]:
            pt.add_row(str(p["id"]), str(p["name"]))
        console.print(pt)
    if page.get("next_cursor"):
        console.print(f"next cursor: {page['next_cursor']}")
    return 0


# ---------- transcription & transcript handlers ----------


def _transcribe(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {}
    if args.model is not None:
        body["model"] = args.model
    if args.language is not None:
        body["language"] = args.language
    if args.reference_file is not None:
        path = Path(args.reference_file).expanduser()
        try:
            body["reference_text"] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return _fail(f"cannot read reference file {path}: {exc}")
    elif args.reference_text is not None:
        body["reference_text"] = args.reference_text
    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, "/transcribe"),
        json=body,
        **_idempotency_kwargs(args.idempotency_key),
    )
    payload, rc = _maybe_wait_and_download(client, job, wait=args.wait, timeout=args.timeout, as_json=args.json)
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _transcript_show(args: argparse.Namespace) -> int:
    from video_studio import cli

    params = {"format": args.format, "edited": str(args.edited).lower()}
    text = cli._client().studio_text(_project_path(args.project_id, "/transcript"), params)
    if args.json:
        if args.format == "json":
            try:
                _emit_json(json.loads(text))
                return 0
            except json.JSONDecodeError:
                pass
        _emit_json({"project_id": args.project_id, "format": args.format, "edited": args.edited, "content": text})
        return 0
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _transcript_export(args: argparse.Namespace) -> int:
    from video_studio import cli

    params = {"format": args.format, "edited": str(args.edited).lower()}
    text = cli._client().studio_text(_project_path(args.project_id, "/transcript"), params)
    if args.output is not None:
        try:
            encoded = text.encode("utf-8")
            written = _safe_write_file(Path(args.output), encoded)
        except (OSError, ValueError) as exc:
            return _fail(str(exc))
        if args.json:
            _emit_json(
                {
                    "project_id": args.project_id,
                    "format": args.format,
                    "edited": args.edited,
                    "output": str(written),
                    "bytes": len(encoded),
                }
            )
            return 0
        cli._console().print(f"exported transcript ({args.format}) to {written} ({len(encoded)} bytes)")
        return 0
    if args.json:
        if args.format == "json":
            try:
                _emit_json(json.loads(text))
                return 0
            except json.JSONDecodeError:
                pass
        _emit_json({"project_id": args.project_id, "format": args.format, "edited": args.edited, "content": text})
        return 0
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


# ---------- edits handlers ----------


def _parse_int_pair(spec: str, flag_name: str, *, allow_single: bool = False) -> tuple[int, int]:
    parts = spec.split(":")
    if allow_single and len(parts) == 1:
        parts = [parts[0], parts[0]]
    if len(parts) != 2:
        raise ValueError(f"{flag_name} expects A:B (got {spec!r})")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"{flag_name} expects integer values (got {spec!r})") from exc


def _parse_move_spec(spec: str) -> dict:
    parts = spec.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"--move-words expects FROM:TO or FROM:TO:BEFORE (got {spec!r})")
    try:
        from_w = int(parts[0])
        to_w = int(parts[1])
        before_w = int(parts[2]) if len(parts) == 3 and parts[2] != "" else None
    except ValueError as exc:
        raise ValueError(f"--move-words expects integers (got {spec!r})") from exc
    op: dict = {"op": "move_words", "from_word": from_w, "to_word": to_w}
    if before_w is not None:
        op["before_word"] = before_w
    return op


def _edits_apply(args: argparse.Namespace) -> int:
    from video_studio import cli

    ops: list[dict] = []
    label = args.label
    try:
        loaded = _load_json_arg(args.ops_json, args.ops_file, "ops")
        if loaded is not None:
            if isinstance(loaded, dict):
                raw_ops = loaded.get("ops")
                if not isinstance(raw_ops, list):
                    raise ValueError("ops JSON object must contain an 'ops' list")
                ops.extend(raw_ops)
                if label is None and loaded.get("label") is not None:
                    label = str(loaded["label"])
            elif isinstance(loaded, list):
                ops.extend(loaded)
            else:
                raise ValueError("ops JSON must be a list of operations or an object with 'ops'")
        for spec in args.delete_words:
            a, b = _parse_int_pair(spec, "--delete-words", allow_single=True)
            ops.append({"op": "delete_words", "from_word": a, "to_word": b})
        for spec in args.keep_words:
            a, b = _parse_int_pair(spec, "--keep-words", allow_single=True)
            ops.append({"op": "keep_words", "from_word": a, "to_word": b})
        for spec in args.delete_range:
            a, b = _parse_int_pair(spec, "--delete-range")
            ops.append({"op": "delete_range", "start_ms": a, "end_ms": b})
        for spec in args.keep_range:
            a, b = _parse_int_pair(spec, "--keep-range")
            ops.append({"op": "keep_range", "start_ms": a, "end_ms": b})
        for spec in args.move_words:
            ops.append(_parse_move_spec(spec))
        if args.remove_fillers or args.filler_word:
            ops.append({"op": "remove_fillers", "words": list(args.filler_word)})
        if args.remove_silences:
            ops.append({"op": "remove_silences", "min_silence_ms": args.min_silence_ms, "keep_ms": args.keep_ms})
        if args.reset:
            ops.append({"op": "reset"})
    except ValueError as exc:
        return _fail(str(exc))

    if not ops:
        return _fail(
            "no edit operations given: use --ops-json, --ops-file, --delete-words, --keep-words, "
            "--delete-range, --keep-range, --move-words, --remove-fillers, --remove-silences, or --reset"
        )
    body: dict = {"ops": ops}
    if label is not None:
        body["label"] = label
    result = cli._client().studio("POST", _project_path(args.project_id, "/edits"), json=body)
    if args.json:
        _emit_json(result)
        return 0
    _print_edit_applied(result)
    return 0


def _edits_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    edits = cli._client().studio("GET", _project_path(args.project_id, "/edits"))
    if args.json:
        _emit_json(edits)
        return 0
    console = cli._console()
    if not edits:
        console.print("no edits yet")
        return 0
    t = Table(title=f"Edits ({len(edits)})")
    for col in ("seq", "label", "actor", "undone", "changed_ms", "created_at"):
        t.add_column(col)
    for e in edits:
        diff = e.get("diff") or {}
        t.add_row(
            str(e.get("seq", "")),
            str(e.get("label", "")),
            str(e.get("actor", "")),
            "yes" if e.get("undone") else "no",
            str(diff.get("changed_ms", "")),
            str(e.get("created_at", "")),
        )
    console.print(t)
    return 0


def _edits_undo(args: argparse.Namespace) -> int:
    from video_studio import cli

    result = cli._client().studio("POST", _project_path(args.project_id, "/edits/undo"))
    if args.json:
        _emit_json(result)
        return 0
    _print_edit_applied(result)
    return 0


def _edits_redo(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    history = client.studio("GET", _project_path(args.project_id, "/edits"))
    if not history:
        return _fail("there is no undone edit to redo")
    ordered = sorted(history, key=lambda e: int(e.get("seq", 0)))
    if args.seq is not None:
        target = next((e for e in ordered if e.get("seq") == args.seq and e.get("undone")), None)
        if target is None:
            return _fail(f"undone edit seq {args.seq} not found")
    else:
        last_active_seq = max((int(e["seq"]) for e in ordered if not e.get("undone")), default=-1)
        candidates = [e for e in ordered if e.get("undone") and int(e["seq"]) > last_active_seq]
        if not candidates:
            return _fail("there is no undone edit to redo")
        target = candidates[0]
    body: dict = {"ops": target["ops"]}
    if args.label is not None:
        body["label"] = args.label
    elif target.get("label"):
        body["label"] = f"redo: {target['label']}"[:200]
    result = client.studio("POST", _project_path(args.project_id, "/edits"), json=body)
    if args.json:
        _emit_json(result)
        return 0
    _print_edit_applied(result)
    return 0


# ---------- render handlers ----------


def _render_start(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"aspect": args.aspect, "normalize": not args.no_normalize}
    if args.caption_style is not None:
        body["caption_style"] = args.caption_style
    if args.editing_look_sha256 is not None:
        body["editing_look_sha256"] = args.editing_look_sha256
    if args.editing_workflow_project_id is not None:
        body["editing_workflow_project_id"] = args.editing_workflow_project_id
    try:
        soundtrack = _load_json_arg(args.soundtrack_json, args.soundtrack_file, "soundtrack")
        if soundtrack is not None:
            if not isinstance(soundtrack, dict):
                raise ValueError("soundtrack JSON must be an object")
            body["soundtrack"] = soundtrack
        broll = _load_json_arg(args.broll_json, args.broll_file, "broll")
        if broll is not None:
            if not isinstance(broll, list):
                raise ValueError("broll JSON must be a list of placements")
            body["broll"] = broll
    except ValueError as exc:
        return _fail(str(exc))

    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, "/render"),
        json=body,
        **_idempotency_kwargs(args.idempotency_key),
    )
    try:
        payload, rc = _maybe_wait_and_download(
            client,
            job,
            wait=args.wait,
            timeout=args.timeout,
            download_dir=args.download,
            as_json=args.json,
        )
    except (OSError, ValueError) as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _render_status(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    if args.wait:
        job = client.wait_for_job(args.job_id, timeout_s=args.timeout)
        rc = 0 if job.get("status") == "succeeded" else 1
        if rc != 0 and not args.json:
            reason = job.get("error") or job.get("detail") or f"status={job.get('status')}"
            print(f"error: job {job['id']} {job.get('status')}: {reason}", file=sys.stderr)
    else:
        job = client.job(args.job_id)
        rc = 0
    if args.json:
        _emit_json(job)
        return rc
    _print_job(job)
    return rc


def _render_download(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    try:
        saved = _download_job_files(client, args.job_id, Path(args.out), only_file=args.file)
    except (OSError, ValueError) as exc:
        return _fail(str(exc))
    result = {"job_id": args.job_id, "files": saved}
    if args.json:
        _emit_json(result)
        return 0
    console = cli._console()
    for name, dest in saved.items():
        console.print(f"downloaded {name} -> {dest}")
    return 0


# ---------- clips, cleanup, revoice, timeline, instructions ----------


def _clips(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {
        "count": args.count,
        "min_seconds": args.min_seconds,
        "max_seconds": args.max_seconds,
        "caption_style": None if args.no_captions else args.caption_style,
    }
    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, "/clips"),
        json=body,
        **_idempotency_kwargs(args.idempotency_key),
    )
    try:
        payload, rc = _maybe_wait_and_download(
            client,
            job,
            wait=args.wait,
            timeout=args.timeout,
            download_dir=args.download,
            as_json=args.json,
        )
    except (OSError, ValueError) as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _cleanup_audio(args: argparse.Namespace) -> int:
    from video_studio import cli

    body = {"denoise": not args.no_denoise, "eq": not args.no_eq, "target_lufs": args.target_lufs}
    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, "/cleanup"),
        json=body,
        **_idempotency_kwargs(args.idempotency_key),
    )
    payload, rc = _maybe_wait_and_download(client, job, wait=args.wait, timeout=args.timeout, as_json=args.json)
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _cleanup_fillers(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"ops": [{"op": "remove_fillers", "words": list(args.word)}]}
    if args.label is not None:
        body["label"] = args.label
    result = cli._client().studio("POST", _project_path(args.project_id, "/edits"), json=body)
    if args.json:
        _emit_json(result)
        return 0
    _print_edit_applied(result)
    return 0


def _cleanup_silence(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {
        "ops": [{"op": "remove_silences", "min_silence_ms": args.min_silence_ms, "keep_ms": args.keep_ms}],
    }
    if args.label is not None:
        body["label"] = args.label
    result = cli._client().studio("POST", _project_path(args.project_id, "/edits"), json=body)
    if args.json:
        _emit_json(result)
        return 0
    _print_edit_applied(result)
    return 0


def _cleanup_all(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {
        "ops": [
            {"op": "remove_fillers", "words": list(args.word)},
            {"op": "remove_silences", "min_silence_ms": args.min_silence_ms, "keep_ms": args.keep_ms},
        ],
    }
    if args.label is not None:
        body["label"] = args.label
    result = cli._client().studio("POST", _project_path(args.project_id, "/edits"), json=body)
    if args.json:
        _emit_json(result)
        return 0
    _print_edit_applied(result)
    return 0


def _revoice(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"from_word": args.from_word, "to_word": args.to_word, "text": args.text}
    if args.voice is not None:
        body["voice"] = args.voice
    if args.speed is not None:
        body["speed"] = args.speed
    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, "/revoice"),
        json=body,
        **_idempotency_kwargs(args.idempotency_key),
    )
    payload, rc = _maybe_wait_and_download(client, job, wait=args.wait, timeout=args.timeout, as_json=args.json)
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _timeline_show(args: argparse.Namespace) -> int:
    from video_studio import cli

    text = cli._client().studio_text(_project_path(args.project_id, "/timeline"), {"format": args.format})
    if args.json:
        if args.format == "otio":
            try:
                _emit_json(json.loads(text))
                return 0
            except json.JSONDecodeError:
                pass
        _emit_json({"project_id": args.project_id, "format": args.format, "content": text})
        return 0
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _timeline_export(args: argparse.Namespace) -> int:
    from video_studio import cli

    text = cli._client().studio_text(_project_path(args.project_id, "/timeline"), {"format": args.format})
    if args.output is not None:
        try:
            encoded = text.encode("utf-8")
            written = _safe_write_file(Path(args.output), encoded)
        except (OSError, ValueError) as exc:
            return _fail(str(exc))
        if args.json:
            _emit_json(
                {
                    "project_id": args.project_id,
                    "format": args.format,
                    "output": str(written),
                    "bytes": len(encoded),
                }
            )
            return 0
        cli._console().print(f"exported timeline ({args.format}) to {written} ({len(encoded)} bytes)")
        return 0
    if args.json:
        if args.format == "otio":
            try:
                _emit_json(json.loads(text))
                return 0
            except json.JSONDecodeError:
                pass
        _emit_json({"project_id": args.project_id, "format": args.format, "content": text})
        return 0
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _instructions(args: argparse.Namespace) -> int:
    from video_studio import cli

    text = " ".join(args.instruction).strip()
    if not text:
        return _fail("instruction must not be empty")
    result = cli._client().studio(
        "POST",
        _project_path(args.project_id, "/instructions"),
        json={"instruction": text, "render": args.render},
    )
    if args.json:
        _emit_json(result)
        return 0
    console = cli._console()
    console.print(f"status: {result.get('status')}  edits: {len(result.get('edits') or [])}")
    if result.get("reply"):
        console.print(str(result["reply"]), markup=False, highlight=False)
    if result.get("jobs"):
        console.print(f"jobs: {', '.join(str(j) for j in result['jobs'])}")
    return 0


# ---------- markers handlers ----------


def _print_markers(marker_set: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    console.print(f"revision: {marker_set.get('revision', '')}")
    items = marker_set.get("markers") or []
    if not items:
        console.print("no markers")
        return
    t = Table(title=f"Markers ({len(items)})")
    for col in ("id", "source_ms", "label"):
        t.add_column(col)
    for m in items:
        t.add_row(str(m.get("id", "")), str(m.get("source_ms", "")), str(m.get("label", "")))
    console.print(t)


def _markers_list(args: argparse.Namespace) -> int:
    from video_studio import cli

    result = cli._client().studio("GET", _project_path(args.project_id, "/markers"))
    if args.json:
        _emit_json(result)
        return 0
    _print_markers(result)
    return 0


def _markers_set(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        loaded = _load_json_arg(args.markers_json, args.file, "markers")
    except ValueError as exc:
        return _fail(str(exc))
    if loaded is None:
        return _fail("give --markers-json or --file")
    expected_revision = args.expected_revision
    if isinstance(loaded, dict):
        items = loaded.get("markers")
        if not isinstance(items, list):
            return _fail("markers JSON object must contain a 'markers' list")
        if expected_revision is None:
            expected_revision = loaded.get("expected_revision") or loaded.get("revision")
    elif isinstance(loaded, list):
        items = loaded
    else:
        return _fail("markers JSON must be a list or an object with 'markers'")

    normalized = []
    for item in items:
        if not isinstance(item, dict):
            return _fail("each marker must be a JSON object with source_ms and label")
        entry = dict(item)
        entry.setdefault("id", str(uuid.uuid4()))
        normalized.append(entry)

    client = cli._client()
    if expected_revision is None:
        current = client.studio("GET", _project_path(args.project_id, "/markers"))
        expected_revision = current["revision"]
    result = client.studio(
        "PUT",
        _project_path(args.project_id, "/markers"),
        json={"expected_revision": expected_revision, "markers": normalized},
    )
    if args.json:
        _emit_json(result)
        return 0
    _print_markers(result)
    return 0


def _markers_add(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    current = client.studio("GET", _project_path(args.project_id, "/markers"))
    expected_revision = args.expected_revision or current["revision"]
    items = list(current.get("markers") or [])
    items.append({"id": args.id or str(uuid.uuid4()), "source_ms": args.ms, "label": args.label})
    result = client.studio(
        "PUT",
        _project_path(args.project_id, "/markers"),
        json={"expected_revision": expected_revision, "markers": items},
    )
    if args.json:
        _emit_json(result)
        return 0
    _print_markers(result)
    return 0


def _markers_clear(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    expected_revision = args.expected_revision
    if expected_revision is None:
        expected_revision = client.studio("GET", _project_path(args.project_id, "/markers"))["revision"]
    result = client.studio(
        "PUT",
        _project_path(args.project_id, "/markers"),
        json={"expected_revision": expected_revision, "markers": []},
    )
    if args.json:
        _emit_json(result)
        return 0
    _print_markers(result)
    return 0


# ---------- compositions handlers ----------


def _parse_clip_spec(spec: str) -> dict:
    asset_id, sep, flag = spec.partition(":")
    if not asset_id:
        raise ValueError(f"invalid --clip value {spec!r}; expected ASSET_ID or ASSET_ID:mute")
    if sep and flag not in ("mute", "unmute"):
        raise ValueError(f"invalid --clip suffix {flag!r}; expected 'mute' or 'unmute'")
    return {"asset_id": asset_id, "mute": flag == "mute"}


def _compositions_create(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        graph = _load_json_arg(args.graph_json, args.graph_file, "graph")
        if graph is not None:
            if not isinstance(graph, dict):
                raise ValueError("graph JSON must be an object")
            if args.clip:
                raise ValueError("use either --graph-json/--graph-file or --clip, not both")
        else:
            if not args.clip:
                raise ValueError("provide --graph-json, --graph-file, or at least one --clip ASSET_ID[:mute]")
            graph = {
                "version": "1",
                "width": args.width,
                "height": args.height,
                "clips": [_parse_clip_spec(c) for c in args.clip],
            }
    except ValueError as exc:
        return _fail(str(exc))

    client = cli._client()
    receipt = client.studio(
        "POST",
        _project_path(args.project_id, "/compositions"),
        json={"name": args.name, "graph": graph},
        **_idempotency_kwargs(args.idempotency_key),
    )
    rc = 0
    payload: dict = dict(receipt)
    if args.wait:
        finished = client.wait_for_job(str(receipt["job_id"]), timeout_s=args.timeout)
        payload["job"] = finished
        if finished.get("status") != "succeeded":
            rc = 1
            if not args.json:
                reason = finished.get("error") or finished.get("detail") or f"status={finished.get('status')}"
                print(f"error: composition job {finished['id']} {finished.get('status')}: {reason}", file=sys.stderr)
    if args.json:
        _emit_json(payload)
        return rc
    cli._console().print(
        f"composition queued: job {receipt.get('job_id')} -> output project {receipt.get('project_id')}"
    )
    if "job" in payload:
        _print_job(payload["job"])
    return rc


def _compositions_render(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, f"/compositions/{_q(args.composition_id)}/render"),
        **_idempotency_kwargs(args.idempotency_key),
    )
    try:
        payload, rc = _maybe_wait_and_download(
            client,
            job,
            wait=args.wait,
            timeout=args.timeout,
            download_dir=args.download,
            as_json=args.json,
        )
    except (OSError, ValueError) as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


# ---------- audio-effects, animate, usage, capabilities ----------


def _audio_effects(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    params: dict = {"limit": args.limit}
    if args.kind is not None:
        params["kind"] = args.kind
    rows = cli._client().studio("GET", "/v1/studio/audio-effects", params=params)
    if args.json:
        _emit_json(rows)
        return 0
    console = cli._console()
    if not rows:
        console.print("no audio effects configured")
        return 0
    t = Table(title=f"Studio audio effects ({len(rows)})")
    for col in ("id", "kind", "duration_ms", "license", "tags", "file_present"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("kind", "")),
            str(row.get("duration_ms", "")),
            str(row.get("license", "")),
            ", ".join(row.get("tags") or []),
            "yes" if row.get("file_present") else "no",
        )
    console.print(t)
    return 0


def _animate(args: argparse.Namespace) -> int:
    from video_studio import cli

    body: dict = {"topic": args.topic, "format": args.format, "aspect": args.aspect, "folder": args.folder}
    if args.name is not None:
        body["name"] = args.name
    client = cli._client()
    job = client.studio("POST", "/v1/studio/animations", json=body, **_idempotency_kwargs(args.idempotency_key))
    payload, rc = _maybe_wait_and_download(client, job, wait=args.wait, timeout=args.timeout, as_json=args.json)
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _usage(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli

    data = cli._client().studio("GET", "/v1/studio/usage", params={"days": args.days})
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    console.print(f"Studio usage over last {data.get('days')} days (since {data.get('since')})")
    totals = data.get("totals") or {}
    if not totals:
        console.print("no studio usage recorded in this window")
        return 0
    t = Table(title="Totals")
    t.add_column("metric")
    t.add_column("details")
    for metric, info in totals.items():
        t.add_row(str(metric), json.dumps(info, ensure_ascii=False))
    console.print(t)
    return 0


def _capabilities(args: argparse.Namespace) -> int:
    from video_studio import cli

    data = cli._client().studio("GET", "/v1/studio/capabilities")
    if args.json:
        _emit_json(data)
        return 0
    from rich.table import Table

    t = Table(title="Studio capabilities", show_header=False)
    t.add_column("capability", style="bold")
    t.add_column("value")
    for key, val in data.items():
        t.add_row(str(key), json.dumps(val, ensure_ascii=False))
    cli._console().print(t)
    return 0


# ---------- workflow handlers (studio_workflow_api.py) ----------


def _workflow_start(args: argparse.Namespace) -> int:
    from video_studio import cli

    body = {"brief": args.brief, "expected_revision": args.expected_revision}
    workflow = cli._client().studio("PUT", _project_path(args.project_id, "/editing-workflow"), json=body)
    if args.json:
        _emit_json(workflow)
        return 0
    _print_workflow(workflow)
    return 0


def _workflow_status(args: argparse.Namespace) -> int:
    from video_studio import cli

    workflow = cli._client().studio("GET", _project_path(args.project_id, "/editing-workflow"))
    if args.json:
        _emit_json(workflow)
        return 0
    _print_workflow(workflow)
    return 0


def _workflow_run(args: argparse.Namespace) -> int:
    from video_studio import cli

    try:
        loaded = _load_json_arg(args.stage_json, args.stage_file, "stage")
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ValueError("stage JSON must be an object")
            body = dict(loaded)
            if args.stage is not None:
                body["stage"] = args.stage
            if args.expected_revision is not None:
                body["expected_revision"] = args.expected_revision
        else:
            if args.stage is None:
                raise ValueError("provide --stage-json, --stage-file, or --stage STAGE")
            if args.expected_revision is None:
                raise ValueError("--expected-revision is required when building a stage from flags")
            body = {"stage": args.stage, "expected_revision": args.expected_revision}
            if args.stage == "cut":
                if not args.render_job_id:
                    raise ValueError("cut stage requires --render-job-id")
                body["render_job_id"] = args.render_job_id
                if args.notes is not None:
                    body["notes"] = args.notes
            elif args.stage == "motion":
                if not args.sample_job_id:
                    raise ValueError("motion stage requires --sample-job-id")
                body["sample_job_id"] = args.sample_job_id
                if args.notes is not None:
                    body["notes"] = args.notes
            elif args.stage == "media_sound":
                if not args.render_job_id:
                    raise ValueError("media_sound stage requires --render-job-id")
                body["render_job_id"] = args.render_job_id
                if args.cleanup_job_id is not None:
                    body["cleanup_job_id"] = args.cleanup_job_id
                if args.notes is not None:
                    body["notes"] = args.notes
            elif args.stage == "qa":
                if not args.render_job_id:
                    raise ValueError("qa stage requires --render-job-id")
                body["render_job_id"] = args.render_job_id
            else:
                raise ValueError(f"{args.stage} stage requires --stage-json or --stage-file")
    except ValueError as exc:
        return _fail(str(exc))

    client = cli._client()
    job = client.studio(
        "POST",
        _project_path(args.project_id, "/editing-workflow/stages"),
        json=body,
        **_idempotency_kwargs(args.idempotency_key),
    )
    payload, rc = _maybe_wait_and_download(client, job, wait=args.wait, timeout=args.timeout, as_json=args.json)
    if args.json:
        _emit_json(payload)
        return rc
    _print_job(payload)
    return rc


def _workflow_approve(args: argparse.Namespace) -> int:
    from video_studio import cli

    body = {
        "expected_revision": args.expected_revision,
        "artifact_sha256": args.artifact_sha256,
        "visual_reviewed": args.visual_reviewed,
        "audio_listened": args.audio_listened,
        "lip_sync_reviewed": args.lip_sync_reviewed,
    }
    workflow = cli._client().studio(
        "POST",
        _project_path(args.project_id, f"/editing-workflow/stages/{_q(args.stage)}/approve"),
        json=body,
    )
    if args.json:
        _emit_json(workflow)
        return 0
    _print_workflow(workflow)
    return 0


def _workflow_reject(args: argparse.Namespace) -> int:
    from video_studio import cli

    client = cli._client()
    current = client.studio("GET", _project_path(args.project_id, "/editing-workflow"))
    expected_revision = args.expected_revision if args.expected_revision is not None else current["revision"]
    if args.brief is not None:
        new_brief = args.brief
    else:
        reason = args.reason.strip()
        if not reason:
            return _fail("--reason must not be empty")
        stage_prefix = f" ({args.stage})" if args.stage else ""
        new_brief = f"{current['brief'].rstrip()}\n\nRevision requested{stage_prefix}: {reason}"
    if len(new_brief) > 4000:
        return _fail("revised brief exceeds 4000 characters; pass --brief explicitly")
    if new_brief == current["brief"]:
        return _fail("revised brief matches the current brief; provide a distinct --reason or --brief")
    workflow = client.studio(
        "PUT",
        _project_path(args.project_id, "/editing-workflow"),
        json={"brief": new_brief, "expected_revision": expected_revision},
    )
    if args.json:
        _emit_json(workflow)
        return 0
    _print_workflow(workflow)
    return 0


def _workflow_preview(args: argparse.Namespace) -> int:
    from video_studio import cli

    path = _project_path(args.project_id, f"/editing-workflow/previews/{_q(args.stage_hash)}/{_q(args.name)}")
    content = cli._client().studio_bytes(path)
    try:
        written = _safe_write_file(Path(args.output), content)
    except (OSError, ValueError) as exc:
        return _fail(str(exc))
    if args.json:
        _emit_json(
            {
                "project_id": args.project_id,
                "stage_hash": args.stage_hash,
                "name": args.name,
                "output": str(written),
                "bytes": len(content),
            }
        )
        return 0
    cli._console().print(f"saved preview {args.name} to {written} ({len(content)} bytes)")
    return 0


# ---------- parser registration ----------


def _add_json_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit one JSON document on stdout")


def _add_wait_flags(p: argparse.ArgumentParser, *, with_download: bool = False) -> None:
    p.add_argument("--wait", action="store_true", help="wait until the server job finishes")
    p.add_argument("--timeout", type=float, default=600.0, help="seconds to wait with --wait (default 600)")
    if with_download:
        p.add_argument("--download", metavar="DIR", help="wait for completion and download all output files to DIR")


def _add_idempotency_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--idempotency-key", help="reuse the same key to safely retry this request")


def _days_1_366(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        n = 0
    if not 1 <= n <= 366:
        raise argparse.ArgumentTypeError("must be a whole number between 1 and 366")
    return n


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import limit_1_100, subcommands

    studio_parser = sub.add_parser(
        "studio",
        help="Studio editing API: projects, media, transcripts, word edits, renders, clips, cleanup, workflow",
    )
    studio_parser.add_argument("--json", action="store_true", default=False, help="emit one JSON document on stdout")
    g = studio_parser.add_subparsers(dest="studio_cmd", required=True, metavar="COMMAND")

    # ---- projects ----
    proj = subcommands(g, "projects", help="Manage Studio projects: list, create, show, update, delete")

    p = proj.add_parser("list", help="List Studio projects, newest first")
    p.add_argument("--folder", help="filter by folder path, e.g. /interviews")
    p.add_argument("--recursive", action="store_true", help="include subfolders under --folder")
    p.add_argument("--query", "-q", help="search words in project names or transcripts")
    p.add_argument("--limit", type=limit_1_100, default=20, help="how many to return (1-100, default 20)")
    p.add_argument("--before", help="ISO 8601 timestamp cursor; return projects created before this")
    _add_json_flag(p)
    p.set_defaults(func=_projects_list)

    p = proj.add_parser("create", help="Create a Studio project from a ready upload or succeeded video job")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--upload-id", help="UUID of a ready upload (POST /v1/uploads)")
    src.add_argument("--job-id", help="UUID of a succeeded video job")
    p.add_argument("--name", help="project display name")
    p.add_argument("--folder", default="/", help="folder path (default /)")
    _add_json_flag(p)
    p.set_defaults(func=_projects_create)

    p = proj.add_parser("show", help="Show one Studio project")
    p.add_argument("project_id")
    _add_json_flag(p)
    p.set_defaults(func=_projects_show)

    p = proj.add_parser("update", help="Rename a Studio project or move it to another folder")
    p.add_argument("project_id")
    p.add_argument("--name", help="new project name")
    p.add_argument("--folder", help="new folder path")
    _add_json_flag(p)
    p.set_defaults(func=_projects_update)

    p = proj.add_parser("delete", help="Delete a Studio project (keeps underlying media)")
    p.add_argument("project_id")
    p.add_argument("--yes", action="store_true", help="skip confirmation prompt (required in non-TTY)")
    _add_json_flag(p)
    p.set_defaults(func=_projects_delete)

    # ---- folders ----
    folders = subcommands(g, "folders", help="Browse Studio folders")

    p = folders.add_parser("list", help="List Studio folders and project counts")
    _add_json_flag(p)
    p.set_defaults(func=_folders_list)

    p = folders.add_parser("show", help="Browse one Studio project folder page by folder UUID")
    p.add_argument("folder_id")
    p.add_argument("--cursor", help="pagination cursor from previous page")
    p.add_argument("--limit", type=limit_1_100, default=50, help="items per page (1-100, default 50)")
    _add_json_flag(p)
    p.set_defaults(func=_folders_show)

    # ---- media ----
    media = subcommands(g, "media", help="Upload, import, list, and inspect Studio media")

    p = media.add_parser("add", aliases=["upload"], help="Upload a video or audio file (<=512 MB) as a new project")
    p.add_argument("file", help="local video/audio file path")
    p.add_argument("--name", help="project name")
    p.add_argument("--folder", default="/", help="folder path (default /)")
    _add_json_flag(p)
    p.set_defaults(func=_media_add)

    p = media.add_parser("import", help="Import media from a public HTTPS URL as a new project (async job)")
    p.add_argument("url", help="public https:// media URL")
    p.add_argument("--filename", help="filename with extension when URL has none")
    p.add_argument("--name", help="project name")
    p.add_argument("--folder", default="/", help="folder path (default /)")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_media_import)

    p = media.add_parser("list", help="List media projects in Studio")
    p.add_argument("--folder", help="filter by folder path")
    p.add_argument("--recursive", action="store_true", help="include subfolders")
    p.add_argument("--query", "-q", help="search names and transcripts")
    p.add_argument("--kind", choices=("media", "animated"), help="filter by project kind")
    p.add_argument("--limit", type=limit_1_100, default=20, help="how many to return (1-100, default 20)")
    p.add_argument("--before", help="ISO 8601 timestamp cursor")
    _add_json_flag(p)
    p.set_defaults(func=_media_list)

    p = media.add_parser("source", help="Inspect a verified source file attached to a project")
    p.add_argument("project_id")
    p.add_argument("asset_id")
    _add_json_flag(p)
    p.set_defaults(func=_media_source)

    # ---- transcribe ----
    p = g.add_parser("transcribe", help="Transcribe a Studio project with word-level timings (async job)")
    p.add_argument("project_id")
    p.add_argument("--model", help="Whisper model size, e.g. tiny, base, small, medium")
    p.add_argument("--language", help="ISO 639-1 language code (auto-detected if omitted)")
    ref = p.add_mutually_exclusive_group()
    ref.add_argument("--reference-text", help="optional script text to guide spelling")
    ref.add_argument("--reference-file", help="UTF-8 file with optional reference script text")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_transcribe)

    # ---- transcript ----
    tr = subcommands(g, "transcript", help="Show or export a project's transcript")

    p = tr.add_parser("show", help="Print a project's transcript (json, txt, srt, or vtt)")
    p.add_argument("project_id")
    p.add_argument("--format", choices=TRANSCRIPT_FORMATS, default="json")
    p.add_argument("--edited", action="store_true", help="show the current cut's retimed transcript")
    _add_json_flag(p)
    p.set_defaults(func=_transcript_show)

    p = tr.add_parser("export", help="Export a project's transcript to a file or stdout")
    p.add_argument("project_id")
    p.add_argument("--format", choices=TRANSCRIPT_FORMATS, default="srt")
    p.add_argument("--edited", action="store_true", help="export the current cut's retimed transcript")
    p.add_argument("--output", "-o", help="destination file path (writes to stdout if omitted)")
    _add_json_flag(p)
    p.set_defaults(func=_transcript_export)

    # ---- edits ----
    edits = subcommands(g, "edits", help="Edit by word operations: apply, list, undo, redo")

    p = edits.add_parser("apply", help="Apply one or more word/range/cleanup operations to a project")
    p.add_argument("project_id")
    p.add_argument("--ops-json", help="JSON array of edit ops or {'ops': [...]}")
    p.add_argument("--ops-file", help="path to JSON file with edit ops")
    p.add_argument("--delete-words", action="append", default=[], metavar="FROM[:TO]", help="delete word range")
    p.add_argument("--keep-words", action="append", default=[], metavar="FROM[:TO]", help="keep only word range")
    p.add_argument("--delete-range", action="append", default=[], metavar="START_MS:END_MS", help="delete ms range")
    p.add_argument("--keep-range", action="append", default=[], metavar="START_MS:END_MS", help="keep only ms range")
    p.add_argument(
        "--move-words",
        action="append",
        default=[],
        metavar="FROM:TO[:BEFORE]",
        help="move words before BEFORE (or end)",
    )
    p.add_argument("--remove-fillers", action="store_true", help="remove filler words (um, uh, ...)")
    p.add_argument("--filler-word", action="append", default=[], metavar="WORD", help="extra filler word to remove")
    p.add_argument("--remove-silences", action="store_true", help="shorten pauses between words")
    p.add_argument("--min-silence-ms", type=int, default=700, help="minimum pause length to shorten (default 700)")
    p.add_argument("--keep-ms", type=int, default=250, help="pause duration to keep in ms (default 250)")
    p.add_argument("--reset", action="store_true", help="reset cut to the full unedited source")
    p.add_argument("--label", help="human-readable label for this edit")
    _add_json_flag(p)
    p.set_defaults(func=_edits_apply)

    p = edits.add_parser("list", help="List a project's edit history")
    p.add_argument("project_id")
    _add_json_flag(p)
    p.set_defaults(func=_edits_list)

    p = edits.add_parser("undo", help="Undo the latest active edit")
    p.add_argument("project_id")
    _add_json_flag(p)
    p.set_defaults(func=_edits_undo)

    p = edits.add_parser("redo", help="Re-apply the most recently undone edit (or a specific undone --seq)")
    p.add_argument("project_id")
    p.add_argument("--seq", type=int, help="specific undone edit sequence number to re-apply")
    p.add_argument("--label", help="optional label for the re-applied edit")
    _add_json_flag(p)
    p.set_defaults(func=_edits_redo)

    # ---- render ----
    rnd = subcommands(g, "render", help="Render a Studio project, check render status, or download files")

    p = rnd.add_parser("start", help="Start rendering the project's current cut")
    p.add_argument("project_id")
    p.add_argument("--aspect", choices=ASPECT_CHOICES, default="source")
    p.add_argument("--caption-style", help="burn captions from edited words using this caption style id")
    p.add_argument("--no-normalize", action="store_true", help="skip loudness normalization")
    p.add_argument("--soundtrack-json", help="JSON Soundtrack object (music_id, cues, ...)")
    p.add_argument("--soundtrack-file", help="path to JSON Soundtrack file")
    p.add_argument("--broll-json", help="JSON list of BrollPlacement objects")
    p.add_argument("--broll-file", help="path to JSON file with BrollPlacement list")
    p.add_argument("--editing-look-sha256", help="approved editing-workflow look SHA-256")
    p.add_argument("--editing-workflow-project-id", help="parent workflow project UUID (for cleanup-child renders)")
    _add_idempotency_flag(p)
    _add_wait_flags(p, with_download=True)
    _add_json_flag(p)
    p.set_defaults(func=_render_start)

    p = rnd.add_parser("status", help="Check (or wait on) a Studio render job")
    p.add_argument("job_id")
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_render_status)

    p = rnd.add_parser("download", help="Download output files for a completed Studio job")
    p.add_argument("job_id")
    p.add_argument("--out", "-o", default=".", help="destination directory (default current directory)")
    p.add_argument("--file", help="download only this specific filename (e.g. output.mp4)")
    _add_json_flag(p)
    p.set_defaults(func=_render_download)

    # ---- clips ----
    p = g.add_parser("clips", help="Extract and render 9:16 highlight clips from the current cut (async job)")
    p.add_argument("project_id")
    p.add_argument("--count", type=int, default=3, help="number of clips (1-10, default 3)")
    p.add_argument("--min-seconds", type=int, default=20, help="minimum clip length in seconds (5-120, default 20)")
    p.add_argument("--max-seconds", type=int, default=60, help="maximum clip length in seconds (10-180, default 60)")
    cap = p.add_mutually_exclusive_group()
    cap.add_argument("--caption-style", default="pop", help="caption style id (default pop)")
    cap.add_argument("--no-captions", action="store_true", help="render clips without burned-in captions")
    _add_idempotency_flag(p)
    _add_wait_flags(p, with_download=True)
    _add_json_flag(p)
    p.set_defaults(func=_clips)

    # ---- cleanup ----
    cln = subcommands(g, "cleanup", help="Clean up audio (denoise/EQ/LUFS) or cut filler words and silences")

    p = cln.add_parser("audio", help="Denoise, EQ, and loudness-level audio into a new project (async job)")
    p.add_argument("project_id")
    p.add_argument("--no-denoise", action="store_true", help="disable FFT denoising")
    p.add_argument("--no-eq", action="store_true", help="disable speech EQ")
    p.add_argument("--target-lufs", type=float, default=-16.0, help="target loudness (-30 to -10, default -16.0)")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_cleanup_audio)

    p = cln.add_parser("fillers", help="Cut filler words (um, uh, ...) from the project's cut")
    p.add_argument("project_id")
    p.add_argument("--word", action="append", default=[], help="extra word to cut (repeatable)")
    p.add_argument("--label", help="optional edit label")
    _add_json_flag(p)
    p.set_defaults(func=_cleanup_fillers)

    p = cln.add_parser("silence", help="Shorten long pauses between words in the project's cut")
    p.add_argument("project_id")
    p.add_argument("--min-silence-ms", type=int, default=700, help="minimum pause in ms (200-10000, default 700)")
    p.add_argument("--keep-ms", type=int, default=250, help="pause kept in ms (0-2000, default 250)")
    p.add_argument("--label", help="optional edit label")
    _add_json_flag(p)
    p.set_defaults(func=_cleanup_silence)

    p = cln.add_parser("all", help="Remove filler words and shorten silences in one atomic edit")
    p.add_argument("project_id")
    p.add_argument("--word", action="append", default=[], help="extra filler word to cut (repeatable)")
    p.add_argument("--min-silence-ms", type=int, default=700, help="minimum pause in ms (200-10000, default 700)")
    p.add_argument("--keep-ms", type=int, default=250, help="pause kept in ms (0-2000, default 250)")
    p.add_argument("--label", help="optional edit label")
    _add_json_flag(p)
    p.set_defaults(func=_cleanup_all)

    # ---- revoice ----
    p = g.add_parser("revoice", help="Replace a word range with TTS speech spliced into a new project (async job)")
    p.add_argument("project_id")
    p.add_argument("--from-word", type=int, required=True, help="first source word index to replace")
    p.add_argument("--to-word", type=int, required=True, help="last source word index to replace (inclusive)")
    p.add_argument("--text", required=True, help="replacement phrase to speak")
    p.add_argument("--voice", help="voice id (required unless project already has a tts_voice)")
    p.add_argument("--speed", type=float, help="narration speed (0.7-1.3)")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_revoice)

    # ---- timeline ----
    tl = subcommands(g, "timeline", help="Show or export the current cut as OTIO, FCPXML, or EDL")

    p = tl.add_parser("show", help="Print the project's cut timeline (otio, fcpxml, or edl)")
    p.add_argument("project_id")
    p.add_argument("--format", choices=TIMELINE_FORMATS, default="otio")
    _add_json_flag(p)
    p.set_defaults(func=_timeline_show)

    p = tl.add_parser("export", help="Export the project's cut timeline to a file or stdout")
    p.add_argument("project_id")
    p.add_argument("--format", choices=TIMELINE_FORMATS, default="otio")
    p.add_argument("--output", "-o", help="destination file path (writes to stdout if omitted)")
    _add_json_flag(p)
    p.set_defaults(func=_timeline_export)

    # ---- instructions ----
    p = g.add_parser("instructions", help="Edit a Studio project with a plain-English instruction via the agent")
    p.add_argument("project_id")
    p.add_argument("instruction", nargs="+", help="plain-English editing instruction")
    p.add_argument("--render", action="store_true", help="also render the project after editing")
    _add_json_flag(p)
    p.set_defaults(func=_instructions)

    # ---- markers ----
    mk = subcommands(g, "markers", help="Read and update editorial markers pinned to the project master clock")

    p = mk.add_parser("list", aliases=["show"], help="List editorial markers and current revision")
    p.add_argument("project_id")
    _add_json_flag(p)
    p.set_defaults(func=_markers_list)

    p = mk.add_parser("set", help="Replace all markers from JSON or a JSON file")
    p.add_argument("project_id")
    p.add_argument("--markers-json", help="JSON list of markers or {'expected_revision', 'markers'}")
    p.add_argument("--file", help="path to JSON file of markers")
    p.add_argument("--expected-revision", help="64-hex revision hash (fetched automatically if omitted)")
    _add_json_flag(p)
    p.set_defaults(func=_markers_set)

    p = mk.add_parser("add", help="Append one editorial marker to the project")
    p.add_argument("project_id")
    p.add_argument("--ms", type=int, required=True, help="source timestamp in milliseconds")
    p.add_argument("--label", required=True, help="single-line marker label")
    p.add_argument("--id", help="optional marker UUID (generated automatically if omitted)")
    p.add_argument("--expected-revision", help="64-hex revision hash (defaults to fetched revision)")
    _add_json_flag(p)
    p.set_defaults(func=_markers_add)

    p = mk.add_parser("clear", help="Remove all editorial markers from the project")
    p.add_argument("project_id")
    p.add_argument("--expected-revision", help="64-hex revision hash (fetched automatically if omitted)")
    _add_json_flag(p)
    p.set_defaults(func=_markers_clear)

    # ---- compositions ----
    comp = subcommands(g, "compositions", help="Create multi-clip source compositions and render named compositions")

    p = comp.add_parser("create", help="Create a separate editable cut from verified project source assets")
    p.add_argument("project_id")
    p.add_argument("--name", required=True, help="name for the output composition project")
    p.add_argument("--graph-json", help="JSON CompositionPlan object")
    p.add_argument("--graph-file", help="path to JSON file containing a CompositionPlan")
    p.add_argument(
        "--clip",
        action="append",
        default=[],
        metavar="ASSET_ID[:mute]",
        help="ordered source asset UUID (append :mute to mute); repeatable",
    )
    p.add_argument("--width", type=int, default=1920, help="canvas width when using --clip (default 1920)")
    p.add_argument("--height", type=int, default=1080, help="canvas height when using --clip (default 1080)")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_compositions_create)

    p = comp.add_parser("render", help="Render a saved named composition to output.mp4 (async job)")
    p.add_argument("project_id")
    p.add_argument("composition_id")
    _add_idempotency_flag(p)
    _add_wait_flags(p, with_download=True)
    _add_json_flag(p)
    p.set_defaults(func=_compositions_render)

    # ---- audio-effects, animate, usage, capabilities ----
    p = g.add_parser("audio-effects", help="List configured Studio music and sound-effect IDs")
    p.add_argument("--kind", choices=AUDIO_EFFECT_KINDS, help="filter by music or sfx")
    p.add_argument("--limit", type=limit_1_100, default=100, help="how many to list (1-100, default 100)")
    _add_json_flag(p)
    p.set_defaults(func=_audio_effects)

    p = g.add_parser("animate", help="Create a full animated Studio video project from a topic (async job)")
    p.add_argument("topic")
    p.add_argument("--format", choices=ANIMATE_FORMATS, default="short_reflection")
    p.add_argument("--aspect", choices=ANIMATE_ASPECTS, default="16:9")
    p.add_argument("--name", help="project name")
    p.add_argument("--folder", default="/", help="folder path (default /)")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_animate)

    p = g.add_parser("usage", help="Show Studio usage metering totals and daily breakdown")
    p.add_argument("--days", type=_days_1_366, default=30, help="trailing days (1-366, default 30)")
    _add_json_flag(p)
    p.set_defaults(func=_usage)

    p = g.add_parser("capabilities", help="Show Studio server capabilities, models, styles, and limits")
    _add_json_flag(p)
    p.set_defaults(func=_capabilities)

    # ---- workflow (6-stage recorded editing workflow) ----
    wf = subcommands(
        g, "workflow", help="Six-stage Studio editing workflow: start, status, run, approve, reject, preview"
    )

    p = wf.add_parser("start", help="Start or revise a project's editing workflow brief")
    p.add_argument("project_id")
    p.add_argument("--brief", required=True, help="editing brief (3-4000 chars)")
    p.add_argument("--expected-revision", type=int, default=0, help="expected revision (0 to create)")
    _add_json_flag(p)
    p.set_defaults(func=_workflow_start)

    p = wf.add_parser("status", help="Inspect editing workflow stages, hashes, previews, and next action")
    p.add_argument("project_id")
    _add_json_flag(p)
    p.set_defaults(func=_workflow_status)

    p = wf.add_parser("run", help="Queue an editing workflow stage (cut, beat_plan, look, motion, media_sound, qa)")
    p.add_argument("project_id")
    p.add_argument("--stage", choices=WORKFLOW_STAGES, help="stage name")
    p.add_argument("--stage-json", help="full StageInput JSON object")
    p.add_argument("--stage-file", help="path to StageInput JSON file")
    p.add_argument("--expected-revision", type=int, help="current workflow revision (>=1)")
    p.add_argument("--render-job-id", help="render job UUID (for cut, media_sound, qa)")
    p.add_argument("--sample-job-id", help="sample render job UUID (for motion)")
    p.add_argument("--cleanup-job-id", help="audio cleanup job UUID (optional for media_sound)")
    p.add_argument("--notes", help="optional stage notes")
    _add_idempotency_flag(p)
    _add_wait_flags(p)
    _add_json_flag(p)
    p.set_defaults(func=_workflow_run)

    p = wf.add_parser("approve", help="Approve a reviewed editing workflow stage (look, motion, or qa)")
    p.add_argument("project_id")
    p.add_argument("stage", choices=APPROVABLE_STAGES)
    p.add_argument("--expected-revision", type=int, required=True, help="current workflow revision")
    p.add_argument("--artifact-sha256", required=True, help="64-hex SHA-256 of the exact reviewed artifact")
    p.add_argument("--visual-reviewed", action="store_true", help="confirm visual review (required for qa)")
    p.add_argument("--audio-listened", action="store_true", help="confirm audio listening (required for qa)")
    p.add_argument("--lip-sync-reviewed", action="store_true", help="confirm lip-sync review (optional for qa)")
    _add_json_flag(p)
    p.set_defaults(func=_workflow_approve)

    p = wf.add_parser(
        "reject", help="Reject current stage by revising the workflow brief (marks dependent stages stale)"
    )
    p.add_argument("project_id")
    rej = p.add_mutually_exclusive_group(required=True)
    rej.add_argument("--reason", help="rejection reason appended to the workflow brief")
    rej.add_argument("--brief", help="replacement workflow brief")
    p.add_argument("--stage", choices=WORKFLOW_STAGES, help="optional stage name noted in the revision")
    p.add_argument("--expected-revision", type=int, help="expected workflow revision (defaults to current revision)")
    _add_json_flag(p)
    p.set_defaults(func=_workflow_reject)

    p = wf.add_parser("preview", help="Download a PNG preview frame for an editing workflow stage")
    p.add_argument("project_id")
    p.add_argument("stage_hash", help="stage artifact SHA-256")
    p.add_argument("name", help="preview name (e.g. title, number, list, start, middle, end)")
    p.add_argument("--output", "-o", required=True, help="destination PNG file path")
    _add_json_flag(p)
    p.set_defaults(func=_workflow_preview)
