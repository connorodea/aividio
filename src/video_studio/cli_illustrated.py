"""`video-studio illustrated styles | style | plan | validate | character-check | contact-sheet | render | list | show`
(VS-15-002): 16:9 illustrated-explainer template over ``/v1/illustrated``.

Every subcommand calls the HTTP API via ``Client``, supports ``--json`` (single JSON document on
stdout, nothing else), never prompts in non-TTY / ``--yes`` mode, and returns non-zero on error.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
from pathlib import Path

from video_studio.cli import subcommands

PROVIDERS = ("procedural", "doodle")
CHAPTER_CARD_MODES = ("overlay", "shift")


def _emit(data: object, args: argparse.Namespace) -> None:
    from video_studio import cli, cli_output

    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return
    cli._console().print_json(json.dumps(data))


def _fail(exc: Exception | str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    err = exc if isinstance(exc, BaseException) else RuntimeError(str(exc))
    return cli_output.emit_error(err, args=args)


def _read_json_file(path_str: str, label: str) -> object:
    if path_str == "-":
        raw = sys.stdin.read()
    else:
        path = Path(path_str).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"{label} file not found: {path}")
        raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc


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


def _extract_plan_payload(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("plan JSON must be an object")
    if "plan" in raw and isinstance(raw["plan"], dict):
        return raw["plan"]
    return raw


def _styles(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().illustrated_styles()
    except ClientError as exc:
        return _fail(exc, args)
    if cli_output.is_json(args):
        cli_output.emit_json(data)
        return 0
    rows = data.get("styles", [])
    cli_output.emit_table(
        rows,
        ("id", "name", "camera", "description"),
        lambda r: (
            str(r.get("id", "")),
            str(r.get("name", "")),
            ",".join(r.get("camera_pattern", [])),
            str(r.get("description", ""))[:64],
        ),
        id_key="id",
        args=args,
    )
    return 0


def _style(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().illustrated_style(args.style_id)
    except ClientError as exc:
        return _fail(exc, args)
    _emit(data, args)
    return 0


def _plan(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        body = _read_json_file(args.input, "plan input")
        if not isinstance(body, dict):
            raise ValueError("plan input JSON must be an object")
        body = dict(body)
        if args.profile:
            profile_data = _read_json_file(args.profile, "reference profile")
            if not isinstance(profile_data, dict):
                raise ValueError("reference profile JSON must be an object")
            body["reference_profile"] = profile_data
        if args.style:
            body["style_id"] = args.style
        if args.mode:
            body["chapter_card_mode"] = args.mode
        if args.fps is not None:
            body["fps"] = args.fps
        if args.episode_id:
            body["episode_id"] = args.episode_id
        res = cli._client().illustrated_plan(body)
        if args.out:
            overwrite = bool(getattr(args, "yes", False))
            payload = json.dumps(res, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
            _write_atomic(Path(args.out), payload, overwrite=overwrite)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    _emit(res, args)
    return 0


def _validate(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        plan_obj = _extract_plan_payload(_read_json_file(args.plan, "plan"))
        body: dict[str, object] = {"plan": plan_obj}
        if args.profile:
            profile_data = _read_json_file(args.profile, "reference profile")
            if not isinstance(profile_data, dict):
                raise ValueError("reference profile JSON must be an object")
            body["reference_profile"] = profile_data
        if args.words:
            words_data = _read_json_file(args.words, "measured words")
            if not isinstance(words_data, list):
                raise ValueError("measured words JSON must be a list")
            body["measured_words"] = words_data
        if args.max_shot_s is not None:
            body["max_shot_s"] = args.max_shot_s
        if args.min_shot_s is not None:
            body["min_shot_s"] = args.min_shot_s
        res = cli._client().illustrated_validate(body)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    _emit(res, args)
    return 0 if res.get("passed") else 7


def _character_check(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        plan_obj = _extract_plan_payload(_read_json_file(args.plan, "plan"))
        body: dict[str, object] = {"plan": plan_obj, "provider": args.provider}
        if args.fragments:
            frags = _read_json_file(args.fragments, "fragments")
            if not isinstance(frags, dict):
                raise ValueError("fragments JSON must be an object mapping scene_id to SVG fragment")
            body["fragments"] = frags
        if args.threshold is not None:
            body["threshold"] = args.threshold
        res = cli._client().illustrated_character_check(body)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    _emit(res, args)
    return 0 if res.get("passed") else 7


def _contact_sheet(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        plan_obj = _extract_plan_payload(_read_json_file(args.plan, "plan"))
        body: dict[str, object] = {
            "plan": plan_obj,
            "provider": args.provider,
            "columns": args.columns,
            "include_png_b64": bool(args.out),
        }
        if args.episode_id:
            body["episode_id"] = args.episode_id
        res = cli._client().illustrated_contact_sheet(body)
        if args.out and isinstance(res.get("contact_sheet_png_b64"), str):
            png_bytes = base64.b64decode(res["contact_sheet_png_b64"])
            written = _write_atomic(Path(args.out), png_bytes, overwrite=bool(getattr(args, "yes", False)))
            res = {k: v for k, v in res.items() if k != "contact_sheet_png_b64"}
            res["saved_png"] = str(written)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    _emit(res, args)
    return 0


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        plan_obj = _extract_plan_payload(_read_json_file(args.plan, "plan"))
        body: dict[str, object] = {
            "plan": plan_obj,
            "provider": args.provider,
            "concurrency": args.concurrency,
            "skip_contact_sheet": bool(args.skip_contact_sheet),
        }
        if args.episode_id:
            body["episode_id"] = args.episode_id
        if args.threshold is not None:
            body["threshold"] = args.threshold
        if args.words:
            words_data = _read_json_file(args.words, "measured words")
            if not isinstance(words_data, list):
                raise ValueError("measured words JSON must be a list")
            body["measured_words"] = words_data
        if args.narration:
            wav_path = Path(args.narration).expanduser()
            if not wav_path.is_file():
                raise FileNotFoundError(f"narration WAV not found: {wav_path}")
            body["narration_wav_b64"] = base64.b64encode(wav_path.read_bytes()).decode("ascii")
        idem = args.idempotency_key or getattr(args, "global_idempotency_key", None)
        res = cli._client().illustrated_render(body, idempotency_key=idem)
    except (ClientError, OSError, ValueError) as exc:
        return _fail(exc, args)
    _emit(res, args)
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().illustrated_episodes()
    except ClientError as exc:
        return _fail(exc, args)
    cli_output.emit_table(
        rows,
        ("episode_id", "title", "style", "beats", "status"),
        lambda r: (
            str(r.get("episode_id", "")),
            str(r.get("title", ""))[:40],
            str(r.get("style_profile_id", "")),
            str(r.get("beat_count", 0)),
            str(r.get("status", "")),
        ),
        id_key="episode_id",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().illustrated_episode(args.episode_id)
    except ClientError as exc:
        return _fail(exc, args)
    _emit(data, args)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    g = subcommands(sub, "illustrated", help="16:9 illustrated-explainer template: plan, validate, check, render")

    p = g.add_parser("styles", help="List built-in style profiles, shot vocabulary, and camera moves")
    p.set_defaults(func=_styles)

    p = g.add_parser("style", help="Show one built-in style profile")
    p.add_argument("style_id", help="style profile id (e.g. editorial-ink)")
    p.set_defaults(func=_style)

    p = g.add_parser("plan", help="Plan 16:9 beats from chapters and a VS-15-001 reference profile")
    p.add_argument("input", help="JSON file (or '-') with title, chapters, and reference_profile")
    p.add_argument("--profile", help="optional reference profile JSON file overriding reference_profile")
    p.add_argument("--style", help="style profile id (default: editorial-ink)")
    p.add_argument("--mode", choices=CHAPTER_CARD_MODES, help="chapter card timing mode (overlay or shift)")
    p.add_argument("--fps", type=int, help="override output frames per second")
    p.add_argument("--episode-id", help="explicit episode id for tenant storage")
    p.add_argument("-o", "--out", help="optional path to save the returned plan JSON")
    p.add_argument("-y", "--yes", action="store_true", help="overwrite existing output without prompting")
    p.set_defaults(func=_plan)

    p = g.add_parser("validate", help="Validate sentence coverage, cue words, shot bounds, and character lock")
    p.add_argument("plan", help="plan JSON file (or '-')")
    p.add_argument("--profile", help="optional reference profile JSON file")
    p.add_argument("--words", help="optional measured word timestamps JSON list")
    p.add_argument("--max-shot-s", type=float, help="override max shot duration warning threshold (seconds)")
    p.add_argument("--min-shot-s", type=float, help="override min shot duration warning threshold (seconds)")
    p.set_defaults(func=_validate)

    p = g.add_parser("character-check", help="Run structural SVG lock and calibrated cross-beat vision check")
    p.add_argument("plan", help="plan JSON file (or '-')")
    p.add_argument("--fragments", help="optional JSON map of scene_id -> SVG fragment")
    p.add_argument("--threshold", type=float, help="explicit similarity threshold (0..1)")
    p.add_argument("--provider", choices=PROVIDERS, default="procedural")
    p.set_defaults(func=_character_check)

    p = g.add_parser("contact-sheet", help="Render a labeled mid-frame contact sheet preview before full render")
    p.add_argument("plan", help="plan JSON file (or '-')")
    p.add_argument("--episode-id", help="explicit episode id")
    p.add_argument("--provider", choices=PROVIDERS, default="procedural")
    p.add_argument("--columns", type=int, default=4, help="grid columns (1-8)")
    p.add_argument("-o", "--out", help="save contact sheet PNG to this local path")
    p.add_argument("-y", "--yes", action="store_true", help="overwrite existing output without prompting")
    p.set_defaults(func=_contact_sheet)

    p = g.add_parser("render", help="Render a 16:9 illustrated-explainer MP4 with per-shot caching and ffprobe QA")
    p.add_argument("plan", help="plan JSON file (or '-')")
    p.add_argument("--episode-id", help="reuse an episode id to resume from cached shots")
    p.add_argument("--narration", help="path to an immutable narration WAV file")
    p.add_argument("--words", help="optional measured word timestamps JSON list")
    p.add_argument("--provider", choices=PROVIDERS, default="procedural")
    p.add_argument("--threshold", type=float, help="explicit character consistency threshold (0..1)")
    p.add_argument("--concurrency", type=int, default=4, help="parallel shot workers (1-8)")
    p.add_argument("--skip-contact-sheet", action="store_true", help="skip generating contact_sheet.png")
    p.add_argument("--idempotency-key", help="optional Idempotency-Key header")
    p.add_argument("-y", "--yes", action="store_true", help="run non-interactively without prompting")
    p.set_defaults(func=_render)

    p = g.add_parser("list", help="List this tenant's illustrated-explainer episodes")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="Show one illustrated-explainer episode")
    p.add_argument("episode_id", help="episode id")
    p.set_defaults(func=_show)
