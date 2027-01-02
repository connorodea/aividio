import argparse
import difflib
import getpass
import importlib
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from video_studio import __version__

TERMINAL = {"succeeded", "failed", "cancelled"}

# Command groups that live in their own module, video_studio/cli_<name>.py. Each module has register(sub), which adds
# its parsers to the top-level sub-command action and sets func=<handler> on each; main() dispatches them like the
# built-in commands. A group can add to a built-in command (e.g. `fonts show`) through subcommands().
# - One module per line, with a trailing comma, so parallel branches each add one line and merge cleanly.
# - A group that extends a built-in command must also update that command's help text in main().
# - Every module is imported on every run: one that fails to import breaks the whole CLI, so keep heavy or optional
#   imports inside the handlers.
# fmt: off
GROUP_MODULES: tuple[str, ...] = (
    "assets",
    "scout_business",
    "fonts",
    "drafts",
    "uploads",
    "webhooks",
    "account",
    "channels",
    "agent",
    "commissioning",
    "styles",
    "visual_styles",
    "record",
    "desktop",
    "anim",
    "production",
    "creative",
    "style_bible",
    "film",
    "tools",
    "model3d",
    "localize",
    "dlq",
    "studio",
    "publish_adapter",
    "catalog",
    "renders",
    "render_templates",
    "storyboard",
    "budget",
    "auth",
    "team",
    "destinations",
    "illustrated",
    "scorecard",
    "social",
    "audio",
    "media",
    "exports",
    "magic_clips",
    "reframe",
    "sources",
    "transcript_cuts",
    "brand_kits",
    "broll",
    "scene_editor",
    "post_analytics",
    "youtube_analytics",
    "retention_timeline",
    "demo_capture",
    "dialogues",
    "motion_graphics",
    "gallery",
    "integrations",
    "intel",
    "public_tools",
    "music_videos",
    "gdrive",
    "characters",
    "longform",
    "avatars",
    "voice_studio",
    "self_avatars",
    "music",
    "link_imports",
    "channel_studio",
    "colab",
    "researched_scripts",
    "director",
)
# fmt: on

MAIN_EPILOG = """talk to the agent (docs/CLI.md, "Talk to the agent"):
  video-studio "make a 60 second video about ocean tides"
  video-studio ask "write a script about coffee, then make it into a video"
"""


# ---------- server-side admin commands (run where the database is reachable) ----------


def _render(args: argparse.Namespace) -> int:
    from video_studio.config import get_settings
    from video_studio.pipeline import build_providers, run_pipeline

    settings = get_settings()
    from video_studio.voices import check_choice

    if problem := check_choice(settings, getattr(args, "voice", None)):
        raise SystemExit(problem)
    picked: dict = {}
    if args.visuals is not None:  # no flag: the server's default visuals, as before
        from video_studio.pipeline import resolve_visuals

        visuals = resolve_visuals(settings, args.visuals)
        if visuals.warning:
            print(f"warning: {visuals.warning}", file=sys.stderr)
        picked["visuals"] = args.visuals
    if getattr(args, "visual_style", None):
        picked["visual_style"] = args.visual_style
    if getattr(args, "quality_tier", None):
        picked["quality_tier"] = args.quality_tier
    from video_studio import cli_rails

    rails = cli_rails.RailSession() if cli_rails.is_interactive_tty(args) else None
    if rails is not None:
        rails.spacer()
        rails.info(f"Rendering {args.topic!r} locally")

    def _on_stage(stage: str) -> None:
        if rails is not None:
            rails.step(f"stage: {stage}")
        else:
            print(f"stage: {stage}", file=sys.stderr)

    summary = run_pipeline(
        args.topic,
        Path(args.out),
        build_providers(settings, **_voice_kwargs(args), **picked),
        settings,
        on_stage=_on_stage,
        **({"captions": choice} if (choice := _local_caption_choice(args)) is not None else {}),
    )
    if "visuals" in picked:
        summary["visuals"] = visuals.provenance()
    if rails is not None:
        rails.end()
        rails.success(f"Rendered to {args.out}")
    print(json.dumps(summary, indent=2))
    return 0


def _pilot(args: argparse.Namespace) -> int:
    from video_studio.channels import ChannelConfig
    from video_studio.config import get_settings
    from video_studio.pilot import PilotBrief, PilotError, build_package, load_json_model

    try:
        channel = load_json_model(ChannelConfig, Path(args.channel_config))
        brief = load_json_model(PilotBrief, Path(args.brief))
        slug = args.channel_slug or Path(args.channel_config).stem
        manifest = build_package(
            channel,
            brief,
            Path(args.out),
            get_settings(),
            channel_slug=slug,
            on_stage=lambda s: print(f"stage: {s}", file=sys.stderr),
        )
    except PilotError as exc:
        raise SystemExit(f"pilot: {exc}") from exc
    print(json.dumps({k: manifest[k] for k in ("verification", "degraded", "review", "costs")}, indent=2))
    return 0 if manifest["verification"]["ok"] else 1


def _chart(args: argparse.Namespace) -> int:
    from video_studio import cli_output, config
    from video_studio.graphics import chart_agent

    settings = config.get_settings()
    if not settings.openrouter_api_key:
        if cli_output.is_json(args):
            return cli_output.emit_error(
                RuntimeError("Charts need a model key; set VS_OPENROUTER_API_KEY, then try again."),
                args=args,
                code="missing_api_key",
            )
        print("error: Charts need a model key; set VS_OPENROUTER_API_KEY, then try again.", file=sys.stderr)
        return 1
    try:
        data = Path(args.data).read_bytes().decode("utf-8-sig")
    except OSError as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="file_not_found")
        print(f"error: Could not read {args.data}; check the file name and try again.", file=sys.stderr)
        return 1
    except UnicodeDecodeError as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="invalid_file")
        print("error: The data file must be plain text; save it as CSV (UTF-8) and try again.", file=sys.stderr)
        return 1
    chat = chart_agent.OpenRouterChat(settings.openrouter_api_key)
    try:
        result = chart_agent.make_chart_video(args.request, data, args.out, chat=chat, model=settings.openrouter_model)
    except chart_agent.ChartError as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="chart_error")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    cli_output.emit(
        {
            "path": str(result.path),
            "width": result.width,
            "height": result.height,
            "frames": result.frames,
            "fps": result.fps,
            "duration_s": result.frames / result.fps,
        },
        lambda: print(f"Saved {result.path} ({result.width}x{result.height}, {result.frames / result.fps:g} seconds)."),
        args=args,
        quiet_value=str(result.path),
    )
    return 0


def _pilot_register(args: argparse.Namespace) -> int:
    import uuid
    from datetime import datetime

    from video_studio.config import get_settings
    from video_studio.db import session_scope
    from video_studio.pilot import PilotError, register_package

    publish_at = None
    if args.publish_at:
        publish_at = datetime.fromisoformat(args.publish_at)
        if publish_at.tzinfo is None:
            raise SystemExit("pilot-register: --publish-at needs a timezone offset, e.g. 2026-11-02T14:00:00+00:00")
    try:
        with session_scope() as db:
            job, pub = register_package(
                db,
                get_settings(),
                uuid.UUID(args.tenant),
                args.channel,
                Path(args.package),
                publish_at=publish_at,
            )
            out = {
                "job_id": str(job.id),
                "publication_id": str(pub.id),
                "state": pub.state.value,
                "metadata_version": pub.metadata_version,
                "next": "review it, then approve: POST /v1/publications/{id}/approve (docs/PUBLICATIONS.md)",
            }
    except PilotError as exc:
        raise SystemExit(f"pilot-register: {exc}") from exc
    except ValueError as exc:
        raise SystemExit(f"pilot-register: {exc}") from exc
    print(json.dumps(out, indent=2))
    return 0


def _local_caption_choice(args: argparse.Namespace):
    """--caption-style/--caption-emoji/--caption-font-file for a local render; None keeps the template's captions."""
    style, emoji, font = args.caption_style, args.caption_emoji, args.caption_font_file
    if style is None and emoji is None and font is None:
        return None
    if emoji is not None and style is None:
        raise SystemExit("--caption-emoji needs --caption-style")
    from video_studio.caption_styles import STYLES, is_known_style
    from video_studio.pipeline import CaptionChoice

    if style is not None and not is_known_style(style):
        raise SystemExit(f"unknown caption style; choose one of {', '.join(STYLES)}")
    if font is None:
        return CaptionChoice(style=style, emoji=emoji)
    import hashlib

    from video_studio.fonts import FontRejected, check_font

    path = Path(font).expanduser()
    try:
        data = path.read_bytes()
        checked = check_font(data, path.name, 50 * 1024 * 1024)
    except (OSError, FontRejected) as exc:
        raise SystemExit(f"caption font: {exc}") from exc
    sha = hashlib.sha256(data).hexdigest()
    return CaptionChoice(
        style=style, emoji=emoji, font_id=sha[:16], font_name=checked.family, font_file=path, font_sha256=sha
    )


def _create_tenant(args: argparse.Namespace) -> int:
    from video_studio.db import create_tenant, session_scope

    with session_scope() as db:
        tenant, key = create_tenant(db, args.name, args.plan)
        print(json.dumps({"tenant_id": str(tenant.id), "api_key": key}))
    return 0


def _create_key(args: argparse.Namespace) -> int:
    """Operator path for a tenant that lost every key: issue a new one and print it once. No MAX_ACTIVE_KEYS guard so
    emergency recovery works even when the tenant is at or over the active-key cap."""
    from video_studio.db import Tenant, create_api_key, session_scope
    from video_studio.observability import audit

    try:
        tenant_id = uuid.UUID(args.tenant_id)
    except ValueError:
        print("give a tenant id (a UUID)", file=sys.stderr)
        return 2
    with session_scope() as db:
        if db.get(Tenant, tenant_id) is None:
            print(f"no tenant {tenant_id}", file=sys.stderr)
            return 1
        key, raw = create_api_key(db, tenant_id)
        key_id = str(key.id)
    audit("api_key.created", credential_id=key_id, tenant=str(tenant_id), via="operator")
    print(json.dumps({"tenant_id": str(tenant_id), "id": key_id, "api_key": raw}))
    return 0


def _revoke_key(args: argparse.Namespace) -> int:
    """Operator path for a leaked or lost key. No last-key guard: the operator can issue a new one with create-key."""
    from sqlalchemy import func, select

    from video_studio.db import ApiKey, session_scope, utcnow
    from video_studio.observability import audit

    try:
        key_id = uuid.UUID(args.key_id)
    except ValueError:
        print("give an API key id (a UUID, from `video-studio keys list`)", file=sys.stderr)
        return 2
    with session_scope() as db:
        key = db.execute(select(ApiKey).where(ApiKey.id == key_id).with_for_update()).scalar_one_or_none()
        if key is None:
            print(f"no API key {key_id}", file=sys.stderr)
            return 1
        newly_revoked = key.revoked_at is None
        if newly_revoked:
            key.revoked_at = utcnow()
        db.flush()
        left = db.execute(
            select(func.count(ApiKey.id)).where(ApiKey.tenant_id == key.tenant_id, ApiKey.revoked_at.is_(None))
        ).scalar_one()
        payload = {
            "id": str(key.id),
            "tenant_id": str(key.tenant_id),
            "revoked_at": key.revoked_at.isoformat(),
            "active_keys_left": left,
        }
    if newly_revoked:
        audit("api_key.revoked", credential_id=payload["id"], tenant=payload["tenant_id"], via="operator")
    print(json.dumps(payload))
    if left == 0:
        hint = f"tenant has no active key now; issue one with `video-studio create-key {payload['tenant_id']}`"
        print(hint, file=sys.stderr)
    return 0


def _agent_costs(args: argparse.Namespace) -> int:
    """The deployment's month: the cap is one number for all tenants, so only the server's operator sees the total."""
    from video_studio.agent import budget, costs
    from video_studio.config import get_settings
    from video_studio.db import session_scope, utcnow

    settings, now = get_settings(), utcnow()
    try:
        start, end = costs.month_range(args.month, now)
    except ValueError:
        print("month must look like 2026-10", file=sys.stderr)
        return 2
    with session_scope() as db:
        summary = costs.claude_summary(db, start, end)
        open_entries = [
            {
                "id": str(e.id),
                "state": e.state,
                "tenant_id": str(e.tenant_id) if e.tenant_id else None,
                "reserved_usd": e.reserved_micros / budget.MICROS,
                "provider_message_id": e.provider_message_id,
                "note": e.note,
                "created_at": e.created_at.isoformat(),
            }
            for e in budget.unresolved(settings, db, now)
        ]
    print(
        json.dumps(
            {
                "month": start.strftime("%Y-%m"),
                "budget_usd": settings.agent_monthly_budget_usd,
                "remaining_usd": max(0.0, settings.agent_monthly_budget_usd - summary["charged_usd"]),
                "price_version": settings.agent_rate_card,
                **summary,
                "to_reconcile": open_entries,
            },
            indent=2,
        )
    )
    return 0


def _agent_reconcile(args: argparse.Namespace) -> int:
    from decimal import Decimal, InvalidOperation

    from video_studio.agent import budget
    from video_studio.config import get_settings

    try:
        actual = int(Decimal(args.usd) * budget.MICROS)
        entry_id = uuid.UUID(args.entry_id)
        budget.reconcile(get_settings(), entry_id, actual, args.note)
    except (InvalidOperation, ValueError, OverflowError):
        print("give a ledger entry id and a dollar amount such as 0.0123", file=sys.stderr)
        return 2
    except budget.ReconcileRefused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps({"id": str(entry_id), "state": "settled", "charged_usd": actual / budget.MICROS}))
    return 0


def _fish_agent(args: argparse.Namespace) -> int:
    """Provision, inspect, or bind a WhatsApp Business number to the Fish Audio Voice Agent."""
    import os

    from video_studio.config import get_settings
    from video_studio.fish_agent import DEFAULT_AGENT_NAME, FishAgentClient

    settings = get_settings()
    fish_key = getattr(args, "fish_api_key", None) or settings.fish_api_key or os.environ.get("VS_FISH_API_KEY", "")
    with FishAgentClient(fish_key) as client:
        if args.fagent_cmd == "status":
            agents = client.list_agents()
            tools = client.list_tools()
            phones = client.list_phone_numbers()
            print(
                json.dumps(
                    {
                        "agents": [
                            {
                                "id": a.get("agent_id") or a.get("id"),
                                "name": a.get("name"),
                                "status": a.get("status"),
                                "publication_state": a.get("publication_state"),
                                "published_version_number": a.get("published_version_number"),
                            }
                            for a in agents
                        ],
                        "tools": [
                            {
                                "id": t.get("tool_id") or t.get("id"),
                                "name": t.get("name"),
                                "method": t.get("method"),
                                "url": t.get("url"),
                                "used_by": t.get("used_by"),
                            }
                            for t in tools
                        ],
                        "phone_numbers": phones,
                    },
                    indent=2,
                )
            )
            return 0
        if args.fagent_cmd == "bind-whatsapp":
            target_agent = args.agent_id or settings.fish_agent_id
            if not target_agent:
                for item in client.list_agents():
                    if item.get("name") == DEFAULT_AGENT_NAME:
                        target_agent = str(item.get("agent_id") or item.get("id"))
                        break
            if not target_agent:
                print("error: no agent_id given and no FilmFusion Studio Agent found", file=sys.stderr)
                return 1
            bound = client.bind_phone_number(args.phone_number_id, target_agent)
            print(json.dumps(bound, indent=2))
            return 0
        studio_key = getattr(args, "studio_api_key", None) or os.environ.get("VS_API_KEY")
        result = client.provision_studio_agent(
            studio_base_url=args.studio_url,
            studio_api_key=studio_key,
            agent_id=args.agent_id,
            agent_name=args.name,
            voice_id=args.voice_id,
            tts_model=args.tts_model,
            webhook_secret=args.webhook_secret,
            phone_number_id=args.phone_number_id,
            publish=not args.no_publish,
            settings=settings,
        )
        print(json.dumps(result, indent=2))
        return 0


