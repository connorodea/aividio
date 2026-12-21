"""`video-studio motion-graphics`: manage, preview, and render animated text/diagram motion-graphics scenes (VS-10-009).

Every subcommand calls the real HTTP API via ``Client`` (`/v1/motion-graphics/*`), supports ``--json``
(single JSON document on stdout, nothing else), never prompts when ``--yes`` or non-TTY, and returns
non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from video_studio.cli import subcommands

RENDERERS = ("auto", "pillow", "chromium")
AUDIO_CUES = ("auto", "whoosh", "pop", "hit", "typewriter", "ui_click", "riser", "silent")
ARTIFACTS = ("output.mp4", "preview.png")


def _fail(exc: BaseException | str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    err = exc if isinstance(exc, BaseException) else RuntimeError(str(exc))
    return cli_output.emit_error(err, args=args)


def _load_spec_arg(spec_arg: str) -> dict[str, Any]:
    if spec_arg == "-":
        raw = sys.stdin.read()
    elif spec_arg.lstrip().startswith("{"):
        raw = spec_arg
    else:
        path = Path(spec_arg).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"spec file not found: {path}")
        raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"spec is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("spec JSON must be an object")
    return data


def _templates(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().list_motion_graphics_templates()
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    rows = data.get("templates", [])
    cli_output.emit_table(
        rows,
        ("id", "category", "variants", "summary"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("category", "")),
            str(len(r.get("variants", []))),
            str(r.get("summary", ""))[:72],
        ),
        empty="No motion-graphics templates found.",
    )
    return 0


def _template(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().get_motion_graphics_template(args.template_id)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    cli._console().print_json(json.dumps(data))
    return 0


def _validate(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        spec = _load_spec_arg(args.spec)
        data = cli._client().validate_motion_graphics_spec(spec)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
    else:
        cli._console().print_json(json.dumps(data))
    return 0 if data.get("valid") else 7


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        spec = _load_spec_arg(args.spec)
        data = cli._client().create_motion_graphics_scene(args.name, spec, description=args.description)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    print(f"Created motion-graphics scene {data['id']} ({data['name']}, template={data['template']})")
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().list_motion_graphics_scenes(template=args.template, limit=args.limit)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(rows)
        return 0
    cli_output.emit_table(
        rows,
        ("id", "name", "template", "version", "updated_at"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("name", "")),
            str(r.get("template", "")),
            str(r.get("version", "")),
            str(r.get("updated_at", ""))[:19],
        ),
        empty="No motion-graphics scenes found.",
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().get_motion_graphics_scene(args.scene_id)
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    cli._console().print_json(json.dumps(data))
    return 0


def _update(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        spec = _load_spec_arg(args.spec) if args.spec is not None else None
        if args.name is None and args.description is None and spec is None:
            raise ValueError("pass at least one of --name, --description, or --spec")
        data = cli._client().update_motion_graphics_scene(
            args.scene_id,
            name=args.name,
            description=args.description,
            spec=spec,
        )
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    print(f"Updated motion-graphics scene {data['id']} (version={data['version']})")
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if not args.yes and sys.stdin.isatty():
        answer = input(f"Delete motion-graphics scene {args.scene_id}? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.", file=sys.stderr)
            return 1
    try:
        cli._client().delete_motion_graphics_scene(args.scene_id)
    except ClientError as exc:
        return _fail(exc, args)
    result = {"id": args.scene_id, "deleted": True}
    if cli_output.is_json(args):
        cli_output.emit_json(result)
        return 0
    print(f"Deleted motion-graphics scene {args.scene_id}")
    return 0


def _preview(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        client = cli._client()
        data = client.preview_motion_graphics_scene(args.scene_id, t_s=args.t)
        if args.output is not None:
            dest = Path(args.output).expanduser()
            if dest.exists() and not args.yes:
                raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
            client.download_motion_graphics_artifact(args.scene_id, "preview.png", dest)
            data = {**data, "saved_to": str(dest)}
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    print(f"Preview rendered for {args.scene_id} ({data['width']}x{data['height']} at t={data['t_s']}s)")
    return 0


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        client = cli._client()
        data = client.render_motion_graphics_scene(
            args.scene_id,
            renderer=args.renderer,
            audio_cue=args.audio_cue,
        )
        if args.output is not None:
            dest = Path(args.output).expanduser()
            if dest.exists() and not args.yes:
                raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
            client.download_motion_graphics_artifact(args.scene_id, "output.mp4", dest)
            data = {**data, "saved_to": str(dest)}
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    rec = data.get("receipt", {})
    print(
        f"Rendered {args.scene_id}: {rec.get('width')}x{rec.get('height')} "
        f"{rec.get('duration_ms')}ms ({rec.get('renderer_used')})"
    )
    return 0


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        dest = Path(args.output).expanduser()
        if dest.exists() and not args.yes:
            raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
        saved = cli._client().download_motion_graphics_artifact(args.scene_id, args.filename, dest)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    payload = {
        "scene_id": args.scene_id,
        "filename": args.filename,
        "path": str(saved),
        "size_bytes": saved.stat().st_size,
    }
    if cli_output.is_json(args):
        cli_output.emit_json(payload)
        return 0
    print(f"Downloaded {args.filename} to {saved} ({payload['size_bytes']} bytes)")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    grp = subcommands(
        sub,
        "motion-graphics",
        help="Create, preview, and render animated text & diagram motion-graphics scenes",
    )

    p = grp.add_parser("templates", help="List bundled motion-graphics templates and variants")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_templates)

    p = grp.add_parser("template", help="Show schema and examples for one motion-graphics template")
    p.add_argument("template_id", help="Template id (e.g. kinetic_text, diagram, filmstyles, pixelfx)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_template)

    p = grp.add_parser("validate", help="Validate a motion-graphics scene spec JSON file or inline JSON")
    p.add_argument("spec", help="Path to spec JSON file, inline JSON object, or '-' for stdin")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_validate)

    p = grp.add_parser("create", help="Create a saved tenant motion-graphics scene")
    p.add_argument("--name", required=True, help="Unique scene name within your workspace")
    p.add_argument("--spec", required=True, help="Path to spec JSON file, inline JSON, or '-' for stdin")
    p.add_argument("--description", help="Optional scene description")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_create)

    p = grp.add_parser("list", help="List saved motion-graphics scenes in your workspace")
    p.add_argument("--template", help="Filter by template id")
    p.add_argument("--limit", type=int, default=50, help="Maximum scenes to return (1..100)")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_list)

    p = grp.add_parser("show", help="Show details for one saved motion-graphics scene")
    p.add_argument("scene_id", help="Motion scene UUID")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_show)

    p = grp.add_parser("update", help="Update a saved motion-graphics scene")
    p.add_argument("scene_id", help="Motion scene UUID")
    p.add_argument("--name", help="New scene name")
    p.add_argument("--description", help="New description")
    p.add_argument("--spec", help="New spec JSON file, inline JSON, or '-' for stdin")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_update)

    p = grp.add_parser("delete", help="Delete a saved motion-graphics scene and its rendered artifacts")
    p.add_argument("scene_id", help="Motion scene UUID")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_delete)

    p = grp.add_parser("preview", help="Render a single PNG preview frame of a motion-graphics scene")
    p.add_argument("scene_id", help="Motion scene UUID")
    p.add_argument("--t", type=float, help="Timestamp in seconds (defaults to midpoint)")
    p.add_argument("-o", "--output", help="Optional local path to save preview.png")
    p.add_argument("--yes", action="store_true", help="Overwrite existing output file")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_preview)

    p = grp.add_parser("render", help="Render a saved motion-graphics scene to an H.264+AAC MP4")
    p.add_argument("scene_id", help="Motion scene UUID")
    p.add_argument("--renderer", choices=RENDERERS, help="Override renderer (auto, pillow, chromium)")
    p.add_argument("--audio-cue", choices=AUDIO_CUES, help="Override synthesized audio cue")
    p.add_argument("-o", "--output", help="Optional local path to save output.mp4")
    p.add_argument("--yes", action="store_true", help="Overwrite existing output file")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_render)

    p = grp.add_parser("download", help="Download a rendered output.mp4 or preview.png artifact")
    p.add_argument("scene_id", help="Motion scene UUID")
    p.add_argument("filename", choices=ARTIFACTS, help="Artifact filename")
    p.add_argument("-o", "--output", required=True, help="Local destination path")
    p.add_argument("--yes", action="store_true", help="Overwrite existing output file")
    p.add_argument("--json", action="store_true", help="Machine JSON output")
    p.set_defaults(func=_download)
