"""CLI command groups for localization, subtitles, and dubbing:
  video-studio translate job|languages|glossary ...
  video-studio subtitles validate|export|optimize ...
  video-studio dub create|status|languages ...

Every command calls the HTTP API through `Client`, supports `--json` (one JSON document on
stdout, nothing else), never prompts when `--yes` or non-TTY, and exits non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _confirm(prompt: str, *, yes: bool) -> bool:
    if yes or not sys.stdin.isatty():
        return True
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def _load_glossary_file(path: Path) -> list[dict[str, str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("terms") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("glossary file must be a JSON array or an object with a 'terms' list")
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("src") or not item.get("tgt"):
            raise ValueError("each glossary entry must have non-empty 'src' and 'tgt'")
        out.append({"src": str(item["src"]), "tgt": str(item["tgt"]), "note": str(item.get("note", ""))})
    return out


def _wait_job(client, job_id: str, *, timeout_s: float = 1800.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while True:
        job = client.job(job_id)
        if job.get("status") in {"succeeded", "failed", "cancelled"} or time.monotonic() >= deadline:
            return job
        time.sleep(2.0)


# ---------- translate ----------


def _translate_languages(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().localize_languages()
    except ClientError as exc:
        return _failed(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(data)
        return 0
    table = Table("code", "name", "script", "direction", "font")
    for row in data.get("languages", []):
        table.add_row(row["code"], row["name"], row["script"], row["direction"], row["font"])
    cli._console().print(table)
    return 0


def _translate_job(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    captions = None
    glossary = None
    try:
        if args.captions_file:
            raw = json.loads(Path(args.captions_file).read_text(encoding="utf-8"))
            captions = raw.get("captions") if isinstance(raw, dict) else raw
            if not isinstance(captions, list) or not all(isinstance(x, str) for x in captions):
                raise ValueError("--captions-file must contain a JSON array of strings")
        if args.glossary_file:
            glossary = _load_glossary_file(Path(args.glossary_file))
    except (OSError, ValueError) as exc:
        return _failed(exc)

    try:
        client = cli._client()
        job = client.translate_job_localized(
            args.job_id,
            args.lang,
            captions=captions,
            hook=args.hook,
            two_pass=args.two_pass,
            summarize=args.summarize,
            glossary=glossary,
            channel_id=args.channel,
            translation_style=args.style,
            length_fit=args.length_fit,
        )
        if args.wait:
            job = _wait_job(client, job["id"])
    except ClientError as exc:
        return _failed(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
    else:
        cli._console().print(f"translation job {job['id']} ({args.lang}): {job['status']}")
    return 0 if job.get("status") != "failed" else 1


def _glossary_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().get_glossary(channel_id=args.channel, include_default=not args.channel_only)
    except ClientError as exc:
        return _failed(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(data)
        return 0
    terms = data.get("terms", [])
    if not terms:
        cli._console().print("no glossary terms")
        return 0
    table = Table("source", "target", "note")
    for t in terms:
        table.add_row(t["src"], t["tgt"], t.get("note", ""))
    cli._console().print(table)
    return 0


def _glossary_add(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        if args.file:
            terms = _load_glossary_file(Path(args.file))
        else:
            if not args.src or not args.tgt:
                raise ValueError("pass --src and --tgt, or --file <glossary.json>")
            terms = [{"src": args.src, "tgt": args.tgt, "note": args.note or ""}]
        data = cli._client().add_glossary_terms(terms, channel_id=args.channel)
    except (OSError, ValueError, ClientError) as exc:
        return _failed(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(data)
    else:
        cli._console().print(f"glossary now has {len(data.get('terms', []))} term(s)")
    return 0


def _glossary_set(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        terms = _load_glossary_file(Path(args.file))
    except (OSError, ValueError) as exc:
        return _failed(exc)
    if not _confirm(f"Replace glossary with {len(terms)} term(s)?", yes=args.yes):
        print("aborted", file=sys.stderr)
        return 1
    try:
        data = cli._client().set_glossary(terms, channel_id=args.channel)
    except ClientError as exc:
        return _failed(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(data)
    else:
        cli._console().print(f"saved {len(data.get('terms', []))} glossary term(s)")
    return 0


def _glossary_remove(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if not _confirm(f"Remove glossary term {args.src!r}?", yes=args.yes):
        print("aborted", file=sys.stderr)
        return 1
    try:
        data = cli._client().delete_glossary_term(args.src, channel_id=args.channel)
    except ClientError as exc:
        return _failed(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(data)
    else:
        cli._console().print(f"removed glossary term {args.src!r}")
    return 0


# ---------- subtitles ----------


def _limit_payload(args: argparse.Namespace) -> dict:
    body: dict = {}
    if getattr(args, "lang", None):
        body["language"] = args.lang
    if getattr(args, "max_chars", None) is not None:
        body["max_chars_per_line"] = args.max_chars
    if getattr(args, "max_lines", None) is not None:
        body["max_lines"] = args.max_lines
    if getattr(args, "min_ms", None) is not None:
        body["min_duration_ms"] = args.min_ms
    if getattr(args, "max_ms", None) is not None:
        body["max_duration_ms"] = args.max_ms
    if getattr(args, "max_cps", None) is not None:
        body["max_cps"] = args.max_cps
    if getattr(args, "allow_orphans", False):
        body["forbid_orphan_words"] = False
    return body


def _subtitles_validate(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    if bool(args.job_id) == bool(args.file):
        return _failed(ValueError("pass either <job_id> or --file <path>"))
    body = _limit_payload(args)
    try:
        if args.file:
            p = Path(args.file)
            body["content"] = p.read_text(encoding="utf-8")
            body["format"] = "vtt" if p.suffix.lower() == ".vtt" else "srt"
            report = cli._client().validate_subtitles(body)
        else:
            report = cli._client().validate_job_subtitles(args.job_id, body)
    except (OSError, ClientError) as exc:
        return _failed(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(report)
    else:
        verdict = "PASS" if report.get("ok") else "FAIL"
        cli._console().print(
            f"subtitles {verdict}: {report.get('total_cues', 0)} cue(s), "
            f"{report.get('error_count', 0)} error(s), {report.get('warning_count', 0)} warning(s)"
        )
        violations = report.get("violations", [])
        if violations:
            table = Table("cue", "severity", "code", "message")
            for v in violations:
                table.add_row(str(v["cue_index"]), v["severity"], v["code"], v["message"])
            cli._console().print(table)
    return 0 if report.get("ok") or not args.strict else 1


def _subtitles_export(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().export_job_subtitles(
            args.job_id,
            fmt=args.format,
            reflow=args.reflow,
            max_chars_per_line=args.max_chars,
        )
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(data["content"], encoding="utf-8")
    except (OSError, ClientError) as exc:
        return _failed(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        payload = {**data, **({"written_to": str(args.out)} if args.out else {})}
        _emit_json(payload)
    elif args.out:
        cli._console().print(f"wrote {args.format.upper()} ({data['cue_count']} cues) to {args.out}")
    else:
        print(data["content"], end="")
    return 0


def _subtitles_optimize(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body = _limit_payload(args)
    body["llm_split"] = args.llm_split
    body["format"] = args.format
    try:
        data = cli._client().optimize_job_subtitles(args.job_id, body)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(data["content"], encoding="utf-8")
    except (OSError, ClientError) as exc:
        return _failed(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        payload = {**data, **({"written_to": str(args.out)} if args.out else {})}
        _emit_json(payload)
    else:
        rep = data.get("report", {})
        cli._console().print(
            f"optimized {len(data.get('cues', []))} cue(s) ({data['language']}): "
            f"{'PASS' if rep.get('ok') else 'FAIL'} ({rep.get('error_count', 0)} error(s))"
        )
    return 0


# ---------- dub ----------


def _dub_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict = {
        "language": args.lang,
        "speed": args.speed,
        "min_speed": args.min_speed,
        "max_speed": args.max_speed,
        "two_pass": not args.single_pass,
        "summarize": not args.no_summarize,
        "preserve_background": args.background,
        "include_original_audio": not args.no_original_track,
        "voice_match": args.voice_match,
        "burn_subtitles": args.burn_subtitles,
    }
    if args.voice:
        body["voice"] = args.voice
    if args.channel:
        body["channel_id"] = args.channel
    if args.style:
        body["translation_style"] = args.style

    try:
        if args.glossary_file:
            body["glossary"] = _load_glossary_file(Path(args.glossary_file))
        if args.captions_file:
            raw = json.loads(Path(args.captions_file).read_text(encoding="utf-8"))
            caps = raw.get("captions") if isinstance(raw, dict) else raw
            if not isinstance(caps, list) or not all(isinstance(x, str) for x in caps):
                raise ValueError("--captions-file must contain a JSON array of strings")
            body["captions"] = caps
        if args.voice_match:
            if not (args.consent_speaker and args.consent_rights_holder and args.consent_statement):
                raise ValueError(
                    "--voice-match requires --consent-speaker, --consent-rights-holder, and --consent-statement"
                )
            body["consent_attestation"] = {
                "attested": True,
                "speaker_name": args.consent_speaker,
                "rights_holder": args.consent_rights_holder,
                "statement": args.consent_statement,
                "scope": "dubbing-voice-match",
            }
        client = cli._client()
        job = client.dub_job(args.job_id, body)
        if args.wait:
            job = _wait_job(client, job["id"])
    except (OSError, ValueError, ClientError) as exc:
        return _failed(exc)

    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
    else:
        cli._console().print(f"dub job {job['id']} ({args.lang}): {job['status']}")
    return 0 if job.get("status") != "failed" else 1


def _dub_status(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        client = cli._client()
        job = _wait_job(client, args.job_id) if args.wait else client.job(args.job_id)
    except ClientError as exc:
        return _failed(exc)
    from video_studio import cli_output

    if cli_output.is_json(args):
        _emit_json(job)
    else:
        cli._console().print(f"dub job {job['id']}: {job['status']} ({job.get('detail') or ''})".strip())
    return 0 if job.get("status") != "failed" else 1


# ---------- registration ----------


def _add_limit_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--lang", help="ISO 639-1 language code (adjusts CJK vs Latin limits)")
    p.add_argument("--max-chars", dest="max_chars", type=int, help="Max characters per line")
    p.add_argument("--max-lines", dest="max_lines", type=int, help="Max lines per cue (default 2)")
    p.add_argument("--min-ms", dest="min_ms", type=int, help="Minimum cue duration in ms")
    p.add_argument("--max-ms", dest="max_ms", type=int, help="Maximum cue duration in ms")
    p.add_argument("--max-cps", dest="max_cps", type=float, help="Maximum reading speed in chars/sec")
    p.add_argument("--allow-orphans", dest="allow_orphans", action="store_true", help="Allow orphan words")


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    # --- translate ---
    tg = subcommands(sub, "translate", help="Translate captions and manage terminology glossaries")

    p = tg.add_parser("languages", help="List supported localization/caption languages (Latin, CJK, RTL)")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_translate_languages)

    p = tg.add_parser("job", help="Translate a succeeded job's captions into another language")
    p.add_argument("job_id", help="Source job UUID")
    p.add_argument("--lang", required=True, help="Target ISO 639-1 language code (e.g. es, ja, zh, ar)")
    p.add_argument(
        "--two-pass", dest="two_pass", action="store_true", help="Run faithful + expressive two-pass translation"
    )
    p.add_argument("--summarize", action="store_true", help="Extract per-video summary + glossary before translating")
    p.add_argument(
        "--length-fit", dest="length_fit", action="store_true", help="Trim translated lines to source timing"
    )
    p.add_argument("--style", help="Optional translation tone/style instruction")
    p.add_argument("--channel", help="Channel UUID whose saved glossary to include")
    p.add_argument("--glossary", dest="glossary_file", help="Path to JSON glossary file")
    p.add_argument("--captions-file", dest="captions_file", help="Path to JSON file with custom caption lines")
    p.add_argument("--hook", help="Custom translated hook title (when using --captions-file)")
    p.add_argument("--wait", action="store_true", help="Wait for the child translation job to finish")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_translate_job)

    gg = subcommands(tg, "glossary", help="Manage tenant and channel terminology glossaries")

    p = gg.add_parser("list", help="List glossary terms")
    p.add_argument("--channel", help="Channel UUID (optional)")
    p.add_argument("--channel-only", dest="channel_only", action="store_true", help="Exclude tenant default terms")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_glossary_list)

    p = gg.add_parser("add", help="Add or update glossary term(s)")
    p.add_argument("--src", help="Source term")
    p.add_argument("--tgt", help="Target translation")
    p.add_argument("--note", default="", help="Brief context note")
    p.add_argument("--file", help="Import multiple terms from a JSON file")
    p.add_argument("--channel", help="Channel UUID (optional)")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_glossary_add)

    p = gg.add_parser("set", help="Replace the tenant or channel glossary from a JSON file")
    p.add_argument("file", help="Path to JSON glossary file")
    p.add_argument("--channel", help="Channel UUID (optional)")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_glossary_set)

    p = gg.add_parser("remove", help="Remove one term from the glossary")
    p.add_argument("src", help="Source term to remove")
    p.add_argument("--channel", help="Channel UUID (optional)")
    p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_glossary_remove)

    # --- subtitles ---
    sg = subcommands(sub, "subtitles", help="Validate, optimize, and export subtitles (SRT/VTT/ASS)")

    p = sg.add_parser("validate", help="Validate subtitles against Netflix-style quality limits")
    p.add_argument("job_id", nargs="?", help="Job UUID to validate (omit when passing --file)")
    p.add_argument("--file", help="Local SRT or VTT file to validate via API")
    _add_limit_args(p)
    p.add_argument("--strict", action="store_true", help="Exit 1 when validation fails")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_subtitles_validate)

    p = sg.add_parser("export", help="Export job subtitles as SRT, VTT, or ASS")
    p.add_argument("job_id", help="Job UUID")
    p.add_argument("--format", choices=("srt", "vtt", "ass"), default="srt", help="Output subtitle format")
    p.add_argument("--reflow", action="store_true", help="Apply Netflix-style balanced reflow before export")
    p.add_argument("--max-chars", dest="max_chars", type=int, help="Max characters per line when reflowing")
    p.add_argument("--out", help="Write subtitle text to this local file")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_subtitles_export)

    p = sg.add_parser("optimize", help="Optimize job subtitles (meaning-split + balanced reflow + report)")
    p.add_argument("job_id", help="Job UUID")
    p.add_argument("--llm-split", dest="llm_split", action="store_true", help="Use LLM meaning-split for long lines")
    p.add_argument("--format", choices=("srt", "vtt", "ass"), default="srt", help="Export format in response")
    _add_limit_args(p)
    p.add_argument("--out", help="Write optimized subtitles to this local file")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_subtitles_optimize)

    # --- dub ---
    dg = subcommands(sub, "dub", help="Dub finished videos into target languages")

    p = dg.add_parser("create", help="Queue a dubbing job for a succeeded video")
    p.add_argument("job_id", help="Source job UUID")
    p.add_argument("--lang", required=True, help="Target ISO 639-1 language code")
    p.add_argument("--voice", help="Optional TTS voice id")
    p.add_argument("--speed", type=float, default=1.0, help="Base narration speed (0.7-1.3)")
    p.add_argument("--min-speed", dest="min_speed", type=float, default=0.85, help="Minimum duration-fit speed")
    p.add_argument("--max-speed", dest="max_speed", type=float, default=1.4, help="Maximum duration-fit speed")
    p.add_argument("--single-pass", dest="single_pass", action="store_true", help="Use single-pass translation")
    p.add_argument("--no-summarize", dest="no_summarize", action="store_true", help="Skip summary/glossary extraction")
    p.add_argument(
        "--background",
        choices=("auto", "demucs", "duck", "off"),
        default="auto",
        help="Background audio handling (Demucs stems if installed else ducking)",
    )
    p.add_argument(
        "--no-original-track", dest="no_original_track", action="store_true", help="Omit original audio stream"
    )
    p.add_argument(
        "--burn-subtitles", dest="burn_subtitles", action="store_true", help="Burn target subtitles into video"
    )
    p.add_argument(
        "--voice-match", dest="voice_match", action="store_true", help="Match source speaker (requires consent)"
    )
    p.add_argument("--consent-speaker", dest="consent_speaker", help="Attested source speaker name")
    p.add_argument("--consent-rights-holder", dest="consent_rights_holder", help="Attested rights holder")
    p.add_argument(
        "--consent-statement", dest="consent_statement", help="Explicit voice consent statement (>=10 chars)"
    )
    p.add_argument("--channel", help="Channel UUID whose saved glossary to include")
    p.add_argument("--glossary", dest="glossary_file", help="Path to JSON glossary file")
    p.add_argument("--captions-file", dest="captions_file", help="Path to JSON file with custom target lines")
    p.add_argument("--style", help="Optional translation style guidance")
    p.add_argument("--wait", action="store_true", help="Wait for the dub job to finish")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_dub_create)

    p = dg.add_parser("status", help="Check (or wait on) a dubbing job")
    p.add_argument("job_id", help="Dub job UUID")
    p.add_argument("--wait", action="store_true", help="Wait until terminal status")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_dub_status)

    p = dg.add_parser("languages", help="List supported dubbing languages")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p.set_defaults(func=_translate_languages)