# ---------- client commands (talk to the HTTP API) ----------

_CONSOLE = None


def _console():
    """One shared console. VS_CLI_RECORD=<file.svg> also saves everything printed as an SVG."""
    global _CONSOLE
    if _CONSOLE is None:
        import atexit
        import os

        from rich.console import Console

        record_to = os.environ.get("VS_CLI_RECORD")
        _CONSOLE = Console(record=bool(record_to), width=100 if record_to else None)
        if record_to:
            from video_studio import cli_output

            record_title = cli_output.current_context().prog
            atexit.register(lambda: _CONSOLE.save_svg(record_to, title=record_title))
    return _CONSOLE


def _status_console(args: argparse.Namespace | None = None):
    """Console for progress/status lines: uses stderr when --json/--format json|jsonl is active so stdout stays pure."""
    from rich.console import Console

    from video_studio import cli_output

    if cli_output.is_machine_output(args):
        return Console(stderr=True)
    return _console()


def _client():
    from video_studio import cli_output
    from video_studio.client import Client, ClientConfig

    ctx = cli_output.current_context()
    cfg = ClientConfig.load(url=ctx.url, api_key=ctx.api_key)
    kw: dict = {"idempotency_key": ctx.idempotency_key}
    if ctx.timeout is not None:
        kw["timeout"] = ctx.timeout
    return Client(cfg, **kw)


def _login(args: argparse.Namespace) -> int:
    if getattr(args, "email", None):
        from video_studio.cli_auth import login_with_email

        return login_with_email(args)

    import httpx

    from video_studio import cli_output, cli_rails
    from video_studio.client import Client, ClientConfig, ClientError

    interactive_rails = cli_rails.is_interactive_tty(args)
    rails = cli_rails.RailSession() if interactive_rails else None

    key = args.key
    raw_url = getattr(args, "url", None)
    if rails is not None and not raw_url and not key:
        raw_url = rails.text("API URL", default="http://localhost:8080")
    if not key:
        if getattr(args, "yes", False):
            return cli_output.emit_error(
                cli_output.NoInputError("API key or --email required in non-interactive mode"), args=args
            )
        cli_output.require_interactive(
            "API key required: pass --key when running with --no-input or without a TTY", args=args
        )
        if rails is not None:
            key = rails.text("API key", secret=True, prompt_fn=getpass.getpass)
        else:
            key = getpass.getpass("API key: ").strip()
    url = (raw_url or "http://localhost:8080").rstrip("/")
    cfg = ClientConfig(url, key)
    timeout = cli_output.current_context().timeout
    payment_url: str | None = None
    try:
        c = Client(cfg, timeout=timeout) if timeout is not None else Client(cfg)

        def _verify() -> None:
            nonlocal payment_url
            c.health()
            try:
                c.jobs(limit=1)
            except ClientError as exc:
                if exc.status == 402:
                    status_info = c.billing_status() if hasattr(c, "billing_status") else {}
                    payment_url = status_info.get("pricing_url")
                else:
                    raise

        if rails is not None:
            with rails.spinner_step(f"Verifying credentials at {cfg.url}…", done_title=f"Authorized at {cfg.url}"):
                _verify()
        else:
            _verify()
    except (ClientError, httpx.HTTPError, TimeoutError, OSError) as exc:
        if cli_output.is_machine_output(args):
            return cli_output.emit_error(exc, args=args)
        msg = str(exc) or type(exc).__name__
        if rails is not None:
            rails.end()
            rails.failure(f"login failed: {msg}")
        else:
            _console().print(f"[red]✗ login failed:[/] {msg}")
        return cli_output.exit_code_for_error(exc)
    path = cfg.save()

    def _render_human() -> None:
        if rails is not None:
            rails.step("Saved credentials", f"{path} (mode 600)")
            rails.end()
            rails.success(
                f"logged in to {cfg.url} — saved to {path} (mode 600)",
                next_hint="Run `video-studio --help` to choose what to do next.",
            )
        else:
            _console().print(f"[green]✓ logged in[/] to {cfg.url} — saved to {path} (mode 600)")
        if payment_url:
            _console().print(f"[yellow]Payment required:[/] complete your subscription at {payment_url}")

    out: dict = {"ok": True, "url": cfg.url, "config_path": str(path), "logged_in": True}
    if payment_url:
        out["active"] = False
        out["pricing_url"] = payment_url

    cli_output.emit(
        out,
        _render_human,
        args=args,
        quiet_value=str(path),
    )
    return 0


def _poll_quiet(client, job_id: str) -> dict:
    from video_studio.cli_job_events import watch_job_quiet

    return watch_job_quiet(client, job_id)


def _poll_jsonl(client, job_id: str) -> dict:
    """Poll a job and emit one JSONL record per state/stage/progress update until terminal."""
    from video_studio import cli_output

    job = client.job(job_id)
    last_sig = (job.get("status"), job.get("stage"), job.get("progress"), job.get("detail"))
    cli_output.emit_jsonl_line(job)
    while job["status"] not in TERMINAL:
        time.sleep(0.4)
        job = client.job(job_id)
        sig = (job.get("status"), job.get("stage"), job.get("progress"), job.get("detail"))
        if sig != last_sig or job["status"] in TERMINAL:
            cli_output.emit_jsonl_line(job)
            last_sig = sig
    return job


def _download_files(client, job: dict, out_root: Path) -> dict[str, Path]:
    out = out_root / f"{job['id'][:8]}-{_slug(job.get('topic') or 'video')}"
    links = client.files(job["id"])
    return {name: client.download(url, out / name) for name, url in links.items()}


def _watch(client, job_id: str, console) -> dict:
    from video_studio.cli_job_events import watch_job

    return watch_job(client, job_id, console)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "video"


def _report(client, job: dict, out_root: Path, console, open_after: bool) -> dict[str, Path]:
    from video_studio import tui

    out = out_root / f"{job['id'][:8]}-{_slug(job['topic'])}"
    links = client.files(job["id"])
    files = {name: client.download(url, out / name) for name, url in links.items()}
    console.print(tui.summary_table(job["result"], files))
    timeline = json.loads(files["timeline.json"].read_text())
    console.print()
    console.print(tui.timeline_strip(timeline))
    wave = tui.waveform(files["output.mp4"])
    if wave is not None:
        console.print(wave)
    scenes = sorted((i for i in timeline["items"] if i["type"] == "visual"), key=lambda i: i["start_ms"])
    times = [(s["start_ms"] + s["duration_ms"] / 2) / 1000 for s in scenes][:6]
    if job.get("source_upload_id"):  # one long shot (an uploaded video): sample it evenly instead
        times = [timeline["duration_ms"] / 1000 * (k + 0.5) / 6 for k in range(6)]
    caps = sorted((i for i in timeline["items"] if i["type"] == "caption"), key=lambda i: i["start_ms"])
    labels = []
    for t in times:
        cue = next(
            (c["text"] for c in caps if c["start_ms"] / 1000 <= t < (c["start_ms"] + c["duration_ms"]) / 1000), ""
        )
        labels.append(f"{t:4.1f}s {cue}")
    frames = tui.extract_frames(files["output.mp4"], times, out / "frames")
    if frames:
        console.print()
        console.print("[bold]Storyboard[/] (scene midpoints)")
        console.print(tui.storyboard(frames, labels))
        sheet = tui.contact_sheet(frames, out / "contact_sheet.png")
        files["contact_sheet.png"] = sheet
        console.print(f"contact sheet: {sheet}")
    else:
        console.print("[yellow]ffmpeg not found: skipped storyboard and waveform[/]")
    if open_after and sys.platform == "darwin":
        subprocess.run(["open", str(files["output.mp4"])], check=False)
    return files


def limit_1_100(value: str) -> int:
    """argparse type for every --limit: the API accepts 1..100."""
    try:
        n = int(value)
    except ValueError:
        n = 0
    if not 1 <= n <= 100:
        raise argparse.ArgumentTypeError("must be a whole number between 1 and 100")
    return n


def confirm_delete(console, question: str, yes: bool) -> bool:
    """True on --yes or a typed 'delete'; otherwise says so and returns False. `question` is the whole question."""
    if yes:
        return True
    from video_studio import cli_output, cli_rails

    cli_output.require_interactive("confirmation required: pass --yes when running with --no-input or without a TTY")
    if cli_rails.is_interactive_tty():
        confirmed = cli_rails.RailSession().confirm(question, confirm_word="delete")
        if not confirmed:
            console.print("not deleted")
        return confirmed
    answer = input(f"{question} Type 'delete' to confirm: ")
    if answer.strip().lower() != "delete":
        console.print("not deleted")
        return False
    return True


def read_script_file(path: str) -> str:
    """A UTF-8 script file, with malformed markup refused here with the message the API would give (422)."""
    try:
        script = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(f"cannot read script file: {exc}") from exc
    # lazy on purpose: script_text pulls in pydantic and the timeline models, which every other command avoids
    from video_studio.script_text import parse_script

    try:
        parse_script(script)
    except ValueError as exc:
        raise SystemExit(f"script file: {exc}") from exc
    return script


def upload_with_progress(c, src: Path, console) -> dict:
    """Resumable upload of `src` with a progress bar; returns the server's upload record."""
    from rich.progress import BarColumn, DownloadColumn, Progress, TransferSpeedColumn

    with Progress("uploading", BarColumn(), DownloadColumn(), TransferSpeedColumn(), console=console) as bar:
        task = bar.add_task("upload", total=src.stat().st_size)
        return c.upload(src, lambda sent, _total: bar.update(task, completed=sent))


def finish_job(c, job_id: str, console, out: Path, open_after: bool = False) -> int:
    """Watch a job, then print the visuals note and download and preview the files. 1 if it did not succeed."""
    from video_studio import cli_rails, tui

    if cli_rails.is_interactive_tty():
        rails = cli_rails.RailSession()
        job = cli_rails.watch_stages_rail(
            c,
            job_id,
            stages=tui.STAGES,
            upload_stages=tui.UPLOAD_STAGES,
            terminal_statuses=TERMINAL,
            session=rails,
        )
        if job["status"] != "succeeded":
            rails.failure(f"job {job['status']}: {job.get('error') or ''}")
            return 1
        _print_visuals(job, console)
        files = _report(c, job, out, console, open_after)
        mp4 = files.get("output.mp4")
        rails.success(
            f"Video ready ({job['id'][:8]})" + (f" — {mp4}" if mp4 else ""),
            next_hint=f"Run `video-studio show {job['id']}` or `video-studio publish {job['id']}` next.",
        )
        return 0
    job = _watch(c, job_id, console)
    if job["status"] != "succeeded":
        console.print(f"[red]✗ job {job['status']}:[/] {job.get('error') or ''}")
        return 1
    _print_visuals(job, console)
    _report(c, job, out, console, open_after)
    return 0


