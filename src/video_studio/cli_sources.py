"""`video-studio sources url|pdf|social|audio`:
Turn an article URL, PDF upload, social post text, or audio upload into a 9:16 video over `POST /v1/jobs`.

Every subcommand calls the real HTTP API via `Client`, supports `--json` (one JSON document on stdout,
nothing else), never prompts in non-TTY / `--yes` / `--no-input` / `--json` modes, and exits non-zero on error.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any


def _submit_source(args: argparse.Namespace, source: dict[str, Any], *, upload: dict[str, Any] | None = None) -> int:
    from video_studio import cli, cli_output

    client = cli._client()
    idempotency_key = getattr(args, "idempotency_key", None)

    if getattr(args, "dry_run", False):
        est = client.estimate_source_job(source, topic=args.topic, template=args.template)
        payload = {"estimate": est, "source": source, **({"upload": upload} if upload else {})}

        def _render_est() -> None:
            c = cli._console()
            dur = (est.get("duration") or {}).get("expected_seconds")
            allowed = (est.get("quota") or {}).get("allowed")
            c.print(f"dry-run ({source['kind']}): template=[bold]{args.template}[/] allowed={allowed} expected_s={dur}")

        cli_output.emit(payload, _render_est, args=args, quiet_value=str(source["kind"]))
        return 0

    job = client.create_source_job(
        source,
        topic=args.topic,
        template=args.template,
        idempotency_key=idempotency_key,
        caption_style=args.caption_style,
        webhook_url=args.webhook_url,
    )

    if getattr(args, "wait", False):
        job = client.wait_for_job(str(job["id"]), timeout_s=args.wait_timeout)

    downloaded: list[str] | None = None
    download_dir = getattr(args, "download", None)
    if download_dir and job.get("status") == "succeeded":
        out_dir = Path(download_dir).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        signed_files = client.files(str(job["id"]))
        downloaded = [str(client.download(url, out_dir / Path(name).name)) for name, url in signed_files.items()]

    payload: dict[str, Any] = dict(job)
    if upload is not None:
        payload["upload"] = upload
    if downloaded is not None:
        payload["downloaded"] = downloaded

    def _render_job() -> None:
        c = cli._console()
        c.print(
            f"job [magenta]{job['id']}[/] ({source['kind']}) "
            f"status=[bold]{job.get('status')}[/] template={job.get('template')}"
        )
        if downloaded:
            c.print(f"downloaded {len(downloaded)} file(s) to {download_dir}")

    cli_output.emit(payload, _render_job, args=args, quiet_value=str(job["id"]))
    if getattr(args, "wait", False) and job.get("status") in ("failed", "cancelled"):
        return 1
    return 0


def _upload_local_source(args: argparse.Namespace, file_arg: str) -> tuple[str, dict[str, Any]]:
    from video_studio import cli, cli_output

    src = Path(file_arg).expanduser()
    if not src.is_file():
        raise FileNotFoundError(f"no such file: {src}")
    client = cli._client()
    headless = cli_output.is_json(args) or cli_output.is_quiet(args) or cli_output.is_no_input(args)
    up = client.upload(src) if headless else cli.upload_with_progress(client, src, cli._console())
    if up.get("status") != "ready":
        raise RuntimeError(f"upload rejected: {up.get('error') or up}")
    return str(up["id"]), up


def _cmd_url(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    url = (args.source_url or "").strip()
    if not url:
        return cli_output.emit_error(ValueError("article URL is required"), args=args, code="usage_error")
    return _submit_source(args, {"kind": "url", "url": url})


def _cmd_pdf(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    if bool(args.file) == bool(args.upload_id):
        return cli_output.emit_error(
            ValueError("pass either a local PDF file path or --upload-id, not both"),
            args=args,
            code="usage_error",
        )
    upload_meta: dict[str, Any] | None = None
    if args.file:
        try:
            upload_id, upload_meta = _upload_local_source(args, args.file)
        except FileNotFoundError as exc:
            return cli_output.emit_error(exc, args=args, code="file_not_found")
        except RuntimeError as exc:
            return cli_output.emit_error(exc, args=args, code="upload_rejected")
    else:
        upload_id = str(args.upload_id)
    return _submit_source(args, {"kind": "pdf", "upload_id": upload_id}, upload=upload_meta)


def _cmd_social(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    if bool(args.text) == bool(args.file):
        return cli_output.emit_error(
            ValueError("pass either social post text or --file, not both"),
            args=args,
            code="usage_error",
        )
    if args.file:
        src = Path(args.file).expanduser()
        if not src.is_file():
            return cli_output.emit_error(FileNotFoundError(f"no such file: {src}"), args=args, code="file_not_found")
        text = src.read_text(encoding="utf-8")
    else:
        text = args.text
    source: dict[str, Any] = {"kind": "social_post", "text": text}
    if args.author:
        source["author_handle"] = args.author
    if args.platform:
        source["platform"] = args.platform
    return _submit_source(args, source)


def _cmd_audio(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    if bool(args.file) == bool(args.upload_id):
        return cli_output.emit_error(
            ValueError("pass either a local audio file path or --upload-id, not both"),
            args=args,
            code="usage_error",
        )
    upload_meta: dict[str, Any] | None = None
    if args.file:
        try:
            upload_id, upload_meta = _upload_local_source(args, args.file)
        except FileNotFoundError as exc:
            return cli_output.emit_error(exc, args=args, code="file_not_found")
        except RuntimeError as exc:
            return cli_output.emit_error(exc, args=args, code="upload_rejected")
    else:
        upload_id = str(args.upload_id)
    source: dict[str, Any] = {"kind": "audio", "upload_id": upload_id}
    if args.language:
        source["language"] = args.language
    return _submit_source(args, source, upload=upload_meta)


def _add_common_job_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--topic", help="optional override title for the video (3-500 chars)")
    p.add_argument("--template", default="bold", help="template name or 'auto' (default: bold)")
    p.add_argument("--caption-style", help="caption style id from `video-studio caption-styles`")
    p.add_argument("--webhook-url", help="public HTTPS webhook URL for completion notification")
    p.add_argument("--dry-run", action="store_true", help="validate and estimate quota/duration without creating a job")
    p.add_argument("--wait", action="store_true", help="wait until the job reaches a terminal state")
    p.add_argument("--wait-timeout", type=int, default=300, help="max seconds to wait with --wait (default: 300)")
    p.add_argument("--download", metavar="DIR", help="download finished files into DIR (use with --wait)")
    p.add_argument("--idempotency-key", default=argparse.SUPPRESS, help="Idempotency-Key header for safe retries")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "sources",
        help="Turn an article URL, PDF, social post, or audio file into a 9:16 video",
    )

    p = g.add_parser("url", help="Summarize a public HTTPS article URL into a 9:16 video")
    p.add_argument("source_url", metavar="url", help="public HTTPS article URL (checked by netguard)")
    _add_common_job_flags(p)
    p.set_defaults(func=_cmd_url)

    p = g.add_parser("pdf", help="Upload or reference a PDF document and summarize it into a 9:16 video")
    p.add_argument("file", nargs="?", help="local .pdf file to upload (omit when passing --upload-id)")
    p.add_argument("--upload-id", help="existing ready PDF upload UUID from `video-studio uploads add`")
    _add_common_job_flags(p)
    p.set_defaults(func=_cmd_pdf)

    p = g.add_parser("social", help="Turn a social post or thread into a 9:16 video")
    p.add_argument("text", nargs="?", help="post or thread text (omit when passing --file)")
    p.add_argument("--file", metavar="PATH", help="read post or thread text from a UTF-8 file")
    p.add_argument("--author", help="optional author handle (e.g. @creator)")
    p.add_argument("--platform", help="optional source platform (e.g. x, linkedin, threads)")
    _add_common_job_flags(p)
    p.set_defaults(func=_cmd_social)

    p = g.add_parser("audio", help="Upload or reference an audio file, transcribe it, and match visuals")
    p.add_argument("file", nargs="?", help="local .wav/.mp3/.m4a/.flac file to upload (omit with --upload-id)")
    p.add_argument("--upload-id", help="existing ready audio upload UUID from `video-studio uploads add`")
    p.add_argument("--language", help="optional ISO 639-1 language code for transcription (default: en)")
    _add_common_job_flags(p)
    p.set_defaults(func=_cmd_audio)
