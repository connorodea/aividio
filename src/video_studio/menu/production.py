"""Local episode planning and the OpenRouter receipts written by the production CLI."""

from __future__ import annotations

import asyncio
import math
import sys
from pathlib import Path

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Button, Input, Label, Static, TabbedContent, TabPane

from video_studio.production.costs import collect, money
from video_studio.production.openrouter import DEFAULT_MODEL

ROLE_NAMES = {
    "research": "Video research",
    "keywords": "Keyword research",
    "script": "Scriptwriting",
    "storyboard": "Storyboard",
    "image_prompts": "Image prompts",
}


def receipt_view(folder: Path):
    data = collect([folder])
    total = data["openrouter_cost_usd"]
    if total is None:
        cost = Text(f"Known charges  {money(data['known_subtotal_usd'])}  ·  Receipt pending", style="bold yellow")
    else:
        cost = Text(f"Agent charges  {money(total)}", style="bold green")
    table = Table(box=None, padding=(0, 1), header_style="bold cyan")
    for header in ("Agent", "Input", "Output", "USD"):
        table.add_column(header, justify="left" if header == "Agent" else "right")
    for row in data["calls"]:
        role = Text(ROLE_NAMES.get(row["stage"], row["stage"]))
        if row["status"] == "metered":
            usage = row["usage"]
            table.add_row(
                role, f"{usage['prompt_tokens']:,}", f"{usage['completion_tokens']:,}", money(usage["cost_usd"])
            )
        else:
            table.add_row(role, "—", "—", Text(row["status"], style="yellow"))
    return Group(Text(data["episode"], style="bold"), cost, table)


class ProductionView(VerticalScroll):
    def compose(self) -> ComposeResult:
        yield Label("Episode agents", classes="title")
        yield Label("Episode output folder")
        yield Input(placeholder="runs/my-episode", id="episode-folder")
        with TabbedContent():
            with TabPane("Costs", id="production-costs"):
                yield Button("Open cost report", variant="success", id="open-receipt")
                yield Static("", id="receipt-output", markup=False)
            with TabPane("Plan", id="production-plan"):
                yield Label("Episode brief (JSON)")
                yield Input(placeholder="brief.json", id="episode-brief")
                yield Label("Research observations (JSON)")
                yield Input(placeholder="observations.json", id="episode-observations")
                yield Label("OpenRouter model")
                yield Input(value=DEFAULT_MODEL, id="episode-model")
                yield Label("Stop new calls at this spend (USD)")
                yield Input(value="0.10", type="number", id="episode-limit")
                yield Button("Run OpenRouter agents", variant="primary", id="episode-run")
                yield Static("", id="episode-status", markup=False)

    def folder(self):
        text = self.query_one("#episode-folder", Input).value.strip()
        if not text:
            raise ValueError("Enter the episode output folder.")
        return Path(text).expanduser().absolute()

    def load(self, force=False):
        if force and self.query_one("#episode-folder", Input).value.strip():
            self.open_receipt()

    @on(Button.Pressed, "#open-receipt")
    @on(Input.Submitted, "#episode-folder")
    @work(exclusive=True, group="episode-receipt")
    async def open_receipt(self):
        output = self.query_one_optional("#receipt-output", Static)
        if output is None or self.query_one_optional("#episode-folder", Input) is None:
            return
        try:
            result = await asyncio.to_thread(receipt_view, self.folder())
        except FileNotFoundError:
            result = Text("No agent-costs.json in this folder.", style="yellow")
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            result = Text(f"Cannot open cost report. {exc}", style="yellow")
        if output.is_attached:
            output.update(result)

    @on(Button.Pressed, "#episode-run")
    def plan(self):
        status = self.query_one("#episode-status", Static)
        try:
            folder = self.folder()
            sources = []
            for field in ("brief", "observations"):
                value = self.query_one(f"#episode-{field}", Input).value.strip()
                path = Path(value).expanduser().absolute()
                if not value or not path.is_file():
                    raise ValueError(f"Select a file for {field}.")
                sources.append(str(path))
            model = self.query_one("#episode-model", Input).value.strip()
            if not model:
                raise ValueError("Enter the OpenRouter model.")
            limit = self.query_one("#episode-limit", Input).value.strip()
            if not limit or not math.isfinite(float(limit)) or float(limit) <= 0:
                raise ValueError("Enter a positive spending threshold in USD.")
        except (ValueError, OSError) as exc:
            status.update(Text(str(exc), style="yellow"))
            return
        self.query_one("#episode-run", Button).disabled = True
        status.update(Text("Planning…", style="bold cyan"))
        self.run_plan([*sources, str(folder), "--provider", "openrouter", "--model", model, "--max-usd", limit])

    @work(group="episode-plan")
    async def run_plan(self, args):
        status = self.query_one_optional("#episode-status", Static)
        button = self.query_one_optional("#episode-run", Button)
        if status is None or button is None:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "video_studio.cli",
                "production",
                "plan",
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await proc.communicate()
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.terminate()
                    await proc.wait()
                raise
            if not status.is_attached:
                return
            if proc.returncode:
                status.update(Text(err.decode(errors="replace").strip() or "Planning failed.", style="yellow"))
            else:
                status.update(Text("Plan saved. Open Costs to see the agent charges.", style="bold green"))
            self.open_receipt()
        except OSError as exc:
            if status.is_attached:
                status.update(Text(f"Cannot start planning. {exc}", style="yellow"))
        finally:
            if button.is_attached:
                button.disabled = False