def _make(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    console = _console()
    c = _client()
    script = read_script_file(args.script_file) if getattr(args, "script_file", None) else None
    extra: dict = {"script": script} if script is not None else {}
    if getattr(args, "transition", None):
        extra["transition"] = args.transition
    if getattr(args, "no_effects", False):
        extra["effects"] = False
    if getattr(args, "preset_id", None):
        extra["preset_id"] = args.preset_id
    if getattr(args, "brand_kit_id", None):
        extra["brand_kit_id"] = args.brand_kit_id
    if getattr(args, "webhook_url", None):
        extra["webhook_url"] = args.webhook_url
    if args.visuals:
        extra["visuals"] = args.visuals
    if getattr(args, "visual_style", None):
        extra["visual_style"] = args.visual_style
    if getattr(args, "quality_tier", None):
        extra["quality_tier"] = args.quality_tier
    if getattr(args, "dry_run", False):
        if getattr(args, "voiceover", None):
            return cli_output.emit_error(
                ValueError(
                    "--dry-run does not upload --voiceover; upload first with `video-studio uploads add` "
                    "and run `video-studio estimate --voiceover-upload-id <id>`"
                ),
                args=args,
                code="usage_error",
            )
        from video_studio.cli_core_extra import render_estimate

        est = c.estimate_job(args.topic, args.template, **extra, **_voice_kwargs(args), **_caption_kwargs(args))
        return render_estimate(est, as_json=cli_output.is_json(args))
    if getattr(args, "voiceover", None):
        extra["voiceover_upload_id"] = _upload_voiceover(c, Path(args.voiceover).expanduser(), _status_console(args))
    if getattr(args, "music", None):
        job = c.create_job_with_options(
            args.topic,
            idempotency_key=args.idempotency_key,
            template=args.template,
            music=args.music,
            **extra,
            **_voice_kwargs(args),
            **_caption_kwargs(args),
        )
    else:
        job = c.create_job(
            args.topic, args.idempotency_key, args.template, **extra, **_voice_kwargs(args), **_caption_kwargs(args)
        )
    if not getattr(args, "wait", True):
        cli_output.emit(
            job,
            lambda: console.print(f"✓ created job [magenta]{job['id']}[/] with template [bold]{job['template']}[/]"),
            args=args,
            quiet_value=job["id"],
        )
        return 0
    if cli_output.is_jsonl(args):
        job = _poll_jsonl(c, job["id"])
        if job["status"] != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"job {job['status']}: {job.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        files = _download_files(c, job, Path(args.out))
        cli_output.emit_jsonl_line(
            {"event": "downloaded", "job_id": job["id"], "files": {name: str(path) for name, path in files.items()}}
        )
        return 0
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        job = _poll_quiet(c, job["id"])
        if job["status"] != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"job {job['status']}: {job.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        files = _download_files(c, job, Path(args.out))
        payload = {**job, "files": {name: str(path) for name, path in files.items()}}
        cli_output.emit(payload, args=args, quiet_value=job["id"])
        return 0
    console.print(f"created job [magenta]{job['id']}[/] with template [bold]{job['template']}[/]")
    if not getattr(args, "wait", True):
        return 0
    return finish_job(c, job["id"], console, Path(args.out), args.open)


def _print_visuals(job: dict, console) -> None:
    """Which visuals the job used, and any warning (an "ai" job on a server without AI falls back to stock)."""
    result = job.get("result") or {}
    if v := result.get("visuals"):
        console.print(f"visuals: [bold]{v.get('used')}[/] (asked for {v.get('requested')})")
    for w in result.get("warnings") or []:
        console.print(f"[yellow]warning:[/] {w}")


def _upload_voiceover(c, src: Path, console) -> str:
    from video_studio.ingest import is_audio

    if not src.is_file():
        raise SystemExit(f"voiceover not found: {src}")
    if not is_audio(src.name):
        raise SystemExit("a voiceover is a .wav, .mp3, .m4a or .flac file")
    up = c.upload(src)
    if up.get("status") != "ready":
        raise SystemExit(f"voiceover rejected: {up.get('error') or up}")
    console.print(f"voiceover [magenta]{up['id']}[/] ready: {up['duration_ms'] / 1000:.1f} s")
    return up["id"]


def _caption_options(args: argparse.Namespace) -> dict:
    return {
        "style": args.style,
        "remove_silences": not args.keep_silences,
        "silence_threshold_ms": args.silence_ms,
        "silence_pace": args.silence_pace,
        "remove_fillers": not args.keep_fillers,
        "zoom": not args.no_zoom,
        "zoom_style": args.zoom_style,
        "hook_title": not args.no_hook,
        "hook_text": args.hook,
        "hook_template": args.hook_template,
        "language": args.language,
    }


def _caption(args: argparse.Namespace) -> int:
    """Uploaded talking-head video -> captioned, tightened 9:16 short. Via the API, or in-process with --local."""
    from video_studio import cli_output

    console = _console()
    status_console = _status_console(args)
    src = Path(args.video)
    if not src.is_file():
        if cli_output.is_json(args):
            return cli_output.emit_error(FileNotFoundError(f"no such file: {src}"), args=args, code="file_not_found")
        console.print(f"[red]no such file:[/] {src}")
        return 1
    options = _caption_options(args)
    if args.local:
        return _caption_local(src, options, Path(args.out), status_console, args.open, args=args)
    c = _client()
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        up = c.upload(src)
        size = f"{up['width']}x{up['height']}, {up['duration_ms'] / 1000:.1f} s"
        if cli_output.is_json(args):
            status_console.print(f"upload [magenta]{up['id']}[/] ready: {size}")
        job = c.create_caption_job(up["id"], options)
        if cli_output.is_json(args):
            status_console.print(f"created job [magenta]{job['id']}[/] with style [bold]{job['template']}[/]")
        job = _poll_quiet(c, job["id"])
        if job["status"] != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"job {job['status']}: {job.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        files = _download_files(c, job, Path(args.out))
        payload = {**job, "upload": up, "files": {name: str(path) for name, path in files.items()}}
        cli_output.emit(payload, args=args, quiet_value=job["id"])
        return 0
    up = upload_with_progress(c, src, console)
    size = f"{up['width']}x{up['height']}, {up['duration_ms'] / 1000:.1f} s"
    console.print(f"upload [magenta]{up['id']}[/] ready: {size}")
    job = c.create_caption_job(up["id"], options)
    console.print(f"created job [magenta]{job['id']}[/] with style [bold]{job['template']}[/]")
    job = _watch(c, job["id"], console)
    if job["status"] != "succeeded":
        console.print(f"[red]job {job['status']}:[/] {job.get('error') or ''}")
        return 1
    _report(c, job, Path(args.out), console, args.open)
    return 0


def _caption_local(
    src: Path, options: dict, out_root: Path, console, open_after: bool, *, args: argparse.Namespace | None = None
) -> int:
    from video_studio import cli_output
    from video_studio.caption_pipeline import CaptionOptions, run_caption_pipeline
    from video_studio.config import get_settings
    from video_studio.ingest import UploadRejected, ffprobe, sniff, validate_probe

    try:
        media = validate_probe(ffprobe(src), 24 * 3600, sniff(src))
    except UploadRejected as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="upload_rejected")
        console.print(f"[red]not usable:[/] {exc}")
        return 1
    out = out_root / _slug(src.stem)
    with console.status("captioning…") as status:
        summary = run_caption_pipeline(
            src,
            media.container,
            "local",
            out,
            get_settings(),
            CaptionOptions(**options),
            on_progress=lambda f, d: status.update(f"{f:4.0%}  {d}"),
        )
    from video_studio.caption_pipeline import clean_work

    clean_work(out)
    if cli_output.is_json(args):
        cli_output.emit_json(summary)
        return 0
    console.print_json(data=summary)
    console.print(f"[green]done[/] {out / 'output.mp4'}  (captions: {out / 'captions.srt'})")
    if open_after and sys.platform == "darwin":
        subprocess.run(["open", str(out / "output.mp4")], check=False)
    return 0


def _watch_cmd(args: argparse.Namespace) -> int:
    from video_studio import cli_output, cli_rails, tui

    console = _console()
    c = _client()
    if cli_output.is_jsonl(args):
        job = _poll_jsonl(c, args.job_id)
        if job["status"] == "succeeded" and args.download:
            files = _download_files(c, job, Path(args.out))
            cli_output.emit_jsonl_line(
                {"event": "downloaded", "job_id": job["id"], "files": {name: str(path) for name, path in files.items()}}
            )
        return 0 if job["status"] == "succeeded" else 1
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        job = _poll_quiet(c, args.job_id)
        payload = dict(job)
        if job["status"] == "succeeded" and args.download:
            files = _download_files(c, job, Path(args.out))
            payload["files"] = {name: str(path) for name, path in files.items()}
        cli_output.emit(payload, args=args, quiet_value=job["id"])
        return 0 if job["status"] == "succeeded" else 1
    if cli_rails.is_interactive_tty(args):
        rails = cli_rails.RailSession()
        job = cli_rails.watch_stages_rail(
            c,
            args.job_id,
            stages=tui.STAGES,
            upload_stages=tui.UPLOAD_STAGES,
            terminal_statuses=TERMINAL,
            session=rails,
        )
        if job["status"] == "succeeded":
            if args.download:
                _report(c, job, Path(args.out), console, False)
            rails.success(
                f"Job {job['id'][:8]} succeeded",
                next_hint=f"Run `video-studio show {job['id']}` to download and preview.",
            )
        else:
            rails.failure(f"job {job['status']}: {job.get('error') or ''}")
        return 0 if job["status"] == "succeeded" else 1
    job = _watch(c, args.job_id, console)
    if job["status"] == "succeeded" and args.download:
        _report(c, job, Path(args.out), console, False)
    return 0 if job["status"] == "succeeded" else 1


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    console = _console()
    c = _client()
    job = c.job(args.job_id)
    if job["status"] != "succeeded":
        if cli_output.is_json(args):
            return cli_output.emit_error(
                RuntimeError(f"job is {job['status']}: {job.get('error') or job.get('detail') or ''}"),
                args=args,
                code="job_not_succeeded",
            )
        console.print(f"job is {job['status']}: {job.get('error') or job.get('detail') or ''}")
        return 1
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        files = _download_files(c, job, Path(args.out))
        payload = {**job, "files": {name: str(path) for name, path in files.items()}}
        cli_output.emit(payload, args=args, quiet_value=job["id"])
        return 0
    _report(c, job, Path(args.out), console, args.open)
    return 0


def _jobs(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    rows = _client().jobs(limit=args.limit)
    colors = {"succeeded": "green", "failed": "red", "cancelled": "yellow", "running": "cyan"}
    cli_output.emit_table(
        rows,
        ("id", "status", "progress", "topic", "created", "duration"),
        lambda j: (
            j["id"][:8],
            f"[{colors.get(j['status'], 'white')}]{j['status']}[/]",
            f"{j['progress']:.0%}",
            j["topic"][:40],
            j["created_at"][:19].replace("T", " "),
            f"{j['result']['duration_ms'] / 1000:.1f}s" if j.get("result") else "",
        ),
        title=f"Jobs ({len(rows)})",
        args=args,
    )
    return 0


def _batch(args: argparse.Namespace) -> int:
    from rich.live import Live

    from video_studio import cli_output
    from video_studio.tui import batch_table

    console = _console()
    topics = [line.strip() for line in Path(args.file).read_text().splitlines() if line.strip()]
    c = _client()
    visuals = {
        k: v
        for k, v in (
            ("visuals", args.visuals),
            ("visual_style", getattr(args, "visual_style", None)),
            ("quality_tier", getattr(args, "quality_tier", None)),
        )
        if v is not None
    }
    preset_id = getattr(args, "preset_id", None)
    brand_kit_id = getattr(args, "brand_kit_id", None)
    transition = getattr(args, "transition", None)
    effects = getattr(args, "effects", None)
    music = getattr(args, "music", None)
    caption_kw = (
        _caption_kwargs(args)
        if any(getattr(args, k, None) is not None for k in ("caption_style", "caption_font", "caption_emoji"))
        else {}
    )
    use_preset_api = any(x is not None for x in (preset_id, brand_kit_id, transition, effects, music)) or bool(
        caption_kw
    )
    if use_preset_api:
        tpl_arg = None if ((preset_id or brand_kit_id) and args.template == "bold") else args.template
        batch = c.create_batch_with_preset(
            args.name or Path(args.file).stem,
            topics,
            preset_id=preset_id,
            brand_kit_id=brand_kit_id,
            template=tpl_arg,
            transition=transition,
            effects=effects,
            music=music,
            **_voice_kwargs(args),
            **visuals,
            **caption_kw,
        )
    else:
        batch = c.create_batch(
            args.name or Path(args.file).stem, topics, args.template, **_voice_kwargs(args), **visuals
        )
    if not getattr(args, "wait", True):
        cli_output.emit(
            batch,
            lambda: console.print(f"created batch [magenta]{batch['id']}[/] with {len(batch['jobs'])} jobs"),
            args=args,
            quiet_value=batch["id"],
        )
        return 0
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        while any(j["status"] not in TERMINAL for j in batch["jobs"]):
            time.sleep(1)
            batch = c.batch(batch["id"])
        ok = batch["counts"]["succeeded"]
        if args.download:
            for j in batch["jobs"]:
                if j["status"] == "succeeded":
                    out = Path(args.out) / f"{j['id'][:8]}-{_slug(j['topic'])}"
                    for name, url in c.files(j["id"]).items():
                        c.download(url, out / name)
        cli_output.emit(batch, args=args, quiet_value=batch["id"])
        return 0 if ok == len(batch["jobs"]) else 1
    console.print(f"created batch [magenta]{batch['id']}[/] with {len(batch['jobs'])} jobs")
    started = time.monotonic()
    with Live(batch_table(batch, started), console=console, refresh_per_second=4) as live:
        while any(j["status"] not in TERMINAL for j in batch["jobs"]):
            time.sleep(1)
            batch = c.batch(batch["id"])
            live.update(batch_table(batch, started))
    ok = batch["counts"]["succeeded"]
    console.print(f"[bold]{ok}/{len(batch['jobs'])} succeeded[/]")
    if args.download:
        for j in batch["jobs"]:
            if j["status"] == "succeeded":
                out = Path(args.out) / f"{j['id'][:8]}-{_slug(j['topic'])}"
                for name, url in c.files(j["id"]).items():
                    c.download(url, out / name)
        console.print(f"downloaded to {args.out}/")
    return 0 if ok == len(batch["jobs"]) else 1


def _scene_cuts_or_error(video: str | None) -> list[int] | None:
    """Scene boundaries for --video / --snap-scenes; prints one plain line and returns None on failure."""
    if not video:
        return None
    from video_studio.scenes import SceneError, detect_scenes, scene_cuts_ms

    try:
        return scene_cuts_ms(detect_scenes(video))
    except SceneError as exc:
        print(str(exc), file=sys.stderr)
        return None


def _scenes(args: argparse.Namespace) -> int:
    """Print each scene of a video as a plain line: 'Scene 1: 0:00 to 0:07'."""
    from video_studio import cli_output
    from video_studio.scenes import SceneError, detect_scenes, format_scene_lines

    try:
        scenes = detect_scenes(args.video)
    except SceneError as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="scene_error")
        print(str(exc), file=sys.stderr)
        return 1
    if cli_output.is_json(args):
        cli_output.emit_json([{"scene": i, "start_s": s, "end_s": e} for i, (s, e) in enumerate(scenes, 1)])
        return 0
    for line in format_scene_lines(scenes):
        print(line)
    return 0


def _scout(args: argparse.Namespace) -> int:
    """Print ranked faceless niche ideas as plain lines, each with the evidence it came from (UPS-692)."""
    import dataclasses

    from video_studio import cli_output
    from video_studio.config import get_settings
    from video_studio.scout import ScoutError, format_report_lines, load_evidence, run_scout

    settings = get_settings()
    try:
        evidence = load_evidence(Path(args.evidence)) if args.evidence else []
        report = run_scout(
            args.topic,
            api_key=settings.openrouter_api_key,
            model=settings.openrouter_model,
            evidence=evidence,
        )
    except ScoutError as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="scout_error")
        print(str(exc), file=sys.stderr)
        return 1
    if cli_output.is_json(args):
        if dataclasses.is_dataclass(report) and not isinstance(report, type):
            payload = dataclasses.asdict(report)
        elif hasattr(report, "model_dump"):
            payload = report.model_dump()
        elif isinstance(report, dict):
            payload = report
        else:
            payload = {"lines": list(format_report_lines(report, limit=max(1, args.limit)))}
        cli_output.emit_json(payload)
        return 0
    for line in format_report_lines(report, limit=max(1, args.limit)):
        print(line)
    return 0


