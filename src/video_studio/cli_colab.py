"""`video-studio colab` CLI group: owner/internal-only Google Colab GPU compute backend.

Consumer Google Colab (Gemini Pro/Ultra compute units) is strictly for the owner's own production
and R&D — NEVER as a multi-tenant serving backend for paying customers. Requires VS_COLAB_ENABLED=true
on the server. Only verified commercially-licensed open models (e.g. FLUX.1-schnell Apache-2.0,
Wan 2.x Apache-2.0, LTX-Video Apache-2.0) and headless Blender Cycles OptiX are permitted.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _emit(data: Any, args: argparse.Namespace, *, quiet_value: str | None = None) -> None:
    from video_studio import cli, cli_output

    cli_output.emit(
        data,
        lambda: cli._console().print_json(json.dumps(data)),
        args=args,
        quiet_value=quiet_value,
    )


def _fail(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _status(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().colab_status()
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args)
    return 0


def _models(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        res = cli._client().colab_models()
    except ClientError as exc:
        return _fail(exc)
    if cli_output.is_machine_output(args):
        cli_output.emit_json(res)
        return 0
    rows = res.get("models", [])
    cli_output.emit_table(
        rows,
        ("id", "kind", "license", "min_gpu", "repo"),
        lambda r: (
            str(r["id"]),
            str(r["kind"]),
            str(r["spdx_license"]),
            str(r["min_gpu"]),
            str(r["repo"]),
        ),
        id_key="id",
        args=args,
    )
    return 0


def _usage(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().colab_usage()
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args)
    return 0


def _jobs_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().colab_jobs()
    except ClientError as exc:
        return _fail(exc)
    cli_output.emit_table(
        rows,
        ("id", "kind", "model", "gpu", "status", "cu", "disconnected"),
        lambda r: (
            str(r["id"]),
            str(r["kind"]),
            str(r["model_id"]),
            str(r["gpu_tier"]),
            str(r["status"]),
            f"{r.get('compute_units_used', 0):.3f}",
            "yes" if r.get("runtime_disconnected") else "NO",
        ),
        id_key="id",
        args=args,
    )
    return 0


def _jobs_show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().colab_job(args.job_id)
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args, quiet_value=str(res["id"]))
    return 0


def _comfyui_image(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict[str, Any] = {
        "model_id": args.model,
        "prompt": args.prompt,
        "negative_prompt": args.negative_prompt,
        "width": args.width,
        "height": args.height,
        "steps": args.steps,
        "seed": args.seed,
    }
    if args.gpu:
        body["gpu_tier"] = args.gpu
    if args.keep_runtime:
        body["auto_disconnect"] = False
    try:
        res = cli._client().colab_comfyui_image(body)
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args, quiet_value=str(res["id"]))
    return 0


def _comfyui_video(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict[str, Any] = {
        "model_id": args.model,
        "prompt": args.prompt,
        "negative_prompt": args.negative_prompt,
        "width": args.width,
        "height": args.height,
        "frames": args.frames,
        "steps": args.steps,
        "seed": args.seed,
    }
    if args.gpu:
        body["gpu_tier"] = args.gpu
    if args.keep_runtime:
        body["auto_disconnect"] = False
    try:
        res = cli._client().colab_comfyui_video(body)
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args, quiet_value=str(res["id"]))
    return 0


def _blender_render(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    script_path = Path(args.script)
    if not script_path.is_file():
        return _fail(FileNotFoundError(f"Blender Python script not found: {script_path}"))
    body: dict[str, Any] = {
        "blender_script": script_path.read_text(encoding="utf-8"),
        "width": args.width,
        "height": args.height,
        "samples": args.samples,
        "frames": args.frames,
        "checkpoints": not args.no_checkpoints,
    }
    if args.gpu:
        body["gpu_tier"] = args.gpu
    if args.keep_runtime:
        body["auto_disconnect"] = False
    try:
        res = cli._client().colab_blender_render(body)
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args, quiet_value=str(res["id"]))
    return 0


def _disconnect(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        res = cli._client().colab_disconnect_session(args.session_id)
    except ClientError as exc:
        return _fail(exc)
    _emit(res, args, quiet_value=str(args.session_id))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "colab",
        help="Owner/internal-only Google Colab GPU compute (ComfyUI commercial open models + Blender Cycles OptiX)",
    )
    csub = p.add_subparsers(dest="colab_cmd", required=True, metavar="COMMAND")

    st = csub.add_parser("status", help="Show Colab GPU backend status, policy notice, and defaults")
    st.set_defaults(func=_status)

    md = csub.add_parser("models", help="List verified commercially-licensed open models permitted on Colab")
    md.set_defaults(func=_models)

    us = csub.add_parser("usage", help="Summarize Colab compute units, estimated USD, and session hygiene")
    us.set_defaults(func=_usage)

    jb = csub.add_parser("jobs", help="Inspect Colab compute jobs: list, show")
    jsub = jb.add_subparsers(dest="colab_jobs_cmd", required=True, metavar="COMMAND")
    jl = jsub.add_parser("list", help="List Colab compute jobs")
    jl.set_defaults(func=_jobs_list)
    js = jsub.add_parser("show", help="Show one Colab compute job")
    js.add_argument("job_id")
    js.set_defaults(func=_jobs_show)

    ci = csub.add_parser("comfyui-image", help="Run a commercial open-model ComfyUI image job (e.g. flux.1-schnell)")
    ci.add_argument("--model", default="flux.1-schnell")
    ci.add_argument("--prompt", required=True)
    ci.add_argument("--negative-prompt", default="")
    ci.add_argument("--gpu", choices=("T4", "L4", "A100", "H100"), default=None)
    ci.add_argument("--width", type=int, default=1024)
    ci.add_argument("--height", type=int, default=1024)
    ci.add_argument("--steps", type=int, default=4)
    ci.add_argument("--seed", type=int, default=42)
    ci.add_argument("--keep-runtime", action="store_true", help="Skip auto-disconnect (owner interactive use only)")
    ci.set_defaults(func=_comfyui_image)

    cv = csub.add_parser("comfyui-video", help="Run a commercial open-model ComfyUI video job (e.g. wan-2.2-ti2v-5b)")
    cv.add_argument("--model", default="wan-2.2-ti2v-5b")
    cv.add_argument("--prompt", required=True)
    cv.add_argument("--negative-prompt", default="")
    cv.add_argument("--gpu", choices=("T4", "L4", "A100", "H100"), default=None)
    cv.add_argument("--width", type=int, default=832)
    cv.add_argument("--height", type=int, default=480)
    cv.add_argument("--frames", type=int, default=49)
    cv.add_argument("--steps", type=int, default=20)
    cv.add_argument("--seed", type=int, default=42)
    cv.add_argument("--keep-runtime", action="store_true", help="Skip auto-disconnect (owner interactive use only)")
    cv.set_defaults(func=_comfyui_video)

    br = csub.add_parser("blender-render", help="Run a headless Blender Cycles OptiX 3D render script on Colab GPU")
    br.add_argument("--script", required=True, help="Path to reproducible Blender Python script")
    br.add_argument("--gpu", choices=("T4", "L4", "A100", "H100"), default=None)
    br.add_argument("--width", type=int, default=1920)
    br.add_argument("--height", type=int, default=1080)
    br.add_argument("--samples", type=int, default=128)
    br.add_argument("--frames", type=int, default=1)
    br.add_argument("--no-checkpoints", action="store_true")
    br.add_argument("--keep-runtime", action="store_true", help="Skip auto-disconnect (owner interactive use only)")
    br.set_defaults(func=_blender_render)

    ds = csub.add_parser("disconnect", help="Disconnect and delete a Colab runtime session immediately")
    ds.add_argument("session_id")
    ds.set_defaults(func=_disconnect)
