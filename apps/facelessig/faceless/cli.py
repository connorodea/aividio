"""facelessig CLI — entry point installed as `faceless`."""

from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from . import generate, quotes, setup_fonts, styles, templates
from .quotes import Quote

console = Console()

STYLE_CHOICES = [*styles.names(), "all"]


@click.group()
@click.version_option(package_name="facelessig")
def cli() -> None:
    """Generate Instagram-ready quote images across multiple AI visual styles."""


@cli.group()
def styles_cmd() -> None:
    """Inspect available visual styles."""


cli.add_command(styles_cmd, name="styles")


@styles_cmd.command("list")
def styles_list() -> None:
    table = Table(title="Style packs")
    table.add_column("name", style="bold cyan")
    table.add_column("description")
    table.add_column("suggested templates", style="dim")
    for name in styles.names():
        pack = styles.get(name)
        table.add_row(pack.name, pack.description, ", ".join(pack.suggested_templates) or "—")
    console.print(table)


@cli.group(name="templates")
def templates_cmd() -> None:
    """Inspect available text templates."""


@templates_cmd.command("list")
def templates_list() -> None:
    table = Table(title="Text templates")
    table.add_column("name", style="bold cyan")
    table.add_column("description")
    for name in templates.names():
        tpl = templates.get(name)
        table.add_row(tpl.name, tpl.description)
    console.print(table)


@cli.command("quotes")
@click.option("--niche", required=True, help="e.g. stoicism, fitness, money, dating")
@click.option("--count", default=30, show_default=True, help="How many quotes to generate")
@click.option("--tone", default=None, help="Optional tone notes")
@click.option(
    "--out",
    "out_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("quotes.json"),
    show_default=True,
)
def quotes_cmd(niche: str, count: int, tone: str | None, out_path: Path) -> None:
    """Generate a niche-specific quote bank using Claude."""
    console.print(f"[cyan]Generating {count} quotes for niche '{niche}'…[/cyan]")
    items = quotes.generate(niche=niche, count=count, tone=tone)
    quotes.save(items, out_path)
    console.print(f"[green]Saved {len(items)} quotes → {out_path}[/green]")


@cli.command("gen")
@click.option(
    "--style",
    "style_name",
    required=True,
    type=click.Choice(STYLE_CHOICES, case_sensitive=False),
    help="Style pack — pass 'all' to fan across every pack.",
)
@click.option(
    "--template",
    "template_name",
    default="editorial",
    show_default=True,
    type=click.Choice(templates.names(), case_sensitive=False),
)
@click.option(
    "--kicker",
    default=None,
    help="Small-caps label above the headline (e.g. 'STOICISM'). Defaults to --niche if not 'general'.",
)
@click.option(
    "--handle",
    default=None,
    envvar="FACELESSIG_HANDLE",
    help=(
        "IG handle/watermark, e.g. '@stoic.dispatch'. Rendered bottom-center as a "
        "semi-transparent watermark. Falls back to $FACELESSIG_HANDLE so you can set "
        "it once per shell."
    ),
)
@click.option(
    "--quotes",
    "quotes_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to quotes.json (mutually exclusive with --quote)",
)
@click.option(
    "--quote", "single_quote", help="Single literal quote (mutually exclusive with --quotes)"
)
@click.option("--subtitle", help="Optional subtitle when using --quote")
@click.option("--niche", default="general", show_default=True, help="Used in run-id naming")
@click.option(
    "--aspect",
    default="4:5",
    show_default=True,
    type=click.Choice(["4:5", "1:1", "9:16"]),
)
@click.option("--count", default=None, type=int, help="Cap how many quotes from --quotes are used")
@click.option(
    "--seed",
    default=None,
    type=int,
    help="Seed for reproducible local dry runs; not sent to OpenAI images",
)
@click.option(
    "--variations",
    default=1,
    show_default=True,
    type=click.IntRange(1, 8),
    help="How many seed-variations to render per quote.",
)
@click.option(
    "--scene",
    "scene_override",
    default=None,
    help="Pin a specific scene description instead of inferring from quote keywords.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Skip OpenAI; render text on a solid color background. Useful for layout iteration.",
)
@click.option(
    "--quality",
    default="medium",
    show_default=True,
    type=click.Choice(["low", "medium", "high"]),
    help="gpt-image-1 quality tier (cost: low≈$0.011, medium≈$0.042, high≈$0.167 per 1024x1536).",
)
def gen_cmd(
    style_name: str,
    template_name: str,
    kicker: str | None,
    handle: str | None,
    quotes_path: Path | None,
    single_quote: str | None,
    subtitle: str | None,
    niche: str,
    aspect: str,
    count: int | None,
    seed: int | None,
    variations: int,
    scene_override: str | None,
    dry_run: bool,
    quality: str,
) -> None:
    """Generate images by combining a style pack, a text template, and quotes."""
    if quotes_path and single_quote:
        raise click.UsageError("Pass either --quotes or --quote, not both.")
    if not quotes_path and not single_quote:
        raise click.UsageError("Must pass either --quotes <path> or --quote <text>.")

    if single_quote:
        quote_list = [Quote(headline=single_quote, subtitle=subtitle)]
    else:
        quote_list = quotes.load(quotes_path)
        if count is not None:
            quote_list = quote_list[:count]

    if style_name == "all":
        target_styles = styles.names()
    else:
        target_styles = [style_name]

    total_images = len(quote_list) * variations * len(target_styles)
    console.print(
        f"[cyan]Generating {total_images} image(s) — "
        f"styles={','.join(target_styles)} template={template_name} "
        f"aspect={aspect} variations={variations}{' (dry-run)' if dry_run else ''}[/cyan]"
    )

    try:
        results = generate.run_multi_style(
            style_names=target_styles,
            template_name=template_name,
            quotes=quote_list,
            aspect=aspect,
            niche=niche,
            seed=seed,
            variations=variations,
            scene_override=scene_override,
            dry_run=dry_run,
            quality=quality,
            kicker=kicker,
            handle=handle,
        )
    except Exception as exc:  # noqa: BLE001 — top-level CLI handler
        console.print(f"[red]Generation failed:[/red] {exc}")
        sys.exit(1)

    console.print(f"[green]Done.[/green] {len(results)} run dir(s):")
    for r in results:
        console.print(f"  • {r.run_dir}")


@cli.command("setup-fonts")
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Re-download even if fonts are already present.",
)
def setup_fonts_cmd(force: bool) -> None:
    """Download Inter font weights into ./fonts so typography renders consistently."""
    console.print("[cyan]Downloading Inter font weights…[/cyan]")
    downloaded = setup_fonts.install_inter(force=force)
    if not downloaded:
        console.print("[yellow]All fonts already present — pass --force to re-download.[/yellow]")
        return
    for name in downloaded:
        console.print(f"  ✓ {name}")
    console.print(f"[green]Done — installed {len(downloaded)} font(s).[/green]")


if __name__ == "__main__":
    cli()
