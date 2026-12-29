"""poster CLI — `python -m poster ...`"""

from __future__ import annotations

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def login(account: str = typer.Option(...)) -> None:
    """Interactive IG login. Persists sessions/<account>.json."""
    typer.echo(f"[stub] login account={account}")
    # TODO: load proxy_session_id from accounts.yml, build instagrapi Client,
    # set_proxy(scrape_do), client.login(USERNAME, PASSWORD), dump session.


@app.command()
def run(account: str = typer.Option(...)) -> None:
    """Foreground posting loop for one account."""
    typer.echo(f"[stub] run account={account}")


@app.command()
def post(
    account: str = typer.Option(...),
    candidate_id: int = typer.Option(...),
) -> None:
    """Post a single candidate right now."""
    typer.echo(f"[stub] post account={account} candidate_id={candidate_id}")


@app.command()
def pause(account: str = typer.Option(...)) -> None:
    typer.echo(f"[stub] pause account={account}")


@app.command()
def resume(account: str = typer.Option(...)) -> None:
    typer.echo(f"[stub] resume account={account}")


@app.command(name="pause-all")
def pause_all() -> None:
    typer.echo("[stub] pause all")


@app.command(name="resume-all")
def resume_all() -> None:
    typer.echo("[stub] resume all")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
