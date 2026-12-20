"""Browser automation commands — Jev Ultrafast browser agent (TypeSafe × Browser Harness)."""

from __future__ import annotations

import typer

from aividio.cli.theme import console, error, styled_table, success

browser_app = typer.Typer(
    no_args_is_help=True,
    help="[bold magenta]▶[/] Jev browser agent — one goal, Jev picks the click/type.",
)


@browser_app.command("run")
def browser_run(
    url: str = typer.Argument(..., help="Starting URL for the browser task."),
    goal: str = typer.Argument(..., help="Natural-language goal for the agent."),
    screenshots: bool = typer.Option(False, "--screenshots", help="Capture a screenshot per step."),
) -> None:
    """Run the Jev agent on a URL toward a goal, printing the decision trace."""
    from aividio.agent.browser import BrowserAgentError, run_browser_task

    try:
        steps = list(run_browser_task(url, goal, screenshots=screenshots))
    except BrowserAgentError as exc:
        console.print(f"[red]✗[/] {exc}")
        raise typer.Exit(1)

    table = styled_table("Browser agent trace")
    table.add_column("ms", justify="right")
    table.add_column("Status")
    table.add_column("Action")
    table.add_column("Choice")
    for step in steps:
        table.add_row(
            str(step.elapsed_ms),
            step.status,
            step.action or "—",
            step.choice or "—",
        )
    console.print(table)

    final = steps[-1].status if steps else "no-op"
    success(f"Agent finished: {final}")
