"""warm CLI — `python -m warm ...`"""

from __future__ import annotations

import typer

from warm.routines import ROUTINES

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def provision(account: str = typer.Option(...)) -> None:
    """Create the Chrome profile dir for an account."""
    from pathlib import Path
    profile = Path("~/.faceless-ig/chrome-profiles").expanduser() / account
    profile.mkdir(parents=True, exist_ok=True)
    typer.echo(f"[ok] profile dir ready: {profile}")


@app.command()
def run(
    account: str = typer.Option(...),
    day: int = typer.Option(..., min=1, max=7),
    headless: bool = typer.Option(False, help="Override the day's default headedness"),
) -> None:
    """Run one day's warming routine for an account."""
    routine = ROUTINES[day]
    headless = headless or routine.headless_ok
    typer.echo(f"[stub] warm account={account} day={day} headless={headless}")
    typer.echo(f"        plan: scroll={routine.scroll_feed_seconds}s "
               f"likes={routine.likes} follows={routine.follows} "
               f"story_views={routine.story_views} comments={routine.comments}")


@app.command()
def graduate(account: str = typer.Option(...)) -> None:
    """Mark account warmed → ready for poster/."""
    typer.echo(f"[stub] graduate account={account}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