def _clips(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.clips import find_clips, parse_srt

    cuts = _scene_cuts_or_error(args.video)
    if args.video and cuts is None:
        return 1
    clips = find_clips(
        parse_srt(Path(args.srt).read_text(encoding="utf-8-sig")),
        args.min,
        args.max,
        args.count,
        scene_cuts_ms=cuts,
    )
    cli_output.emit_table(
        clips,
        ("start", "end", "len", "score", "text", "why"),
        lambda c: (
            f"{c.start_ms / 1000:.1f}s",
            f"{c.end_ms / 1000:.1f}s",
            f"{(c.end_ms - c.start_ms) / 1000:.0f}s",
            f"{c.score:.2f}",
            c.text[:90],
            ", ".join(c.reasons),
        ),
        title=f"Top {len(clips)} clips",
        raw_data=[c.as_dict() for c in clips],
        column_kwargs={col: {"overflow": "fold"} for col in ("start", "end", "len", "score", "text", "why")},
        args=args,
    )
    return 0


def _repurpose(args: argparse.Namespace) -> int:
    """Long video -> transcript (Whisper) -> best clips -> vertical MP4s with SRT sidecars. Runs locally."""
    if args.engine == "clippingpro":
        from video_studio import cli_output
        from video_studio.clippingpro import repurpose

        if args.snap_scenes:
            print("--snap-scenes is available with the studio engine.", file=sys.stderr)
            return 2
        try:
            destination = repurpose(
                args.video, Path(args.out), args.count, args.min, args.max, args.whisper_model, args.picker
            )
        except subprocess.CalledProcessError as exc:
            print(f"ClippingPro exited with status {exc.returncode}.", file=sys.stderr)
            return 1
        except (ValueError, OSError) as exc:
            print(f"ClippingPro: {exc}", file=sys.stderr)
            return 1
        cli_output.emit(
            {"engine": "clippingpro", "output": str(destination)},
            lambda: print(destination),
            args=args,
            quiet_value=str(destination),
        )
        return 0
    if args.picker != "heuristic":
        print("--picker llm requires --engine clippingpro.", file=sys.stderr)
        return 2
    from video_studio import cli_output
    from video_studio.align import WhisperAligner
    from video_studio.captions import Cue
    from video_studio.clips import find_clips
    from video_studio.longvideo import cut_vertical, extract_audio_wav, probe_media, segments_from_words

    console = _console()
    src, out = Path(args.video), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    info = probe_media(src)
    cli_output.status_print(f"source: {info['width']}x{info['height']}, {info['duration_ms'] / 1000:.1f} s", args=args)
    if not info["has_audio"]:
        if cli_output.is_json(args):
            return cli_output.emit_error(
                RuntimeError("source has no audio track; nothing to transcribe"), args=args, code="no_audio"
            )
        console.print("[red]source has no audio track; nothing to transcribe[/]")
        return 1
    wav = extract_audio_wav(src, out / "audio.wav")
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        words = WhisperAligner(model_size=args.whisper_model).words(wav)
    else:
        with console.status("transcribing with Whisper…"):
            words = WhisperAligner(model_size=args.whisper_model).words(wav)
    segments = segments_from_words([(w.text, w.start_ms, w.end_ms) for w in words])
    cli_output.status_print(f"{len(words)} words, {len(segments)} segments", args=args)
    cuts = _scene_cuts_or_error(str(src)) if args.snap_scenes else None
    if args.snap_scenes and cuts is None:
        return 1
    snap_kwargs = {"scene_cuts_ms": cuts} if cuts is not None else {}
    clips = find_clips(segments, args.min, args.max, args.count, **snap_kwargs)
    cues = [Cue(s.text, s.start_ms, s.end_ms - s.start_ms) for s in segments]
    cut_rows: list[dict] = []
    for i, clip in enumerate(clips, 1):
        path = cut_vertical(src, clip, out / f"clip_{i:02d}.mp4", srt_cues=cues)
        cut_rows.append(
            {
                "index": i,
                "start_ms": clip.start_ms,
                "end_ms": clip.end_ms,
                "score": clip.score,
                "file": str(path),
            }
        )
    cli_output.emit_table(
        cut_rows,
        ("#", "range", "score", "file"),
        lambda r: (
            str(r["index"]),
            f"{r['start_ms'] / 1000:.1f}-{r['end_ms'] / 1000:.1f}s",
            f"{r['score']:.2f}",
            r["file"],
        ),
        title=f"{len(clips)} clips",
        id_key="file",
        args=args,
    )
    return 0 if clips else 1


YT_DIR = Path.home() / ".config" / "video-studio"
YT_TOKEN = "youtube_token.json"  # noqa: S105  (a file name: the token file `youtube login` saves in YT_DIR)


def _youtube_login(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.youtube import login

    token_path = YT_DIR / YT_TOKEN
    login(Path(args.client_secrets).expanduser(), token_path, open_browser=not args.no_browser)
    cli_output.emit(
        {"connected": True, "token_path": str(token_path)},
        lambda: _console().print(f"[green]YouTube connected[/] — token saved to {token_path} (mode 600)"),
        args=args,
        quiet_value=str(token_path),
    )
    return 0


def _job_metadata(c, files: dict, tmp: Path) -> dict:
    """The job's metadata.json, or {} for jobs finished before it existed."""
    if "metadata.json" not in files:
        return {}
    try:
        return json.loads(c.download(files["metadata.json"], tmp / "metadata.json").read_text())
    except (ValueError, OSError):
        return {}


def publish_fields(job: dict, meta: dict, args: argparse.Namespace) -> tuple[str, str, list[str]]:
    """Title, description and tags for an upload: the flags win, then metadata.json, then the job itself.
    The chapter lines (from the transcript) follow the description; the hashtags end it, since YouTube shows them
    above the title. Tags are the transcript's ranked words, falling back to hashtags only on older bundles."""
    from video_studio.metadata import DESCRIPTION_MAX, publish_description, publish_tags

    hashtags = [h for h in meta.get("hashtags") or [] if isinstance(h, str)]
    title = args.title or meta.get("title") or (job.get("result") or {}).get("title") or job.get("topic") or ""
    suffix = "\n\n" + " ".join(hashtags) if hashtags else ""
    if args.description:
        description = args.description
    elif rendered := publish_description(meta, limit=DESCRIPTION_MAX - len(suffix)):
        description = rendered + suffix
    else:
        description = job.get("topic") or ""
    tags = args.tag or publish_tags(meta)
    return title, description, tags


def _publish(args: argparse.Namespace) -> int:
    import tempfile

    from rich.progress import Progress

    from video_studio import cli_output
    from video_studio.render import probe
    from video_studio.youtube import VideoMeta, build_metadata, classify, load_credentials, upload

    console = _console()
    status_console = _status_console(args)
    c = _client()
    job = c.job(args.job_id)
    if job["status"] != "succeeded":
        if cli_output.is_json(args):
            return cli_output.emit_error(
                RuntimeError(f"job is {job['status']}; only succeeded jobs can be published"),
                args=args,
                code="job_not_succeeded",
            )
        console.print(f"[red]job is {job['status']}; only succeeded jobs can be published[/]")
        return 1
    creds = load_credentials(YT_DIR / YT_TOKEN)
    with tempfile.TemporaryDirectory() as tmp:
        files = c.files(job["id"])
        video = c.download(files["output.mp4"], Path(tmp) / "output.mp4")
        v = next(s for s in probe(video)["streams"] if s["codec_type"] == "video")
        meta = VideoMeta(int(v["width"]), int(v["height"]), job["result"]["duration_ms"])
        kind = args.kind if args.kind != "auto" else classify(meta)
        title, description, tags = publish_fields(job, _job_metadata(c, files, Path(tmp)), args)
        body = build_metadata(kind, title, description, tags, args.privacy)
        with Progress(console=status_console) as bar:
            task = bar.add_task(f"uploading {kind}", total=1.0)
            video_id = upload(creds, video, body, progress=lambda f: bar.update(task, completed=f))
    url = f"https://youtube.com/shorts/{video_id}" if kind == "short" else f"https://youtu.be/{video_id}"
    record_publication(YT_DIR / "publications.jsonl", job["id"], video_id, kind, args.privacy, url)
    cli_output.emit(
        {"job_id": job["id"], "video_id": video_id, "kind": kind, "privacy": args.privacy, "url": url},
        lambda: console.print(f"[green]published as {kind}[/] ({args.privacy}): {url}"),
        args=args,
        quiet_value=url,
    )
    return 0


def record_publication(path: Path, job_id: str, video_id: str, kind: str, privacy: str, url: str) -> None:
    """Append the upload to a local JSONL log (mode 600) so the YouTube video id outlives the terminal."""
    import os
    from datetime import UTC, datetime

    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "job_id": job_id,
        "video_id": video_id,
        "kind": kind,
        "privacy": privacy,
        "url": url,
        "uploaded_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(line) + "\n")


def _export(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    console = _console()
    c = _client()
    job = c.export(args.job_id, args.preset)
    if not getattr(args, "wait", True):
        cli_output.emit(
            job,
            lambda: console.print(f"export job [magenta]{job['id']}[/] ({args.preset})"),
            args=args,
            quiet_value=job["id"],
        )
        return 0
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        job = _poll_quiet(c, job["id"])
        if job["status"] != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"export {job['status']}: {job.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        files = _download_files(c, job, Path(args.out))
        payload = {**job, "files": {name: str(path) for name, path in files.items()}}
        cli_output.emit(payload, args=args, quiet_value=job["id"])
        return 0
    console.print(f"export job [magenta]{job['id']}[/] ({args.preset})")
    if not getattr(args, "wait", True):
        return 0
    job = _watch(c, job["id"], console)
    if job["status"] != "succeeded":
        console.print(f"[red]export {job['status']}:[/] {job.get('error') or ''}")
        return 1
    _report(c, job, Path(args.out), console, args.open)
    return 0


def _experiment(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli_output

    c, console = _client(), _console()
    if args.ecmd == "create":
        exp = c.create_experiment(args.topic, args.templates.split(","))
    elif args.ecmd == "record":
        exp = c.record_observation(
            args.experiment_id,
            variant=args.variant,
            impressions=args.impressions,
            views=args.views,
            watch_seconds=args.watch_seconds,
            likes=args.likes,
        )
    else:
        exp = c.experiment(args.experiment_id)

    def _render_human() -> None:
        res = exp["results"]
        t = Table(title=f"Experiment {exp['id']} — {exp['topic']}")
        for col in ("variant", "template", "job", "impressions", "views", "view rate", "avg watch s"):
            t.add_column(col)
        stats = res.get("variants") or {}
        for v in exp["variants"]:
            s = stats.get(v["key"], {})
            rate = s.get("view_rate")
            t.add_row(
                v["key"],
                v["template"],
                f"{v['job_id'][:8]} {v['status']}",
                str(s.get("impressions", 0)),
                str(s.get("views", 0)),
                "-" if rate is None else f"{rate:.1%}",
                "-" if s.get("avg_watch_s") is None else f"{s['avg_watch_s']:.1f}",
            )
        console.print(t)
        console.print(
            f"winner: [bold]{res.get('winner') or '-'}[/]"
            + (f"  ({res['reason']})" if res.get("reason") else "")
            + (f"  z={res['z']:.2f} p={res['p']:.4f}" if res.get("p") is not None else "")
        )

    cli_output.emit(exp, _render_human, args=args, quiet_value=str(exp.get("id", "")))
    return 0


def _recommend(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli_output

    r = _client().recommendation(args.half_life_days)
    console = _console()

    def _render_human() -> None:
        console.print(f"[bold]Recommended template:[/bold] {r['template']}  (confidence: {r['confidence']})")
        if r["reason"]:
            console.print(f"[dim]{r['reason']}[/dim]")
        t = Table(title="Evidence from A/B experiments")
        for col in ("template", "win weight", "wins", "lost", "view rate"):
            t.add_column(col)
        for name, v in sorted(r["scores"].items(), key=lambda kv: -kv[1]["win_weight"]):
            rate = "n/a" if v["pooled_view_rate"] is None else f"{v['pooled_view_rate']:.1%}"
            t.add_row(name, f"{v['win_weight']:.2f}", str(v["wins"]), str(v["tried"]), rate)
        console.print(t)

    cli_output.emit(r, _render_human, args=args, quiet_value=str(r.get("template", "")))
    return 0


def _stats(args: argparse.Namespace) -> int:
    from rich.table import Table
    from rich.text import Text

    from video_studio import cli_output
    from video_studio.tui import SPARK

    s = _client().analytics(args.days)
    console = _console()

    def _render_human() -> None:
        t = Table(title=f"Last {s['window_days']} days", show_header=False, box=None, padding=(0, 2))
        rate = "n/a" if s["success_rate"] is None else f"{s['success_rate']:.0%}"
        rows = [
            ("jobs", s["jobs_total"]),
            ("success rate", rate),
            ("rendered", f"{s['rendered_seconds']} s"),
            ("median turnaround", f"{s['median_turnaround_s']} s"),
            ("p95 turnaround", f"{s['p95_turnaround_s']} s"),
            ("retries", s["retries"]),
            ("edits", s["edits"]),
            ("batch jobs", s["batch_jobs"]),
        ]
        for k, v in rows:
            t.add_row(Text(k, style="bold"), str(v))
        console.print(t)
        counts = [d["created"] for d in s["daily"]]
        top = max(counts) or 1
        console.print(
            Text("jobs/day ", style="bold")
            + Text("".join(SPARK[min(7, c * 8 // (top + 1))] for c in counts), style="cyan")
            + Text(f"  (max {max(counts)})", style="dim")
        )
        by = Table(title="By template")
        for col in ("template", "jobs", "succeeded", "rendered s"):
            by.add_column(col)
        for name, v in sorted(s["by_template"].items()):
            by.add_row(name, str(v["jobs"]), str(v["succeeded"]), f"{v['rendered_seconds']:.0f}")
        console.print(by)
        posts = s.get("posts") or []
        if posts:
            pt = Table(title="Published posts")
            for col in ("publication", "platform", "views", "watch s", "likes", "engagement", "ctr"):
                pt.add_column(col)
            for p in posts:
                eng = "n/a" if p.get("engagement_rate") is None else f"{p['engagement_rate']:.1%}"
                ctr = "n/a" if p.get("ctr") is None else f"{p['ctr']:.1%}"
                pt.add_row(
                    str(p["publication_id"]),
                    str(p["platform"]),
                    str(p.get("views", 0)),
                    f"{float(p.get('watch_seconds', 0.0)):.1f}",
                    str(p.get("likes", 0)),
                    eng,
                    ctr,
                )
            console.print(pt)

    cli_output.emit(s, _render_human, args=args)
    return 0


def _transitions(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    rows = _client().transitions()
    cli_output.emit_table(
        rows,
        ("id", "kind", "name"),
        lambda tr: (tr["id"], tr["kind"], tr["name"]),
        title="Transitions",
        args=args,
    )
    return 0


def _templates(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    rows = _client().templates()
    cli_output.emit_table(
        rows,
        ("id", "origin", "name", "description"),
        lambda tpl: (tpl["id"], tpl.get("origin", "builtin"), tpl["name"], tpl["description"]),
        title="Templates",
        args=args,
    )
    return 0


def _voices(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    c = _client()
    if args.preview:
        dest = c.voice_preview(args.preview, Path(args.out) / f"voice-{args.preview}.wav")
        cli_output.emit(
            {"voice": args.preview, "path": str(dest)},
            lambda: _console().print(f"saved preview to {dest}"),
            args=args,
            quiet_value=str(dest),
        )
        if args.play and sys.platform == "darwin" and not cli_output.is_json(args):
            import subprocess

            subprocess.run(["afplay", str(dest)], check=False)
        return 0
    voices = c.voices()
    cli_output.emit_table(
        voices,
        ("id", "name", "language", "gender"),
        lambda v: (v["id"], v["name"], v["language_name"], v["gender"]),
        title="Voices",
        empty_message="No selectable voices: the server narrates with espeak (set VS_TTS_PROVIDER=kokoro).",
        args=args,
    )
    return 0


def _speed(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("speed must be a number") from exc
    if not 0.7 <= value <= 1.3:
        raise argparse.ArgumentTypeError("speed must be between 0.7 and 1.3")
    return value


def _voice_kwargs(args: argparse.Namespace) -> dict:
    """--voice/--speed as keyword arguments, only those given."""
    return {k: v for k in ("voice", "speed") if (v := getattr(args, k, None)) is not None}


def _add_voice_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--voice", help="Kokoro voice id from `video-studio voices` (default: the template's voice)")
    p.add_argument("--speed", type=_speed, help="narration speed 0.7-1.3; 1.0 = natural (default: template pace)")


def _add_visuals_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--visuals",
        choices=("ai", "stock"),
        help="ai = paid AI images and clips; stock = free Pexels/Pixabay (default: the server's, see `visuals`)",
    )
    p.add_argument(
        "--visual-style",
        help="visual style preset slug or custom id (e.g. anime, watercolor, claymation, cinematic)",
    )
    p.add_argument(
        "--quality-tier",
        choices=("standard", "high", "ultra"),
        help="fal.ai model quality tier: standard, high, or ultra (see `visual-styles tiers`)",
    )


def _visuals(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    console = _console()
    info = _client().visuals()

    def _render_human() -> None:
        for o in info["options"]:
            mark = " (default)" if o["id"] == info["default"] else ""
            state = "" if o["available"] else " [dim]not available[/]"
            console.print(f"[bold]{o['id']}[/]{mark}  {o['name']}{state}  ·  {o['cost_note']}")

    cli_output.emit(info, _render_human, args=args, quiet_value=str(info.get("default", "")))
    return 0


def _caption_kwargs(args: argparse.Namespace) -> dict:
    """--caption-style/--caption-font/--caption-emoji as keyword arguments, only those given."""
    if args.caption_emoji is not None and args.caption_style is None:
        raise SystemExit("--caption-emoji needs --caption-style")
    return {k: v for k in ("caption_style", "caption_font", "caption_emoji") if (v := getattr(args, k)) is not None}


def _add_caption_args(p: argparse.ArgumentParser, local: bool = False) -> None:
    p.add_argument("--caption-style", help="caption style id from `video-studio caption-styles` (default: template's)")
    p.add_argument(
        "--caption-emoji",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="icons above key words (default: the style's own setting)",
    )
    if local:
        p.add_argument("--caption-font-file", help="TTF/OTF font for the captions (you must hold a license for it)")
    else:
        p.add_argument("--caption-font", help="font id from `video-studio fonts list`")


def _caption_styles(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    c = _client()
    if args.preview:
        dest = c.caption_style_preview(args.preview, Path(args.out) / f"caption-style-{args.preview}.png")
        cli_output.emit(
            {"style": args.preview, "path": str(dest)},
            lambda: _console().print(f"saved preview to {dest}"),
            args=args,
            quiet_value=str(dest),
        )
        return 0
    rows = c.caption_styles()
    cli_output.emit_table(
        rows,
        ("id", "name", "animation", "position", "box", "emoji", "description"),
        lambda s: (
            s["id"],
            s["name"],
            s["animation"],
            s["position"],
            "yes" if s["box"] else "",
            "yes" if s["emoji"] else "",
            s["description"],
        ),  # fmt: skip
        title="Caption styles",
        args=args,
    )
    return 0


def _fonts(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    c, console = _client(), _console()
    if args.fcmd == "upload":
        font = c.upload_caption_font(Path(args.file).expanduser(), args.license, args.name or "")
        cli_output.emit(
            font,
            lambda: console.print(
                f"uploaded font [magenta]{font['id']}[/] ({font['family']}); use --caption-font {font['id']}"
            ),
            args=args,
            quiet_value=font["id"],
        )
        return 0
    if args.fcmd == "delete":
        font = c.delete_caption_font(args.font_id)
        cli_output.emit(
            font,
            lambda: console.print(f"deleted font {font['id']} ({font['name']})"),
            args=args,
            quiet_value=font["id"],
        )
        return 0
    rows = c.caption_fonts()
    cli_output.emit_table(
        rows,
        ("id", "name", "family", "format", "size", "license"),
        lambda f: (f["id"], f["name"], f["family"], f["format"], str(f["size_bytes"]), f["license_attestation"][:40]),
        title="Caption fonts",
        args=args,
    )
    return 0


def _channels(args: argparse.Namespace) -> int:
    import json

    from video_studio import cli_output

    c, console = _client(), _console()
    config = json.loads(Path(args.config).expanduser().read_text()) if getattr(args, "config", None) else None
    if args.ccmd in ("create", "edit"):
        body = {k: v for k, v in (("name", args.name), ("youtube_channel_id", args.youtube_channel_id)) if v}
        if config is not None:
            body["config"] = config
        if args.ccmd == "create":
            ch = c.create_channel({"slug": args.slug, "name": args.name or args.slug, **body})
        else:
            ch = c.update_channel(args.profile_id, body)
        cli_output.emit(
            ch,
            lambda: console.print(f"channel [magenta]{ch['id']}[/] {ch['slug']} version {ch['version']}"),
            args=args,
            quiet_value=ch["id"],
        )
        return 0
    if args.ccmd == "show":
        ch = c.channel(args.profile_id)
        cli_output.emit(ch, lambda: console.print_json(json.dumps(ch)), args=args, quiet_value=ch.get("id"))
        return 0
    rows = c.channels()
    cli_output.emit_table(
        rows,
        ("id", "slug", "name", "version", "youtube channel", "credential"),
        lambda ch: (
            ch["id"],
            ch["slug"],
            ch["name"],
            str(ch["version"]),
            ch["youtube_channel_id"] or "",
            "connected" if ch["credential"]["connected"] else "",
        ),
        title="Channels",
        args=args,
    )
    return 0


PUBLICATION_STATES = (
    "draft",
    "awaiting_review",
    "approved",
    "uploading",
    "processing",
    "scheduled",
    "published",
    "failed",
    "canceled",
    "reconciliation_required",
)


def _publication_line(pub: dict) -> str:
    when = pub.get("publish_at_local") or "not scheduled"
    video = f" video {pub['external_video_id']}" if pub.get("external_video_id") else ""
    return f"publication [magenta]{pub['id']}[/] {pub['state']} v{pub['metadata_version']} ({when}){video}"


def _publication_metadata(args: argparse.Namespace) -> dict:
    body: dict = {}
    if args.title:
        body["title"] = args.title
    if args.description is not None:
        body["description"] = args.description
    if args.tags is not None:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if args.privacy:
        body["privacy"] = args.privacy
    if args.publish_at:
        body["publish_at"] = args.publish_at
    return body


def _publications(args: argparse.Namespace) -> int:
    import json

    from video_studio import cli_output

    c, console = _client(), _console()
    cmd = args.pcmd
    if cmd == "list":
        rows = c.publications(channel_id=args.channel, state=args.state, limit=args.limit)
        cli_output.emit_table(
            rows,
            ("id", "state", "title", "version", "publish at (channel time)", "video", "last error"),
            lambda pub: (
                pub["id"],
                pub["state"],
                str(pub["metadata"].get("title", ""))[:40],
                str(pub["metadata_version"]),
                pub.get("publish_at_local") or "",
                pub.get("external_video_id") or "",
                (pub.get("last_error") or "")[:40],
            ),
            title="Publications",
            args=args,
        )
        return 0
    if cmd == "show":
        pub = c.publication(args.pub_id)
        cli_output.emit(pub, lambda: console.print_json(json.dumps(pub)), args=args, quiet_value=pub.get("id"))
        return 0
    out_payload: dict | None = None
    note: str | None = None
    if cmd == "create":
        body = {"job_id": args.job_id, **_publication_metadata(args)}
        if args.channel:
            body["channel_id"] = args.channel
        if args.next_slot:
            body["next_slot"] = True
        pub = c.create_publication(body)
    elif cmd == "edit":
        body = _publication_metadata(args)
        if args.clear_schedule:
            body["publish_at"] = None
        if not body:
            raise SystemExit("nothing to change: give --title, --description, --tags, --privacy or --publish-at")
        pub = c.update_publication(args.pub_id, body)
    elif cmd == "approve":
        # Approve exactly the video and metadata version shown here; a later edit makes the server refuse it.
        pub = c.publication(args.pub_id)
        meta = pub["metadata"]
        if not cli_output.is_json(args) and not cli_output.is_quiet(args):
            console.print(f"title: {meta.get('title', '')}")
            console.print(
                f"privacy: {meta.get('privacy', '')}  publish at: {pub.get('publish_at_local') or 'on upload'}"
            )
            console.print(f"metadata version {pub['metadata_version']}, video sha256 {pub['artifact_sha256']}")
        if not args.yes:
            cli_output.require_interactive(
                "confirmation required: pass --yes when running with --no-input or without a TTY", args=args
            )
            from video_studio import cli_rails

            if cli_rails.is_interactive_tty(args):
                approved = cli_rails.RailSession().confirm(
                    "Let the worker upload this exact video and metadata?",
                    confirm_word="approve",
                )
            else:
                answer = input("Type 'approve' to let the worker upload this exact video and metadata: ")
                approved = answer.strip().lower() == "approve"
            if not approved:
                console.print("not approved")
                return 1
        body = {"metadata_version": pub["metadata_version"], "artifact_sha256": pub["artifact_sha256"]}
        pub = c.publication_action(args.pub_id, "approve", body)
    elif cmd == "cancel":
        out_payload = c.publication_action(args.pub_id, "cancel")
        pub = out_payload["publication"]
        note = out_payload.get("note")
    elif cmd == "resolve":
        if bool(args.video_id) == bool(args.confirmed_absent):
            raise SystemExit("give exactly one of --video-id or --confirmed-absent")
        body = {"video_id": args.video_id} if args.video_id else {"confirmed_absent": True}
        pub = c.publication_action(args.pub_id, "resolve", body)
    else:  # submit, reconcile
        pub = c.publication_action(args.pub_id, cmd)

    def _render_human() -> None:
        if note:
            console.print(note)
        console.print(_publication_line(pub))
        if pub.get("last_error"):
            console.print(f"last error: {pub['last_error']}")

    cli_output.emit(out_payload if out_payload is not None else pub, _render_human, args=args, quiet_value=pub["id"])
    return 0


def _cancel(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    job = _client().cancel(args.job_id)
    cli_output.emit(
        job,
        lambda: _console().print(f"job {job['id'][:8]} -> {job['status']}"),
        args=args,
        quiet_value=job["id"],
    )
    return 0


def _purge(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    console = _console()
    question = (
        f"Have you downloaded and saved job {args.job_id[:8]}? Its video will be deleted from the "
        "server and cannot be recovered."
    )
    if not confirm_delete(console, question, args.yes):
        return 1
    job = _client().purge(args.job_id)
    cli_output.emit(
        job,
        lambda: console.print(f"job {job['id'][:8]}: files deleted from the server at {job['purged_at']}"),
        args=args,
        quiet_value=job["id"],
    )
    return 0


# ---------- API keys (PR-02). Kept as one block so it can move to cli_keys.py behind the GROUP_MODULES seam. ----------


def _client_for(url: str, key: str):
    from video_studio import cli_output
    from video_studio.client import Client, ClientConfig

    timeout = cli_output.current_context().timeout
    cfg = ClientConfig(url, key)
    return Client(cfg, timeout=timeout) if timeout is not None else Client(cfg)


def _confirm(prompt: str, word: str) -> bool:
    from video_studio import cli_output, cli_rails

    cli_output.require_interactive("confirmation required: pass --yes when running with --no-input or without a TTY")
    if cli_rails.is_interactive_tty():
        return cli_rails.RailSession().confirm(prompt, confirm_word=word)
    return input(f"{prompt} Type '{word}' to confirm: ").strip().lower() == word


def _keys_list(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    rows = _client().keys()
    cli_output.emit_table(
        rows,
        ("id", "created", "status"),
        lambda k: (
            k["id"],
            k["created_at"][:19],
            ("revoked " + k["revoked_at"][:19] if k["revoked_at"] else "active")
            + (" (in use)" if k["current"] else ""),
        ),
        args=args,
    )
    return 0


def _keys_create(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    made = _client().create_key()
    console = _console()

    def _render_human() -> None:
        console.print(f"[green]created key[/] {made['id']} — the key is shown once, store it now:")
        console.print(made["api_key"], markup=False, highlight=False, soft_wrap=True)

    cli_output.emit(made, _render_human, args=args, quiet_value=made["api_key"])
    return 0


def _keys_revoke(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    console = _console()
    if not args.yes and not _confirm(f"Revoke API key {args.key_id}? Calls made with it will fail at once.", "revoke"):
        console.print("not revoked")
        return 1
    key = _client().revoke_key(args.key_id, confirm_self=args.confirm_self)
    cli_output.emit(
        key,
        lambda: console.print(f"key {key['id']} revoked at {key['revoked_at']}"),
        args=args,
        quiet_value=key["id"],
    )
    return 0


def _keys_rotate(args: argparse.Namespace) -> int:
    """Create a key, save it to the CLI config, then revoke the old key using the new one (which proves it works)."""
    import os

    import httpx

    from video_studio import cli_output
    from video_studio.client import CONFIG_PATH, ClientConfig, ClientError

    console = _console()
    json_mode = cli_output.is_json(args)
    if os.environ.get("VS_API_KEY"):
        # The env var overrides the config, so a rotated key saved there would leave this CLI on a revoked key.
        msg = (
            "VS_API_KEY is set and overrides the CLI config; not rotated. Unset VS_API_KEY and run "
            "`video-studio keys rotate`, or run `video-studio keys create`, set VS_API_KEY to the new key, then "
            "`video-studio keys revoke <old key id>`."
        )
        if json_mode:
            return cli_output.emit_error(RuntimeError(msg), args=args, code="env_override")
        console.print(
            "[red]VS_API_KEY is set and overrides the CLI config; not rotated.[/] Unset VS_API_KEY and run "
            "`video-studio keys rotate`, or run `video-studio keys create`, set VS_API_KEY to the new key, then "
            "`video-studio keys revoke <old key id>`."
        )
        return 1
    old_client = _client()
    old = next((k for k in old_client.keys() if k["current"]), None)
    if old is None:
        if json_mode:
            return cli_output.emit_error(RuntimeError("cannot find the key in use"), args=args, code="not_found")
        console.print("[red]cannot find the key in use[/]")
        return 1
    if not args.yes and not _confirm(
        f"Create a new key, save it to {CONFIG_PATH}, then revoke key {old['id']}?", "rotate"
    ):
        console.print("not rotated")
        return 1
    try:
        made = old_client.create_key()
    except ClientError as exc:
        if exc.status != 409:
            raise
        made = old_client.rotate_key(old["id"])
        try:
            path = ClientConfig(old_client.cfg.url, made["api_key"]).save()
        except OSError as save_exc:
            if not json_mode:
                console.print(
                    f"[red]old key {old['id']} was revoked, and saving new key {made['id']} "
                    f"to {CONFIG_PATH} failed:[/] {save_exc}"
                )
            print(
                f"error: could not save {CONFIG_PATH} ({save_exc}); old key {old['id']} is already revoked. "
                f"Store new key {made['id']} now (shown once):\n{made['api_key']}",
                file=sys.stderr,
            )
            return 1
        try:
            _client_for(old_client.cfg.url, made["api_key"]).keys()
        except (ClientError, httpx.HTTPError) as verify_exc:
            if json_mode:
                return cli_output.emit_error(verify_exc, args=args, code="verify_failed")
            console.print(f"[green]new key[/] {made['id']} saved to {path} (mode 600)")
            console.print(f"old key {old['id']} revoked")
            console.print(f"[red]could not verify new key {made['id']}:[/] {verify_exc}")
            return 1

        def _render_rotated_cap() -> None:
            console.print(f"[green]new key[/] {made['id']} saved to {path} (mode 600)")
            console.print(f"old key {old['id']} revoked")

        cli_output.emit(
            {"id": made["id"], "revoked_key_id": old["id"], "config_path": str(path), "rotated": True},
            _render_rotated_cap,
            args=args,
            quiet_value=made["id"],
        )
        return 0
    new_client = _client_for(old_client.cfg.url, made["api_key"])
    try:
        new_client.keys()  # the new key works before anything is saved or revoked
        path = ClientConfig(old_client.cfg.url, made["api_key"]).save()
    except (ClientError, httpx.HTTPError, OSError) as exc:
        try:
            old_client.revoke_key(made["id"])
        except (ClientError, httpx.HTTPError):
            pass
        if json_mode:
            return cli_output.emit_error(exc, args=args, code="rotate_failed")
        console.print(f"[red]could not finish rotating key:[/] {exc}")
        return 1
    if not json_mode:
        console.print(f"[green]new key[/] {made['id']} saved to {path} (mode 600)")
    try:
        new_client.revoke_key(old["id"])
    except (ClientError, httpx.HTTPError) as exc:
        if json_mode:
            return cli_output.emit_error(exc, args=args, code="revoke_failed")
        console.print(f"[red]could not revoke the old key {old['id']}; it is still active:[/] {exc}")
        console.print(f"run `video-studio keys revoke {old['id']}` to finish")
        return 1
    cli_output.emit(
        {"id": made["id"], "revoked_key_id": old["id"], "config_path": str(path), "rotated": True},
        lambda: console.print(f"old key {old['id']} revoked"),
        args=args,
        quiet_value=made["id"],
    )
    return 0


def _demo(args: argparse.Namespace) -> int:
    """Full product check through the public API, with a PASS/FAIL table at the end."""
    import httpx
    from rich.table import Table

    from video_studio import cli_output
    from video_studio.client import ClientError
    from video_studio.render import probe
    from video_studio.timeline import Timeline

    console = _console()
    headless = cli_output.is_json(args) or cli_output.is_quiet(args)
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> bool:
        checks.append((name, ok, detail))
        return ok

    c = _client()
    try:
        check("API health", c.health()["status"] == "ok", c.cfg.url)
        job = c.create_job(args.topic)
        check("job accepted", job["status"] in ("queued", "running", "succeeded"), job["id"])
        job = _poll_quiet(c, job["id"]) if headless else _watch(c, job["id"], console)
        check("job succeeded", job["status"] == "succeeded", job.get("error") or "")
        check("progress reached 100%", job["progress"] >= 1.0, f"{job['progress']:.0%}")
        if job["status"] == "succeeded":
            files = (
                _download_files(c, job, Path(args.out)) if headless else _report(c, job, Path(args.out), console, False)
            )
            info = probe(files["output.mp4"])
            v = next(s for s in info["streams"] if s["codec_type"] == "video")
            a = [s for s in info["streams"] if s["codec_type"] == "audio"]
            check(
                "video is 1080x1920 H.264",
                (v["width"], v["height"], v["codec_name"]) == (1080, 1920, "h264"),
                f"{v['width']}x{v['height']} {v['codec_name']}",
            )
            check("audio track present (AAC)", len(a) == 1 and a[0]["codec_name"] == "aac")
            dur = float(info["format"]["duration"])
            check("duration matches timeline", abs(dur * 1000 - job["result"]["duration_ms"]) < 150, f"{dur:.2f}s")
            srt = files["captions.srt"].read_text()
            n_cues = len(re.findall(r"^\d+\n\d\d:\d\d:\d\d,\d{3} --> ", srt, re.M))
            check(
                "captions synced (SRT cues = timeline captions)", n_cues == job["result"]["captions"], f"{n_cues} cues"
            )
            Timeline.model_validate_json(files["timeline.json"].read_text())
            check("timeline.json validates", True)
            link = c.files(job["id"])["output.mp4"]
            req_timeout = getattr(c, "timeout", 30)
            forged = httpx.get(link[:-3] + ("AAA" if not link.endswith("AAA") else "BBB"), timeout=req_timeout)
            check("tampered download link rejected", forged.status_code == 403, f"HTTP {forged.status_code}")
            other = httpx.get(
                f"{c.cfg.url}/v1/jobs/{job['id']}", headers={"Authorization": "Bearer vs_invalid"}, timeout=req_timeout
            )
            check("invalid API key rejected", other.status_code == 401, f"HTTP {other.status_code}")
    except (ClientError, httpx.HTTPError, TimeoutError, OSError) as exc:
        check("no client errors", False, str(exc) or type(exc).__name__)

    passed = all(ok for _, ok, _ in checks)
    from video_studio import cli_output

    def _render_human() -> None:
        t = Table(title="End-to-end check")
        t.add_column("check")
        t.add_column("result")
        t.add_column("detail", style="dim")
        for name, ok, detail in checks:
            t.add_row(name, "[green]PASS[/]" if ok else "[red]FAIL[/]", detail)
        console.print(t)
        console.print(f"[bold {'green' if passed else 'red'}]{sum(ok for _, ok, _ in checks)}/{len(checks)} passed[/]")

    cli_output.emit(
        {
            "passed": passed,
            "checks": [{"name": name, "ok": ok, "detail": detail} for name, ok, detail in checks],
        },
        _render_human,
        args=args,
    )
    return 0 if passed else 1


def subcommands(
    sub: argparse._SubParsersAction, name: str, metavar: str = "COMMAND", **kw
) -> argparse._SubParsersAction:
    """The sub-command action of top-level command `name`, so a group module can add to a built-in command.
    If `name` is not a command yet, it is created with `kw` (e.g. help=...) and an empty, required sub-command action
    whose dest is `<name>_cmd` (hyphens become underscores)."""
    parser = sub.choices.get(name)
    if parser is None:
        parser = sub.add_parser(name, **kw)
        return parser.add_subparsers(dest=f"{name.replace('-', '_')}_cmd", required=True, metavar=metavar)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    raise ValueError(f"command {name!r} has no sub-commands to add to")


def _register_groups(sub: argparse._SubParsersAction) -> None:
    for name in GROUP_MODULES:
        importlib.import_module(f"video_studio.cli_{name}").register(sub)
    importlib.import_module("video_studio.cli_output").register(sub)
    importlib.import_module("video_studio.cli_core_extra").register(sub)
    importlib.import_module("video_studio.cli_billing").register(sub)
    importlib.import_module("video_studio.cli_clip_sourcing").register(sub)
    importlib.import_module("video_studio.cli_custom_templates").register(sub)
    importlib.import_module("video_studio.cli_style_from_url").register(sub)
    importlib.import_module("video_studio.cli_job_events").register(sub)
    importlib.import_module("video_studio.cli_chunk_bench").register(sub)
    importlib.import_module("video_studio.cli_enhance").register(sub)
    importlib.import_module("video_studio.cli_opportunities").register(sub)


_COMMAND_ALIASES: dict[str, str] = {
    "download": "show",
    "get": "show",
    "list": "jobs",
    "ls": "jobs",
    "delete": "purge",
    "rm": "purge",
    "remove": "purge",
    "status": "watch",
}


def _has_extra_words(parser: argparse.ArgumentParser, argv: list[str]) -> bool:
    """True when argv fails to parse only because of extra plain words (`show me my videos`). Missing required
    arguments (`fonts upload FILE` without --license) and unknown flags are not extra words. The parser's own error
    text is swallowed, so nothing is printed; `--help` and `--version` exit 0 and are not errors."""
    import contextlib
    import io

    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code in (0, None):
            return False
    else:
        return False
    marker = "unrecognized arguments:"
    text = sink.getvalue()
    if marker not in text:
        return False
    extras = text.split(marker, 1)[1].strip().splitlines()[0].split()
    return bool(extras) and not any(token.startswith("-") for token in extras)


def _positive_float(value: str) -> float:
    import math

    try:
        n = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number of seconds") from exc
    if not math.isfinite(n) or n <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return n


_ROOT_VALUE_OPTIONS = frozenset({"--url", "--api-key", "--idempotency-key", "--timeout", "--format"})
_GLOBAL_BOOL_FLAGS = ("--json", "--no-input", "--quiet", "--no-color", "--llms", "--llms-full")
_GLOBAL_VALUE_FLAGS: tuple[tuple[str, str, object, tuple[str, ...] | None], ...] = (
    ("--url", "url", None, None),
    ("--api-key", "api_key", None, None),
    ("--idempotency-key", "idempotency_key", None, None),
    ("--timeout", "client_timeout", _positive_float, None),
    ("--format", "output_format", None, ("table", "json", "jsonl")),
)


def _first_positional_index(argv: list[str]) -> int | None:
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return i + 1 if i + 1 < len(argv) else None
        if arg in _ROOT_VALUE_OPTIONS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return i
    return None


def _route_free_text(
    argv: list[str],
    commands: set[str],
    parser: argparse.ArgumentParser | None = None,
    *,
    allow_free_text: bool = True,
) -> tuple[list[str], str | None]:
    """Free text is a request to the agent. A sentence starts with the agent when its first word is not a command and
    more than one word follows (or it is quoted), and when its first word is a command or alias that does not parse
    with the words after it (`show me my videos`, `download the last video`): the whole sentence runs as `ask`. A
    single bare word or a command typo (`mkae`, `download`, `lsit`) is never a prompt: it stays a command error, with a
    did-you-mean hint when close to a command name. When `allow_free_text` is False (`--no-input`, `--json`, or non-TTY
    stdin), mistyped or unknown subcommands are never hijacked into `ask`. Returns (argv, hint)."""
    first = _first_positional_index(argv)
    if first is None:
        return argv, None
    word = argv[first]
    words_after = sum(1 for token in argv[first + 1 :] if not token.startswith("-"))
    if word in commands:
        if not allow_free_text or parser is None or words_after < 2 or not _has_extra_words(parser, argv):
            return argv, None
        return [*argv[:first], "ask", *argv[first:]], None
    if not allow_free_text:
        if word in _COMMAND_ALIASES:
            return argv, f"invalid choice: '{word}'. Did you mean '{_COMMAND_ALIASES[word]}'?"
        near = difflib.get_close_matches(word, sorted(commands | set(_COMMAND_ALIASES)), n=1, cutoff=0.5)
        if near:
            target = _COMMAND_ALIASES.get(near[0], near[0])
            return argv, f"invalid choice: '{word}'. Did you mean '{target}'?"
        return argv, None
    if " " not in word:
        if word in _COMMAND_ALIASES:
            if words_after >= 2:
                return [*argv[:first], "ask", *argv[first:]], None
            return argv, f"invalid choice: '{word}'. Did you mean '{_COMMAND_ALIASES[word]}'?"
        near = difflib.get_close_matches(word, sorted(commands | set(_COMMAND_ALIASES)), n=1, cutoff=0.6)
        if near:
            target = _COMMAND_ALIASES.get(near[0], near[0])
            return argv, f"invalid choice: '{word}'. Did you mean '{target}'?"
        if not any(not token.startswith("-") for token in argv[first + 1 :]):
            return argv, None
    return [*argv[:first], "ask", *argv[first:]], None


_ASK_BOOL_FLAGS = frozenset({"--once", "--yes", "--approve", "--deny"})
_ASK_VALUE_FLAGS = frozenset({"--conversation", "--project-id", "--timeout"})


def _agent_subcommands(parser: argparse.ArgumentParser) -> set[str]:
    sub = next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)
    if sub is None:
        return set()
    agent_parser = sub.choices.get("agent")
    if agent_parser is None:
        return set()
    agent_sub = next((a for a in agent_parser._actions if isinstance(a, argparse._SubParsersAction)), None)
    return set(agent_sub.choices) if agent_sub is not None else set()


def _rewrite_agent_argv(argv: list[str], parser: argparse.ArgumentParser) -> list[str]:
    """Backward compatibility: `video-studio agent <free text>` was an alias for `ask`.
    When the first token after `agent` is not a known `agent` control-suite subcommand (or when
    `ask`-only flags such as `--once` or `--conversation` follow `agent`), route to `ask`."""
    first = _first_positional_index(argv)
    if first is None or argv[first] != "agent":
        return argv
    rest = argv[first + 1 :]
    if not rest:
        return argv
    known = _agent_subcommands(parser)
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("-h", "--help"):
            return argv
        if tok == "--":
            return [*argv[:first], "ask", *rest]
        if tok in _ASK_BOOL_FLAGS:
            return [*argv[:first], "ask", *rest]
        if tok in _ASK_VALUE_FLAGS or any(tok.startswith(f"{flag}=") for flag in _ASK_VALUE_FLAGS):
            return [*argv[:first], "ask", *rest]
        if tok in _ROOT_VALUE_OPTIONS:
            i += 2
            continue
        if any(tok.startswith(f"{flag}=") for flag in _ROOT_VALUE_OPTIONS) or tok in _GLOBAL_BOOL_FLAGS:
            i += 1
            continue
        if tok.startswith("-"):
            return argv
        if tok in known:
            return argv
        return [*argv[:first], "ask", *rest]
    return argv


class _StudioArgumentParser(argparse.ArgumentParser):
    _is_root_parser: bool = False

    def format_help(self) -> str:
        from video_studio import cli_style

        return cli_style.format_parser_help(self)

    def parse_known_args(self, args=None, namespace=None):
        if self._is_root_parser:
            raw = list(sys.argv[1:] if args is None else args)
            args = _rewrite_agent_argv(raw, self)
        return super().parse_known_args(args, namespace)

    def error(self, message: str):
        from video_studio import cli_output

        if cli_output.is_machine_output():
            cli_output.emit_usage_error(message, json_mode=True)
            self.exit(cli_output.EXIT_USAGE)
        super().error(message)


def _attach_global_options(root: argparse.ArgumentParser) -> None:
    """Attach global harness flags to every subparser with default=SUPPRESS so flags work before or after commands."""
    stack: list[argparse.ArgumentParser] = []
    for action in root._actions:
        if isinstance(action, argparse._SubParsersAction):
            stack.extend(action.choices.values())

    seen: set[int] = set()
    while stack:
        p = stack.pop()
        if id(p) in seen:
            continue
        seen.add(id(p))

        existing_opts: dict[str, argparse.Action] = {}
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                stack.extend(action.choices.values())
            for opt in action.option_strings:
                existing_opts[opt] = action

        for flag in _GLOBAL_BOOL_FLAGS:
            if flag in existing_opts:
                existing_opts[flag].default = argparse.SUPPRESS
            else:
                p.add_argument(flag, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

        for flag, dest, conv, choices in _GLOBAL_VALUE_FLAGS:
            if flag in existing_opts:
                act = existing_opts[flag]
                if not act.required and act.dest == dest:
                    act.default = argparse.SUPPRESS
            else:
                kw: dict = {"dest": dest, "default": argparse.SUPPRESS, "help": argparse.SUPPRESS}
                if conv is not None:
                    kw["type"] = conv
                if choices is not None:
                    kw["choices"] = choices
                p.add_argument(flag, **kw)


def _menu(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    cli_output.require_interactive(
        "interactive menu requires a TTY (cannot run with --no-input or without a TTY)", args=args
    )
    from video_studio.menu.app import run

    return run(no_color=args.no_color)


def build_parser(prog: str = "video-studio") -> argparse.ArgumentParser:
    """The whole CLI parser: built-in commands and every group module. `main` runs it; tests parse with it."""
    from video_studio import cli_style

    parser = _StudioArgumentParser(
        prog=prog,
        description=cli_style.CLI_TAGLINE,
        epilog=MAIN_EPILOG.replace("video-studio ", f"{prog} "),
        formatter_class=cli_style.WhopStyleHelpFormatter,
    )
    parser._is_root_parser = True
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--no-color", action="store_true", help="no colors (same as NO_COLOR=1)")
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="output format: table (default), json (single document), or jsonl (newline-delimited stream)",
    )
    parser.add_argument("--json", action="store_true", default=False, help="alias for --format json")
    parser.add_argument(
        "--no-input",
        action="store_true",
        default=False,
        help="never prompt interactively; fail instead (also automatic when stdin is not a TTY)",
    )
    parser.add_argument("--url", default=None, metavar="URL", help="override API URL (VS_API_URL / config)")
    parser.add_argument(
        "--api-key", dest="api_key", default=None, metavar="KEY", help="override API key (VS_API_KEY / config)"
    )
    parser.add_argument(
        "--idempotency-key",
        dest="idempotency_key",
        default=None,
        metavar="KEY",
        help="Idempotency-Key header sent on POST-creating commands",
    )
    parser.add_argument(
        "--timeout",
        dest="client_timeout",
        type=_positive_float,
        default=None,
        metavar="SECONDS",
        help="HTTP client request timeout in seconds (default: 30)",
    )
    parser.add_argument("--quiet", action="store_true", default=False, help="suppress non-essential output")
    parser.add_argument(
        "--llms",
        action="store_true",
        default=False,
        help="print compact LLM-readable command manifest and exit",
    )
    parser.add_argument(
        "--llms-full",
        action="store_true",
        default=False,
        help="print full LLM-readable command reference manifest and exit",
    )
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("menu", help="Open the interactive full-screen app (the default with no command)")
    p.set_defaults(func=_menu)

    p = sub.add_parser("login", help="Save API URL and key, or sign in with --email")
    p.add_argument("--url", default=argparse.SUPPRESS, help="API URL (default: http://localhost:8080)")
    p.add_argument("--key", help="API key (prompted if omitted)")
    p.add_argument("--email", help="Account email address (mints an API key)")
    p.add_argument("--password", help="Account password for --email login")
    p.add_argument("--password-stdin", action="store_true", help="Read password from stdin for --email login")
    p.add_argument("--yes", action="store_true", help="Non-interactive mode; never prompt")
    p.add_argument("--json", action="store_true", help="Print raw JSON to stdout")
    p.set_defaults(func=_login)

    p = sub.add_parser("make", help="Create a video, watch it render, download and preview it")
    p.add_argument("topic")
    p.add_argument("--out", default="videos")
    p.add_argument("--open", action="store_true", help="Open the MP4 when done (macOS)")
    p.add_argument("--idempotency-key", default=argparse.SUPPRESS)
    p.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="wait for the job to finish via SSE, falling back to polling (--no-wait returns after queueing)",
    )
    p.add_argument("--script-file", help="narrate this UTF-8 text file instead of a written script; topic = title")
    p.add_argument(
        "--template",
        default="bold",
        help="bold | minimal | karaoke | calm | vintage-film | vhs | cinematic | auto (= `recommend` pick)",
    )
    p.add_argument(
        "--transition",
        help="scene transition: auto (template default) | none | film-burn | film-gate | glitch | an ffmpeg xfade "
        "name such as fade, slideup, circleopen (list: `video-studio transitions`)",
    )
    p.add_argument("--no-effects", action="store_true", help="no grade, texture, music or SFX from the effects pack")
    p.add_argument("--music", help="music track id from effects pack, or 'none' to disable music bed")
    _add_voice_args(p)
    _add_caption_args(p)
    _add_visuals_arg(p)
    p.add_argument(
        "--voiceover",
        metavar="FILE",
        help="narrate with your own recording (.wav/.mp3/.m4a/.flac) instead of TTS; captions and scenes follow it",
    )
    p.add_argument("--preset-id", help="saved preset id from `video-studio presets list`")
    p.add_argument("--brand-kit-id", help="saved brand kit id from `video-studio presets list --kind brand_kit`")
    p.add_argument("--webhook-url", help="HTTPS URL to receive a signed POST when the job finishes")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and estimate quota, duration and cost via POST /v1/jobs/estimate without creating a job",
    )
    p.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print raw JSON (job or --dry-run estimate)"
    )
    p.set_defaults(func=_make)

    p = sub.add_parser("caption", help="Caption your own talking-head video: cuts pauses, zooms, animated captions")
    p.add_argument("video", help="MP4, MOV, M4V, WebM or MKV with an audio track")
    p.add_argument("--style", default="pop", help="caption style id (see GET /v1/caption-styles)")
    p.add_argument("--hook", help="hook title text for the first 2 s (default: written from the transcript)")
    p.add_argument("--no-hook", action="store_true", help="no hook title")
    p.add_argument(
        "--hook-template", default="card", choices=("card", "banner", "bold", "slide"), help="hook title look"
    )
    p.add_argument("--no-zoom", action="store_true", help="no punch-in zooms")
    p.add_argument(
        "--zoom-style",
        default="smooth",
        choices=["smooth", "linear", "expo", "crash", "pulse", "drift"],
        help="punch-in curve",
    )
    p.add_argument("--keep-silences", action="store_true", help="do not cut pauses")
    p.add_argument("--silence-ms", type=int, default=400, help="cut pauses at least this long (200-3000)")
    p.add_argument(
        "--silence-pace",
        choices=("natural", "fast", "extra_fast"),
        help="pause pace preset: natural >=0.6 s, fast >=0.2 s, extra_fast >=0.1 s (overrides --silence-ms)",
    )
    p.add_argument("--keep-fillers", action="store_true", help="do not cut um/uh and restarted phrases")
    p.add_argument("--language", help="ISO 639-1 code of the speech (default: detect)")
    p.add_argument("--local", action="store_true", help="run on this machine instead of the API (needs ffmpeg + asr)")
    p.add_argument("--out", default="videos")
    p.add_argument("--open", action="store_true")
    p.set_defaults(func=_caption)

    p = sub.add_parser("batch", help="Render one video per line of a text file, with a live table")
    p.add_argument("file")
    p.add_argument("--name")
    p.add_argument("--template", default="bold", help="template id (built-in or custom), or auto")
    p.add_argument("--preset-id", help="saved preset id from `video-studio presets list`")
    p.add_argument("--brand-kit-id", help="saved brand kit id from `video-studio presets list --kind brand_kit`")
    p.add_argument("--transition", help="scene transition id (auto, none, film-burn, xfade, ...)")
    p.add_argument("--effects", action=argparse.BooleanOptionalAction, default=None, help="effects pack on/off")
    p.add_argument("--music", help="music track id or 'none'")
    _add_voice_args(p)
    _add_caption_args(p)
    _add_visuals_arg(p)
    p.add_argument("--download", action="store_true")
    p.add_argument("--out", default="videos")
    p.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="wait for the batch to finish (use --no-wait to return immediately)",
    )
    p.set_defaults(func=_batch)

    p = sub.add_parser("clips", help="Find the best short clips in a long video's SRT transcript")
    p.add_argument("srt")
    p.add_argument("--min", type=int, default=20)
    p.add_argument("--max", type=int, default=60)
    p.add_argument("--count", type=int, default=5)
    p.add_argument("--json", action="store_true")
    p.add_argument("--video", help="the video itself: clip edges snap to its scene cuts")
    p.set_defaults(func=_clips)

    p = sub.add_parser("scenes", help="List the scenes (shots) of a video file")
    p.add_argument("video")
    p.set_defaults(func=_scenes)

    p = sub.add_parser("scout", help="Rank faceless-channel niche ideas for a topic, each with its evidence")
    p.add_argument("topic")
    p.add_argument("--evidence", metavar="FILE", help="JSON list of sources {id, title, url, text} to back the ideas")
    p.add_argument("--limit", type=int, default=5, help="how many ideas to print (default 5)")
    p.set_defaults(func=_scout)

    p = sub.add_parser("youtube", help="YouTube account commands")
    ysub = p.add_subparsers(dest="ycmd", required=True)
    yl = ysub.add_parser("login", help="Connect a YouTube channel (OAuth in your browser)")
    yl.add_argument("--client-secrets", default="~/.config/gcloud/video-studio-youtube-client.json")
    yl.add_argument("--no-browser", action="store_true")
    yl.set_defaults(func=_youtube_login)

    p = sub.add_parser("publish", help="Upload a finished video to YouTube (Short or regular video)")
    p.add_argument("job_id")
    p.add_argument("--privacy", default="private", choices=["private", "unlisted", "public"])
    p.add_argument("--kind", default="auto", choices=["auto", "short", "video"])
    p.add_argument("--title")
    p.add_argument("--description")
    p.add_argument("--tag", action="append")
    p.set_defaults(func=_publish)

    p = sub.add_parser("repurpose", help="Cut the best vertical clips out of a long video (needs the asr extra)")
    p.add_argument("--engine", choices=["studio", "clippingpro"], default="studio")
    p.add_argument("--picker", choices=["heuristic", "llm"], default="heuristic", help="ClippingPro highlight picker")
    p.add_argument("video")
    p.add_argument("--out", default="clips")
    p.add_argument("--count", type=int, default=3)
    p.add_argument("--min", type=int, default=20)
    p.add_argument("--max", type=int, default=60)
    p.add_argument("--whisper-model", default="base.en")
    p.add_argument("--snap-scenes", action="store_true", help="start and end each clip on a scene cut when one is near")
    p.set_defaults(func=_repurpose)

    p = sub.add_parser("export", help="Re-render a finished video as vertical, square or landscape")
    p.add_argument("job_id")
    p.add_argument("--preset", required=True, choices=["vertical", "square", "landscape"])
    p.add_argument("--out", default="videos")
    p.add_argument("--open", action="store_true")
    p.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="wait for the export to finish via SSE, falling back to polling (--no-wait returns after queueing)",
    )
    p.set_defaults(func=_export)

    p = sub.add_parser("experiment", help="A/B test templates on one topic")
    esub = p.add_subparsers(dest="ecmd", required=True)
    e = esub.add_parser("create", help="Create an A/B template experiment on a topic")
    e.add_argument("topic")
    e.add_argument("--templates", required=True, help="comma-separated, 2-4 template ids")
    e.set_defaults(func=_experiment)
    e = esub.add_parser("record", help="Record performance observations for an experiment variant")
    e.add_argument("experiment_id")
    e.add_argument("--variant", required=True)
    for name in ("impressions", "views", "likes"):
        e.add_argument(f"--{name}", type=int, required=True)
    e.add_argument("--watch-seconds", type=float, required=True)
    e.set_defaults(func=_experiment)
    e = esub.add_parser("show", help="Show results and winner statistics for an experiment")
    e.add_argument("experiment_id")
    e.set_defaults(func=_experiment)

    p = sub.add_parser("stats", help="Usage analytics for your account")
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(func=_stats)

    p = sub.add_parser("recommend", help="Best template for you, from your A/B experiments")
    p.add_argument("--half-life-days", type=float, default=30.0, help="how fast old experiments lose weight")
    p.set_defaults(func=_recommend)

    p = sub.add_parser("templates", help="List video templates")
    p.set_defaults(func=_templates)

    p = sub.add_parser("transitions", help="List scene transitions for `make --transition`")
    p.set_defaults(func=_transitions)

    p = sub.add_parser("voices", help="List narration voices, or save (and play) a voice's preview")
    p.add_argument("--preview", metavar="VOICE_ID", help="download this voice's preview WAV")
    p.add_argument("--play", action="store_true", help="play the preview after download (macOS)")
    p.add_argument("--out", default="videos")
    p.set_defaults(func=_voices)

    p = sub.add_parser("caption-styles", help="List caption styles, or save a style's preview PNG")
    p.add_argument("--preview", metavar="STYLE_ID", help="download this style's preview PNG")
    p.add_argument("--out", default="videos")
    p.set_defaults(func=_caption_styles)

    p = sub.add_parser("fonts", help="Your caption fonts: list, upload (TTF/OTF), show or delete")
    fsub = p.add_subparsers(dest="fcmd", required=True)
    f = fsub.add_parser("list", help="List your uploaded caption fonts")
    f.set_defaults(func=_fonts)
    f = fsub.add_parser("upload", help="Upload a TTF or OTF caption font with license attestation")
    f.add_argument("file", help=".ttf or .otf file")
    f.add_argument("--license", required=True, help="your statement that you may use this font in videos")
    f.add_argument("--name", help="display name (default: the font's family)")
    f.set_defaults(func=_fonts)
    f = fsub.add_parser("delete", help="Delete an uploaded caption font by id")
    f.add_argument("font_id")
    f.set_defaults(func=_fonts)

    p = sub.add_parser(
        "channels", help="Your channel profiles (docs/CHANNELS.md): list, show, create, edit, version, credential"
    )
    csub = p.add_subparsers(dest="ccmd", required=True)
    f = csub.add_parser("list", help="List your channel profiles")
    f.set_defaults(func=_channels)
    f = csub.add_parser("show", help="Show a channel profile and its configuration")
    f.add_argument("profile_id")
    f.set_defaults(func=_channels)
    for name, ch_help in (
        ("create", "Create a new channel profile"),
        ("edit", "Update an existing channel profile (creates a new version)"),
    ):
        f = csub.add_parser(name, help=ch_help)
        if name == "create":
            f.add_argument("slug", help="short id, a-z 0-9 -")
        else:
            f.add_argument("profile_id")
        f.add_argument("--name")
        f.add_argument("--youtube-channel-id", help="UC... id of the channel this profile publishes to")
        f.add_argument("--config", help="JSON file with the whole ChannelConfig (edit: replaces it, new version)")
        f.set_defaults(func=_channels)

    p = sub.add_parser(
        "publications",
        help="YouTube publications (docs/PUBLICATIONS.md): list, show, create, edit, submit, approve, cancel, ...",
    )
    psub = p.add_subparsers(dest="pcmd", required=True)
    f = psub.add_parser("list", help="List YouTube publications with optional channel and state filters")
    f.add_argument("--channel", help="channel profile id")
    f.add_argument("--state", choices=PUBLICATION_STATES)
    f.add_argument("--limit", type=limit_1_100, default=100)
    f.set_defaults(func=_publications)
    for name, pub_help in (
        ("create", "Create a draft publication for a succeeded job"),
        ("edit", "Edit a publication's title, description, tags, privacy, or schedule"),
    ):
        f = psub.add_parser(name, help=pub_help)
        if name == "create":
            f.add_argument("job_id", help="a succeeded job whose files are still kept")
            f.add_argument("--channel", help="channel profile id (default: the job's channel)")
        else:
            f.add_argument("pub_id")
        f.add_argument("--title")
        f.add_argument("--description")
        f.add_argument("--tags", help="comma-separated")
        f.add_argument("--privacy", choices=("private", "unlisted", "public"))
        when = f.add_mutually_exclusive_group()
        when.add_argument("--publish-at", help="ISO 8601 time with offset, e.g. 2026-11-02T09:00:00-07:00")
        if name == "create":
            when.add_argument("--next-slot", action="store_true", help="the channel's next cadence slot")
        else:
            when.add_argument("--clear-schedule", action="store_true", help="remove publish_at")
        f.set_defaults(func=_publications)
    for name, pub_help in (
        ("show", "Show a publication's full metadata and state"),
        ("submit", "Submit a draft publication for review"),
        ("reconcile", "Reconcile a publication's upload state with YouTube"),
    ):
        f = psub.add_parser(name, help=pub_help)
        f.add_argument("pub_id")
        f.set_defaults(func=_publications)
    f = psub.add_parser("approve", help="approve the shown video + metadata version for upload")
    f.add_argument("pub_id")
    f.add_argument("--yes", action="store_true", help="do not ask")
    f.set_defaults(func=_publications)
    f = psub.add_parser("cancel", help="cancel before upload (cannot remove a video YouTube already has)")
    f.add_argument("pub_id")
    f.set_defaults(func=_publications)
    f = psub.add_parser("resolve", help="settle reconciliation_required after checking YouTube Studio")
    f.add_argument("pub_id")
    f.add_argument("--video-id", help="the video YouTube did create")
    f.add_argument("--confirmed-absent", action="store_true", help="you checked: no video was created")
    f.set_defaults(func=_publications)

    p = sub.add_parser("watch", help="Live progress for a job")
    p.add_argument("job_id")
    p.add_argument("--download", action="store_true")
    p.add_argument("--out", default="videos")
    p.set_defaults(func=_watch_cmd)

    p = sub.add_parser("show", help="Download and preview a finished job")
    p.add_argument("job_id")
    p.add_argument("--out", default="videos")
    p.add_argument("--open", action="store_true")
    p.set_defaults(func=_show)

    p = sub.add_parser(
        "jobs", help="List recent jobs, edit/translate captions, or stream live events (`jobs events ID`)"
    )
    p.add_argument("--limit", type=limit_1_100, default=20)
    p.set_defaults(func=_jobs)

    p = sub.add_parser("purge", help="Delete a downloaded job's video from the server")
    p.add_argument("job_id")
    p.add_argument("--yes", action="store_true", help="confirm you already downloaded the video")
    p.set_defaults(func=_purge)

    p = sub.add_parser("cancel", help="Cancel a job")
    p.add_argument("job_id")
    p.set_defaults(func=_cancel)

    # API keys (PR-02): one block, ready to move behind the GROUP_MODULES seam.
    p = sub.add_parser("keys", help="List, create, revoke or rotate this tenant's API keys")
    ks = p.add_subparsers(dest="keys_cmd", required=True)
    k = ks.add_parser("list", help="Every key: id, created, active or revoked, and which one is in use")
    k.set_defaults(func=_keys_list)
    k = ks.add_parser("create", help="Create a key and print it once (not saved)")
    k.set_defaults(func=_keys_create)
    k = ks.add_parser("revoke", help="Revoke a key by id; calls made with it fail at once")
    k.add_argument("key_id")
    k.add_argument("--yes", action="store_true", help="do not ask")
    k.add_argument("--confirm-self", action="store_true", help="allow revoking the key this CLI uses")
    k.set_defaults(func=_keys_revoke)
    k = ks.add_parser("rotate", help="Create a new key, save it to the CLI config, then revoke the old one")
    k.add_argument("--yes", action="store_true", help="do not ask")
    k.set_defaults(func=_keys_rotate)

    p = sub.add_parser("demo", help="Run a full end-to-end product check with PASS/FAIL results")
    p.add_argument("--topic", default="How bees make honey")
    p.add_argument("--out", default="videos")
    p.set_defaults(func=_demo)

    p = sub.add_parser("render", help="[server] Run the pipeline locally for one topic, no API")
    p.add_argument("topic")
    p.add_argument("--out", required=True, help="Job directory")
    _add_voice_args(p)
    _add_caption_args(p, local=True)
    _add_visuals_arg(p)
    p.set_defaults(func=_render)

    p = sub.add_parser("visuals", help="Show the visuals choices (ai | stock), the default and what each costs")
    p.set_defaults(func=_visuals)

    p = sub.add_parser(
        "pilot", help="[server] Render a channel pilot short from a brief and keep a verified package (docs/PILOTS.md)"
    )
    p.add_argument("--channel-config", required=True, help="channel profile config JSON (as for `channels create`)")
    p.add_argument("--brief", required=True, help="episode brief JSON")
    p.add_argument("--out", required=True, help="Job directory (re-run to resume)")
    p.add_argument("--channel-slug", help="slug recorded in package.json (default: the config file name)")
    p.set_defaults(func=_pilot)

    p = sub.add_parser(
        "pilot-register",
        help="[server] Register a verified pilot package as a job and a publication awaiting review",
    )
    p.add_argument("--tenant", required=True, help="tenant id")
    p.add_argument("--channel", required=True, help="channel profile slug (its config must match the package's)")
    p.add_argument("--package", required=True, help="pilot job directory with package.json")
    p.add_argument("--publish-at", help="ISO time with offset; the video stays private until then")
    p.set_defaults(func=_pilot_register)

    p = sub.add_parser(
        "chart",
        help="Make a bar chart video from a CSV file (a header row, then label,number rows)",
    )
    p.add_argument("request", help='What to show, in plain words, e.g. "bar chart of monthly sales"')
    p.add_argument("--data", required=True, type=Path, help="CSV file with a label column and a number column")
    p.add_argument("--out", type=Path, default=Path("chart.mp4"), help="Where to save the video (default chart.mp4)")
    p.set_defaults(func=_chart)

    p = sub.add_parser("create-tenant", help="[server] Create a tenant and print its API key once")
    p.add_argument("name")
    p.add_argument("--plan", default="free", choices=["free", "creator", "pro", "business", "self_hosted"])
    p.set_defaults(func=_create_tenant)

    p = sub.add_parser("create-key", help="[server] Issue a new API key for a tenant and print it once")
    p.add_argument("tenant_id")
    p.set_defaults(func=_create_key)

    p = sub.add_parser("revoke-key", help="[server] Revoke an API key by id (a leaked or lost key)")
    p.add_argument("key_id")
    p.set_defaults(func=_revoke_key)

    p = sub.add_parser(
        "agent-costs", help="[server] The agent's Claude spend for the whole server, and what to reconcile"
    )
    p.add_argument("--month", help="YYYY-MM, UTC; default this month")
    p.set_defaults(func=_agent_costs)

    p = sub.add_parser("agent-reconcile", help="[server] Record the real charge of a call whose cost is unknown")
    p.add_argument("entry_id")
    p.add_argument("--usd", required=True, help="the charge in the provider's console; 0 if it did not bill")
    p.add_argument("--note", required=True, help="where the figure came from")
    p.set_defaults(func=_agent_reconcile)

    p = sub.add_parser(
        "fish-agent",
        help="Fish Audio WhatsApp Voice Agent (docs/FISH_WHATSAPP_AGENT.md): setup, status, bind-whatsapp",
    )
    fasub = p.add_subparsers(dest="fagent_cmd", required=True)
    fa_setup = fasub.add_parser("setup", help="Provision or update the FilmFusion Voice Agent and webhook tools")
    fa_setup.add_argument(
        "--studio-url", help="Public HTTPS base URL of FilmFusion (default: https://studio.aividio.com)"
    )
    fa_setup.add_argument("--studio-api-key", help="Tenant API key for FilmFusion webhook tools (or set VS_API_KEY)")
    fa_setup.add_argument("--fish-api-key", help="Fish Audio API key (default: VS_FISH_API_KEY)")
    fa_setup.add_argument("--agent-id", help="Existing Fish Audio agent ID to update")
    fa_setup.add_argument("--name", default="FilmFusion Studio Agent", help="Agent display name")
    fa_setup.add_argument("--voice-id", help="Fish Audio voice ID (default: VS_FISH_AUDIO_VOICE)")
    fa_setup.add_argument("--tts-model", help="Fish Audio agent TTS model: drama-3 or s2.1-pro")
    fa_setup.add_argument("--webhook-secret", help="HMAC signing secret for inbound/post-call webhooks")
    fa_setup.add_argument("--phone-number-id", help="Optional WhatsApp phone_number_id to bind immediately")
    fa_setup.add_argument("--no-publish", action="store_true", help="Update draft without publishing a live version")
    fa_setup.set_defaults(func=_fish_agent)
    fa_status = fasub.add_parser(
        "status", help="Show provisioned Fish Audio agents, webhook tools, and WhatsApp numbers"
    )
    fa_status.add_argument("--fish-api-key", help="Fish Audio API key (default: VS_FISH_API_KEY)")
    fa_status.set_defaults(func=_fish_agent)
    fa_bind = fasub.add_parser("bind-whatsapp", help="Bind an imported WhatsApp phone_number_id to the agent")
    fa_bind.add_argument("phone_number_id", help="Phone number ID from `video-studio fish-agent status`")
    fa_bind.add_argument("--agent-id", help="Agent ID to bind (default: FilmFusion Studio Agent)")
    fa_bind.add_argument("--fish-api-key", help="Fish Audio API key (default: VS_FISH_API_KEY)")
    fa_bind.set_defaults(func=_fish_agent)

    _register_groups(sub)
    importlib.import_module("video_studio.cli_misc_api").register(sub)
    _attach_global_options(parser)
    cli_style.attach_help_metadata(parser)
    return parser


def _pre_extract_format(argv: list[str]) -> str | None:
    """Detect `--format <val>` or `--format=<val>` in raw argv before argparse runs."""
    for i, tok in enumerate(argv):
        if tok == "--":
            break
        if tok == "--format" and i + 1 < len(argv):
            val = argv[i + 1]
            if val in ("table", "json", "jsonl"):
                return val
        elif tok.startswith("--format="):
            val = tok.split("=", 1)[1]
            if val in ("table", "json", "jsonl"):
                return val
    return None


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    import os

    from video_studio import cli_catalog, cli_output

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    pre_format = _pre_extract_format(raw_argv)
    pre_json = "--json" in raw_argv or pre_format == "json"
    pre_no_input = "--no-input" in raw_argv
    if "--no-color" in raw_argv:
        os.environ["NO_COLOR"] = "1"
    cli_output.set_context(
        json_mode=pre_json,
        output_format=pre_format,
        explicit_no_input=pre_no_input,
        prog=prog or "video-studio",
    )

    try:
        parser = build_parser() if prog is None else build_parser(prog=prog)
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

        # Handle `--llms` / `--llms-full` manifest flag at root or scoped to a top-level group.
        if "--llms" in raw_argv or "--llms-full" in raw_argv:
            want_full = "--llms-full" in raw_argv
            first_idx = _first_positional_index(raw_argv)
            target_group = raw_argv[first_idx] if first_idx is not None and raw_argv[first_idx] in sub.choices else None
            manifest = cli_catalog.render_llms_manifest(parser=parser, full=want_full, group=target_group)
            sys.stdout.write(manifest)
            sys.stdout.flush()
            return cli_output.EXIT_OK

        allow_free_text = not (pre_json or pre_format == "jsonl" or pre_no_input or not cli_output.stdin_is_tty())
        routed_argv = _rewrite_agent_argv(raw_argv, parser)
        routed_argv, hint = _route_free_text(routed_argv, set(sub.choices), parser, allow_free_text=allow_free_text)
        if hint:
            parser.error(hint)
        args = parser.parse_args(routed_argv)
        effective_fmt = cli_output.get_output_format(args)
        if effective_fmt == "json":
            args.json = True
        cli_output.set_context(
            json_mode=effective_fmt == "json",
            output_format=effective_fmt,
            explicit_no_input=bool(getattr(args, "no_input", False)),
            quiet=bool(getattr(args, "quiet", False)),
            url=getattr(args, "url", None),
            api_key=getattr(args, "api_key", None),
            idempotency_key=getattr(args, "idempotency_key", None),
            timeout=getattr(args, "client_timeout", None),
            prog=parser.prog,
        )
        if args.no_color:
            os.environ["NO_COLOR"] = "1"
        if args.cmd is None:
            if cli_output.is_no_input(args) or cli_output.is_machine_output(args):
                parser.print_help()
                return cli_output.EXIT_OK
            args.func = _menu
        try:
            return args.func(args)
        except KeyboardInterrupt:
            return cli_output.EXIT_INTERRUPTED
        except cli_output.NoInputError as exc:
            return cli_output.emit_error(exc, args=args)
        except Exception as exc:
            import httpx

            from video_studio.client import ClientError
            from video_studio.fish_agent import FishAgentError
            from video_studio.youtube import PublishError

            if isinstance(exc, ClientError | PublishError | FishAgentError | httpx.HTTPError | TimeoutError):
                return cli_output.emit_error(exc, args=args)
            raise
    finally:
        cli_output.reset_context()


def aividio_main(argv: list[str] | None = None) -> int:
    """Run the canonical command through the same parser, client, and execution paths."""
    return main(argv, prog="vidmation" if Path(sys.argv[0]).stem == "vidmation" else "aividio")


if __name__ == "__main__":
    raise SystemExit(main())
