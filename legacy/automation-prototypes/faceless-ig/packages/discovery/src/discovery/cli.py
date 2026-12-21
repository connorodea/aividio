"""discovery CLI — `python -m discovery ...`"""

from __future__ import annotations

import typer
import structlog

from discovery.client import IGScraperClient

app = typer.Typer(no_args_is_help=True, add_completion=False)
log = structlog.get_logger()


@app.command()
def scan(
    niche: str = typer.Option(..., help="Niche key from config/niches.yml"),
    limit: int = typer.Option(20, help="Max candidates per source account"),
) -> None:
    """Pull recent posts from a niche's source accounts and stage them as candidates."""
    typer.echo(f"[stub] scan niche={niche} limit={limit}")
    # TODO:
    # 1. Load config/niches.yml
    # 2. For each source_account: client.user_posts(...)
    # 3. Score each post (views, engagement, recency)
    # 4. Insert into candidates table (DB writes via SQLAlchemy)


@app.command()
def rank(
    niche: str = typer.Option(...),
    top: int = typer.Option(20),
) -> None:
    """Print top-N candidates from queue for a niche."""
    typer.echo(f"[stub] rank niche={niche} top={top}")


@app.command()
def smoke(username: str = typer.Argument("instagram")) -> None:
    """Hit ig-scraper-api once to verify connectivity."""
    c = IGScraperClient()
    data = c.user(username)
    typer.echo(data)


def main() -> None:  # python -m discovery
    app()


if __name__ == "__main__":
    main()
