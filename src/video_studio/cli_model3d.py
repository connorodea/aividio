"""`video-studio model3d status | eval | shot`: Sculta 3D modeling and Three.js 3D camera shots over /v1/model3d."""

from __future__ import annotations

import argparse
import base64
import os
import sys
import tempfile
from pathlib import Path

from video_studio.cli import subcommands

CAMERA_MOVES = ("turntable", "dolly", "orbit", "reveal")
LIGHTING_PRESETS = ("studio", "dramatic", "warm", "cool", "flat")
VIEWS = ("quad", "front", "back", "right", "left", "top", "iso")
UNITS = ("m", "cm", "mm", "um", "in", "ft")
MESH_SUFFIXES = frozenset({"glb", "obj", "stl", "3mf", "step"})


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _fail(exc: Exception | str) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)))


def _write_atomic(dest: Path, data: bytes, *, overwrite: bool) -> Path:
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
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(staging, resolved)
    finally:
        staging.unlink(missing_ok=True)
    return resolved


def _status(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().model3d_status()
    except ClientError as exc:
        return _fail(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(data)
        return 0
    table = Table("component", "status", "detail")
    sc = data.get("sculta", {})
    sr = data.get("shot_renderer", {})
    table.add_row("sculta", "ok" if sc.get("available") else "missing", str(sc.get("detail", "")))
    table.add_row("shot_renderer", "ok" if sr.get("available") else "missing", str(sr.get("detail", "")))
    cli._console().print(table)
    return 0


def _eval(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if args.file == "-":
        pipe_source = sys.stdin.read()
    else:
        src_path = Path(args.file).expanduser()
        if not src_path.is_file():
            return _fail(f"pipe file not found: {src_path}")
        try:
            pipe_source = src_path.read_text(encoding="utf-8")
        except OSError as exc:
            return _fail(exc)
    if not pipe_source.strip():
        return _fail("pipe source is empty")

    requested_outputs: list[str] = []
    dest_map: dict[str, Path] = {}
    if args.out:
        out_path = Path(args.out).expanduser()
        ext = out_path.suffix.lower().lstrip(".")
        if ext not in MESH_SUFFIXES:
            return _fail(f"--out extension must be one of: {', '.join(sorted(MESH_SUFFIXES))}")
        requested_outputs.append(ext)
        dest_map[ext] = out_path
    if args.render:
        render_path = Path(args.render).expanduser()
        if render_path.suffix.lower() != ".png":
            return _fail("--render output must end in .png")
        requested_outputs.append("png")
        dest_map["png"] = render_path
    if args.draw:
        draw_path = Path(args.draw).expanduser()
        if draw_path.suffix.lower() != ".svg":
            return _fail("--draw output must end in .svg")
        requested_outputs.append("svg")
        dest_map["svg"] = draw_path

    try:
        res = cli._client().model3d_eval(
            pipe_source,
            outputs=requested_outputs,
            strict=args.strict,
            critique=args.critique,
            scene=args.scene,
            view=args.view,
            size=args.size,
            unit=args.unit,
            timeout_s=args.timeout,
        )
    except ClientError as exc:
        return _fail(exc)

    artifacts = res.get("artifacts", {})
    written: dict[str, str] = {}
    try:
        for ext, dest in dest_map.items():
            encoded = artifacts.get(f"{ext}_b64")
            if not isinstance(encoded, str):
                return _fail(f"server response omitted expected {ext} artifact")
            saved = _write_atomic(dest, base64.b64decode(encoded), overwrite=bool(args.yes))
            written[ext] = str(saved)
    except (OSError, ValueError) as exc:
        return _fail(exc)

    summary = {
        "ok": bool(res.get("ok", True)),
        "runner": res.get("runner"),
        "outputs": written,
        "sizes": res.get("sizes", {}),
        "sha256": res.get("sha256", {}),
        "inspect": res.get("inspect", {}),
        "lint": res.get("lint", {}),
    }
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(summary)
        return 0
    console = cli._console()
    parts = summary["inspect"].get("parts", {})
    console.print(f"model3d eval: ok ({len(parts)} part(s), runner={summary['runner']})")
    for ext, path in written.items():
        console.print(f"  {ext}: {path} ({summary['sizes'].get(ext, 0)} bytes)")
    return 0


def _shot(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    glb_path = Path(args.glb).expanduser()
    if not glb_path.is_file():
        return _fail(f"GLB file not found: {glb_path}")
    out_path = Path(args.out).expanduser()
    if out_path.suffix.lower() != ".mp4":
        return _fail("--out must end in .mp4")
    try:
        glb_bytes = glb_path.read_bytes()
    except OSError as exc:
        return _fail(exc)
    if len(glb_bytes) < 20 or glb_bytes[:4] != b"glTF":
        return _fail(f"not a valid GLB 2.0 binary file: {glb_path}")

    try:
        res = cli._client().model3d_shot(
            glb_bytes,
            move=args.move,
            lighting=args.lighting,
            seconds=args.seconds,
            width=args.width,
            height=args.height,
            fps=args.fps,
            background=args.background,
            timeout_s=args.timeout,
        )
    except ClientError as exc:
        return _fail(exc)

    mp4_b64 = res.get("mp4_b64")
    if not isinstance(mp4_b64, str):
        return _fail("server response omitted mp4_b64")
    try:
        saved = _write_atomic(out_path, base64.b64decode(mp4_b64), overwrite=bool(args.yes))
    except (OSError, ValueError) as exc:
        return _fail(exc)

    summary = {
        "ok": bool(res.get("ok", True)),
        "path": str(saved),
        "move": res.get("move", args.move),
        "lighting": res.get("lighting", args.lighting),
        "width": res.get("width", args.width),
        "height": res.get("height", args.height),
        "fps": res.get("fps", args.fps),
        "frames": res.get("frames"),
        "duration_s": res.get("duration_s", args.seconds),
        "size_bytes": res.get("size_bytes"),
        "sha256": res.get("sha256"),
    }
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(summary)
        return 0
    cli._console().print(
        f"model3d shot: {saved} ({summary['width']}x{summary['height']} @ {summary['fps']}fps, "
        f"{summary['duration_s']}s, move={summary['move']}, lighting={summary['lighting']})"
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    g = subcommands(sub, "model3d", help="3D modeling with Sculta (eval) and Three.js camera shots (shot)")

    p = g.add_parser("status", help="Show server availability for Sculta and the 3D shot renderer")
    p.add_argument("--json", action="store_true", help="Emit one JSON document on stdout")
    p.set_defaults(func=_status)

    p = g.add_parser("eval", help="Evaluate a Sculta-Pipe file into GLB, PNG preview, and/or SVG blueprint")
    p.add_argument("file", help="Path to a .pipe / .sculta file, or '-' to read stdin")
    p.add_argument("--out", "-o", help="Export mesh path (.glb, .obj, .stl, .3mf, .step)")
    p.add_argument("--render", help="Render studio preview PNG path")
    p.add_argument("--draw", help="Export 3-view orthographic blueprint SVG path")
    p.add_argument("--strict", action=argparse.BooleanOptionalAction, default=True, help="Enforce watertight manifold")
    p.add_argument("--critique", action="store_true", help="Run craftsmanship lint and assembly contact checks")
    p.add_argument("--scene", action="store_true", help="Export/render/draw all named parts together")
    p.add_argument("--view", default="quad", choices=VIEWS, help="Preview camera angle (default: quad)")
    p.add_argument("--size", type=int, default=512, help="Preview PNG size in pixels (64-2048, default: 512)")
    p.add_argument("--unit", default="m", choices=UNITS, help="Model length unit (default: m)")
    p.add_argument("--timeout", type=float, default=30.0, help="Server eval timeout in seconds (default: 30)")
    p.add_argument("--yes", "-y", action="store_true", help="Overwrite existing output files without failing")
    p.add_argument("--json", action="store_true", help="Emit one JSON document on stdout")
    p.set_defaults(func=_eval)

    p = g.add_parser("shot", help="Render a GLB model to a deterministic MP4 camera shot via Chromium + Three.js")
    p.add_argument("glb", help="Path to an input .glb file")
    p.add_argument("--move", default="turntable", choices=CAMERA_MOVES, help="Camera move (default: turntable)")
    p.add_argument("--lighting", default="studio", choices=LIGHTING_PRESETS, help="Lighting preset (default: studio)")
    p.add_argument("--seconds", type=float, default=6.0, help="Shot duration in seconds (default: 6)")
    p.add_argument("--width", type=int, default=1080, help="Output width in pixels (even, default: 1080)")
    p.add_argument("--height", type=int, default=1080, help="Output height in pixels (even, default: 1080)")
    p.add_argument("--fps", type=int, default=30, help="Output frames per second (default: 30)")
    p.add_argument("--background", default="#0f141e", help="Background hex color (default: #0f141e)")
    p.add_argument("--timeout", type=float, default=180.0, help="Server render timeout in seconds (default: 180)")
    p.add_argument("--out", "-o", required=True, help="Destination MP4 file path")
    p.add_argument("--yes", "-y", action="store_true", help="Overwrite existing output file without failing")
    p.add_argument("--json", action="store_true", help="Emit one JSON document on stdout")
    p.set_defaults(func=_shot)
