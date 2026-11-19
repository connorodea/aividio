"""Main Typer application — entry point for the ``aividio`` CLI."""

from __future__ import annotations

import typer

from aividio.cli.agent import agent_app
from aividio.cli.audio import audio_app
from aividio.cli.batch import batch_app
from aividio.cli.browser import browser_app
from aividio.cli.channel import channel_app
from aividio.cli.content import content_app
from aividio.cli.effects import effects_app
from aividio.cli.flywheel import flywheel_app
from aividio.cli.generate import generate_app
from aividio.cli.job import job_app
from aividio.cli.production import production_app
from aividio.cli.server import server_app
from aividio.cli.youtube import youtube_app

app = typer.Typer(
    name="aividio",
    help="AI-powered faceless YouTube video automation platform.",
    no_args_is_help=False,
    invoke_without_command=True,
    rich_markup_mode="rich",
)

# Register sub-command groups — icons help scanability
app.add_typer(generate_app, name="generate", help="[bold bright_green]▶[/] Generate videos, scripts, voiceovers, thumbnails, blog→video.")
app.add_typer(youtube_app, name="youtube", help="[bold red]▶[/] YouTube: setup OAuth, upload, schedule, list, update.")
app.add_typer(flywheel_app, name="flywheel", help="[bold bright_cyan]▶[/] Content flywheel: repurpose for IG, TikTok, FB, X.")
app.add_typer(channel_app, name="channel", help="[bold yellow]▶[/] Manage channel profiles and YouTube connections.")
app.add_typer(job_app, name="job", help="[bold blue]▶[/] View and manage pipeline jobs.")
app.add_typer(batch_app, name="batch", help="[bold magenta]▶[/] Batch video generation from topics, CSV, or RSS.")
app.add_typer(content_app, name="content", help="[bold bright_green]▶[/] Content planning, calendars, trending topics, series.")
app.add_typer(effects_app, name="effects", help="[bold bright_cyan]▶[/] Post-production: zoom, silence removal, B-roll, clips.")
app.add_typer(audio_app, name="audio", help="[bold yellow]▶[/] Audio-first video generation from audio files.")
app.add_typer(agent_app, name="agent", help="[bold magenta]▶[/] AI agent: Claude orchestrates end-to-end creation.")
app.add_typer(browser_app, name="browser", help="[bold magenta]▶[/] Jev browser agent: one goal, Jev picks the click/type.")
app.add_typer(server_app, name="serve", help="[bold blue]▶[/] Start the web server and dashboard.")
app.add_typer(
    production_app,
    name="production",
    help="[bold bright_green]▶[/] FilmFusion reference analysis and canonical production pipeline.",
)

# Register top-level worker command
from aividio.cli.server import worker as _worker_cmd  # noqa: E402

app.command("worker", help="Start the background job worker.")(_worker_cmd)

# Register interactive shell command
from aividio.cli.shell import shell_command  # noqa: E402

app.command("shell", help="Enter the interactive shell (menu-driven, no inline flags).")(shell_command)


@app.callback(invoke_without_command=True)
def _main_callback(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", "-V", help="Show version and exit."),
) -> None:
    """[bold bright_green]AIVidio[/] — AI-powered faceless video automation."""
    if version:
        from aividio.cli.theme import LOGO, TAGLINE, VERSION, console

        console.print(f"aividio [bold bright_green]{VERSION}[/bold bright_green]")
        raise typer.Exit()

    if ctx.invoked_subcommand is None:
        from aividio.cli.shell import detect_prog_name, run_shell, should_enter_shell

        if should_enter_shell():
            run_shell(app, prog_name=detect_prog_name())
            return

        from aividio.cli.theme import LOGO, TAGLINE, VERSION, console

        console.print(LOGO)
        console.print(f"  {TAGLINE}   [dim]v{VERSION}[/dim]")
        console.print()
        console.print("  Run [bold bright_green]aividio --help[/bold bright_green] to see all commands.")
        console.print("  Run [bold bright_green]filmfusion production --help[/bold bright_green] for the canonical production workflow.")
        console.print("  Run [bold bright_green]aividio shell[/bold bright_green] for the interactive shell.")
        console.print()


if __name__ == "__main__":
    app()
