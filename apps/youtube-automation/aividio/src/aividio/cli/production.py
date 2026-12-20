"""Unified FilmFusion production commands.

This command group intentionally wraps the proven root-level production pipeline
instead of duplicating it.  It provides one stable CLI surface for reference
analysis, channel bootstrapping, single-channel runs, batch runs, and environment
validation.

Secrets are never written by this module.  They are read from environment
variables or the repository .env file, which is gitignored.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

import typer
import yaml
from dotenv import load_dotenv
from rich.table import Table

from aividio.cli.theme import console, error, header, info, success, warning

production_app = typer.Typer(no_args_is_help=True, help="FilmFusion production pipeline.")


def _workspace_root() -> Path:
    """Locate the monorepo root that contains pipeline.py and format_spec.py."""
    candidates: list[Path] = []

    env_root = os.getenv("AIVIDIO_WORKSPACE_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser().resolve())

    candidates.append(Path.cwd().resolve())

    # /repo/aividio/src/aividio/cli/production.py -> /repo
    try:
        candidates.append(Path(__file__).resolve().parents[4])
    except IndexError:
        pass

    seen: set[Path] = set()
    for candidate in candidates:
        for probe in (candidate, *candidate.parents):
            if probe in seen:
                continue
            seen.add(probe)
            if (probe / "pipeline.py").is_file() and (probe / "format_spec.py").is_file():
                return probe

    raise RuntimeError(
        "Could not locate the YoutubeAutomation workspace. "
        "Run from the repo or set AIVIDIO_WORKSPACE_ROOT=/path/to/YoutubeAutomation."
    )


def _normalized_env(root: Path) -> dict[str, str]:
    """Load .env and normalize AIVIDIO_* names for the legacy production scripts."""
    load_dotenv(root / ".env", override=False)
    load_dotenv(root / "aividio" / ".env", override=False)

    env = dict(os.environ)
    aliases = {
        "ANTHROPIC_API_KEY": "AIVIDIO_ANTHROPIC_API_KEY",
        "OPENAI_API_KEY": "AIVIDIO_OPENAI_API_KEY",
        "DEEPGRAM_API_KEY": "AIVIDIO_DEEPGRAM_API_KEY",
        "ELEVENLABS_API_KEY": "AIVIDIO_ELEVENLABS_API_KEY",
        "FIREWORKS_API_KEY": "AIVIDIO_FIREWORKS_API_KEY",
        "PEXELS_API_KEY": "AIVIDIO_PEXELS_API_KEY",
        "PIXABAY_API_KEY": "AIVIDIO_PIXABAY_API_KEY",
    }
    for legacy_name, aividio_name in aliases.items():
        if not env.get(legacy_name) and env.get(aividio_name):
            env[legacy_name] = env[aividio_name]

    return env


def _workspace_python(root: Path) -> str:
    """Prefer the workspace's own venv Python so the root production scripts
    (pipeline.py, format_spec.py, ...) run with their full dependency set even
    when the CLI itself is installed as a standalone tool (e.g. `uv tool`)."""
    venv_python = root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable


def _run(root: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = [_workspace_python(root), *args]
    console.print(f"[dim]$ {' '.join(cmd)}[/dim]")
    return subprocess.run(
        cmd,
        cwd=root,
        env=_normalized_env(root),
        text=True,
        check=check,
    )


def _extract_video_id(url: str) -> str:
    patterns = (
        r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})",
        r"^([A-Za-z0-9_-]{11})$",
    )
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    raise typer.BadParameter("Could not extract an 11-character YouTube video ID.")


@production_app.command("doctor")
def doctor() -> None:
    """Validate the local production environment without exposing secret values."""
    try:
        root = _workspace_root()
    except RuntimeError as exc:
        error(str(exc))
        raise typer.Exit(1)

    env = _normalized_env(root)

    console.print(header("FilmFusion Production Doctor", str(root)))
    console.print()

    table = Table(show_header=True, header_style="bold")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Notes")

    checks: list[tuple[str, bool, str]] = [
        ("Python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0]),
        ("ffmpeg", shutil.which("ffmpeg") is not None, shutil.which("ffmpeg") or "not found"),
        ("ffprobe", shutil.which("ffprobe") is not None, shutil.which("ffprobe") or "not found"),
        ("yt-dlp", shutil.which("yt-dlp") is not None, shutil.which("yt-dlp") or "not found"),
    ]

    for script in (
        "pipeline.py",
        "format_spec.py",
        "video2pdf.py",
        "script_gen.py",
        "voice_gen.py",
        "captions_gen.py",
        "video_assemble.py",
        "thumbnail_gen.py",
        "publish.py",
    ):
        path = root / script
        checks.append((script, path.is_file(), str(path.relative_to(root)) if path.exists() else "missing"))

    for name, present, notes in checks:
        table.add_row(name, "[green]OK[/green]" if present else "[red]MISSING[/red]", notes)

    console.print(table)
    console.print()

    secrets = Table(show_header=True, header_style="bold")
    secrets.add_column("Credential")
    secrets.add_column("Status")
    secrets.add_column("Used for")
    for key, purpose in (
        ("ANTHROPIC_API_KEY", "script generation (Claude)"),
        ("FIREWORKS_API_KEY", "script generation (DeepSeek V4.1 Flash via Fireworks)"),
        ("DEEPGRAM_API_KEY", "Aura narration + word-level captions"),
        ("PEXELS_API_KEY", "stock B-roll"),
        ("ELEVENLABS_API_KEY", "optional narration provider"),
        ("PIXABAY_API_KEY", "optional music/media"),
    ):
        present = bool(env.get(key))
        secrets.add_row(key, "[green]SET[/green]" if present else "[yellow]NOT SET[/yellow]", purpose)

    console.print(secrets)

    hard_failures = [name for name, ok, _ in checks if not ok and name in {"ffmpeg", "ffprobe", "pipeline.py"}]
    if hard_failures:
        warning("Core production requirements are missing: " + ", ".join(hard_failures))
        raise typer.Exit(1)

    success("Core production environment is ready.")


@production_app.command("analyze")
def analyze(
    url: str = typer.Argument(..., help="Reference YouTube URL or video ID."),
    storyboard: bool = typer.Option(True, "--storyboard/--no-storyboard", help="Also generate the PDF storyboard."),
    scene_threshold: float = typer.Option(0.10, "--scene", min=0.01, max=1.0),
    frame_interval: int = typer.Option(8, "--every", min=1, help="Storyboard sampling interval in seconds."),
) -> None:
    """Reverse-engineer a reference video into a format spec and optional storyboard."""
    root = _workspace_root()
    video_id = _extract_video_id(url)
    canonical = f"https://www.youtube.com/watch?v={video_id}"

    console.print(header("Analyze Reference", canonical))
    _run(root, ["format_spec.py", canonical, "--scene", str(scene_threshold)])

    if storyboard:
        _run(
            root,
            [
                "video2pdf.py",
                canonical,
                "--every",
                str(frame_interval),
                "--scene",
                str(scene_threshold),
            ],
        )

    success(f"Reference spec ready: specs/{video_id}.json")
    if storyboard:
        info("Storyboard PDF was generated under out/.")


@production_app.command("bootstrap")
def bootstrap(
    reference_url: str = typer.Argument(..., help="Reference YouTube URL or video ID."),
    slug: str = typer.Option(..., "--slug", help="Channel slug, e.g. 'history-lab'."),
    name: str = typer.Option(..., "--name", help="Human-readable channel name."),
    niche: str = typer.Option("documentary", "--niche", help="Primary topic/niche."),
    duration_minutes: int = typer.Option(20, "--duration", min=3, max=180),
    voice_id: str = typer.Option("aura-2-orion-en", "--voice", help="Deepgram Aura voice ID."),
    analyze_reference: bool = typer.Option(True, "--analyze/--no-analyze"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing channel config."),
) -> None:
    """Create a channel config tied to a reference video, then analyze the reference."""
    root = _workspace_root()
    video_id = _extract_video_id(reference_url)
    canonical = f"https://www.youtube.com/watch?v={video_id}"

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", slug):
        raise typer.BadParameter("--slug must be lowercase kebab-case, 3-64 characters.")

    channel_dir = root / "channels" / slug
    config_path = channel_dir / "config.yml"
    if config_path.exists() and not force:
        raise typer.BadParameter(f"{config_path} already exists. Use --force to replace it.")

    channel_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "reference_video_url": canonical,
        "channel": {
            "slug": slug,
            "name": name,
            "niche": niche,
            "language": "en-US",
            "status": "prototype",
        },
        "format_spec_ref": f"specs/{video_id}.json",
        "content": {
            "target_duration_min": duration_minutes,
            "posting_cadence": "2x/week",
            "topic_themes": [niche],
            "forbidden_topics": [],
        },
        "narration": {
            "voice_provider": "deepgram",
            "voice_id": voice_id,
            "wpm_target": 145,
            "pause_after_paragraph_ms": 650,
            "pause_after_sentence_ms": 225,
        },
        "visuals": {
            "style": "slow_ken_burns",
            "avg_scene_length_s": 10,
            "palette_hex": ["#101014", "#1a1a22", "#2b2b36", "#525260", "#d8d8dc"],
            "broll_sources": ["pexels"],
            "broll_query_seeds": [niche],
            "music_bed": {
                "mood": "cinematic",
                "bpm_range": [55, 85],
                "license": "cc0_or_owned",
            },
        },
        "branding": {
            "intro_card_ms": 0,
            "end_card_ms": 6000,
            "end_card_text": f"Subscribe to {name}.",
            "channel_logo_path": f"assets/{slug}/logo.png",
        },
        "publishing": {
            "youtube_account_alias": slug,
            "privacy": "private",
            "category_id": 22,
            "default_tags": [niche],
        },
        "guardrails": {
            "human_review_required": True,
            "max_videos_per_day": 1,
            "duplicate_topic_block_days": 30,
        },
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
    success(f"Created {config_path.relative_to(root)}")

    if analyze_reference:
        _run(root, ["format_spec.py", canonical])
        success(f"Created specs/{video_id}.json")

    info(
        f'Next: filmfusion production run {config_path.relative_to(root)} '
        '--topic "your first topic" --caption-source stt'
    )


@production_app.command("run")
def run_pipeline(
    config: Path = typer.Argument(..., help="Path to channels/<slug>/config.yml"),
    topic: Optional[str] = typer.Option(None, "--topic", "-t"),
    niche_research: bool = typer.Option(False, "--niche-research"),
    caption_source: str = typer.Option("stt", "--caption-source", help="stt, segment, or whisperx"),
    provider: Optional[str] = typer.Option(
        None, "--provider", help="Text LLM provider for script_gen: claude, openrouter, or fireworks."
    ),
    dummy_broll: bool = typer.Option(False, "--dummy-broll"),
    publish: bool = typer.Option(False, "--publish", help="Opt-in YouTube upload."),
    privacy: Optional[str] = typer.Option(None, "--privacy", help="private, unlisted, or public"),
) -> None:
    """Run the complete script -> voice -> captions -> video -> thumbnail pipeline."""
    if caption_source not in {"stt", "segment", "whisperx"}:
        raise typer.BadParameter("--caption-source must be 'stt', 'segment', or 'whisperx'.")
    if privacy and privacy not in {"private", "unlisted", "public"}:
        raise typer.BadParameter("--privacy must be private, unlisted, or public.")
    if provider and provider not in {"claude", "openrouter", "fireworks"}:
        raise typer.BadParameter("--provider must be claude, openrouter, or fireworks.")

    root = _workspace_root()
    config_path = config if config.is_absolute() else root / config
    if not config_path.is_file():
        raise typer.BadParameter(f"Config not found: {config_path}")

    args = ["pipeline.py", str(config_path), "--caption-source", caption_source]
    if topic:
        args += ["--topic", topic]
    if niche_research:
        args.append("--niche-research")
    if provider:
        args += ["--provider", provider]
    if dummy_broll:
        args.append("--dummy-broll")
    if publish:
        args.append("--publish")
    if privacy:
        args += ["--privacy", privacy]

    _run(root, args)
    success("Production run complete.")


@production_app.command("batch")
def batch(
    channels_dir: Path = typer.Option(Path("channels"), "--channels-dir"),
    status: str = typer.Option("active", "--status", help="Channel status to run; use 'all' for every config."),
    caption_source: str = typer.Option("stt", "--caption-source"),
    publish: bool = typer.Option(False, "--publish"),
    continue_on_error: bool = typer.Option(True, "--continue-on-error/--fail-fast"),
) -> None:
    """Run the pipeline across channel configs in deterministic slug order."""
    root = _workspace_root()
    base = channels_dir if channels_dir.is_absolute() else root / channels_dir
    configs = sorted(base.glob("*/config.yml"))
    if not configs:
        raise typer.BadParameter(f"No channel configs found under {base}")

    selected: list[Path] = []
    for cfg in configs:
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        channel_status = str((data.get("channel") or {}).get("status", "prototype"))
        if status == "all" or channel_status == status:
            selected.append(cfg)

    if not selected:
        warning(f"No channels matched status={status!r}.")
        raise typer.Exit()

    console.print(header("Batch Production", f"{len(selected)} channel(s)"))
    failures: list[str] = []

    for cfg in selected:
        info(f"Running {cfg.parent.name}")
        args = ["pipeline.py", str(cfg), "--niche-research", "--caption-source", caption_source]
        if publish:
            args.append("--publish")
        result = _run(root, args, check=False)
        if result.returncode != 0:
            failures.append(cfg.parent.name)
            if not continue_on_error:
                break

    if failures:
        warning("Failed channels: " + ", ".join(failures))
        raise typer.Exit(1)

    success(f"Completed {len(selected)} channel(s).")
