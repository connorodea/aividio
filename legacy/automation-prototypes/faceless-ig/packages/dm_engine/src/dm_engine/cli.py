"""dm_engine CLI — `python -m dm_engine ...`"""

from __future__ import annotations

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def run(account: str = typer.Option(...)) -> None:
    """Foreground comment-listener loop."""
    typer.echo(f"[stub] dm_engine run account={account}")


@app.command()
def replay(post_shortcode: str = typer.Option(...)) -> None:
    """Re-process all comments on a specific post (for testing)."""
    typer.echo(f"[stub] dm_engine replay shortcode={post_shortcode}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
