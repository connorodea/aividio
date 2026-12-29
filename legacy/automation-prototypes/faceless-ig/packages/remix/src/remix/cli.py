"""remix CLI — `python -m remix ...`"""

from __future__ import annotations

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def one(
    candidate_id: int = typer.Option(...),
    account: str = typer.Option(...),
) -> None:
    """Remix a single candidate for one account."""
    typer.echo(f"[stub] remix one candidate={candidate_id} account={account}")


@app.command()
def batch(
    niche: str = typer.Option(...),
    limit: int = typer.Option(10),
) -> None:
    """Remix the top-N unposted candidates for a niche."""
    typer.echo(f"[stub] remix batch niche={niche} limit={limit}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
