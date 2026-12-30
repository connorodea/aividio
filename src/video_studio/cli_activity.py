"""Live agent activity using public action events, with no invented completion percentage."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.text import Text


class AgentActivity:
    """One transient terminal status below the durable action and assistant messages."""

    def __init__(self, console: Console, *, enabled: bool = True) -> None:
        self.enabled = enabled and console.is_terminal and not console.is_dumb_terminal
        self.label = "Reading request"
        self.completed = 0
        self.active: dict[str, str] = {}
        self.finished: set[str] = set()
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("{task.description}", markup=False),
            TextColumn("{task.fields[actions]}", style="dim"),
            TimeElapsedColumn(),
            console=console,
            transient=True,
            disable=not self.enabled,
        )
        self.task = self.progress.add_task(Text(self.label), total=None, actions="0 actions complete")

    def __enter__(self) -> AgentActivity:
        self.progress.start()
        return self

    def __exit__(self, *exc) -> None:
        self.progress.stop()

    def update(self, label: str) -> None:
        # Event labels remain literal text, never Rich markup or terminal escape sequences.
        self.label = " ".join(Text.from_ansi(str(label)).plain.split())[:120]
        count = f"{self.completed} action{'s' if self.completed != 1 else ''} complete"
        self.progress.update(self.task, description=self.label, actions=count)

    def started(self, action_id: str, label: str) -> None:
        self.active[action_id] = label
        self.update(f"Running {label}")

    def finished_action(self, action_id: str) -> None:
        if action_id not in self.finished:
            self.finished.add(action_id)
            self.completed += 1
        self.active.pop(action_id, None)
        self.update(f"Running {next(iter(self.active.values()))}" if self.active else "Choosing the next action")

    @contextmanager
    def pause(self) -> Iterator[None]:
        self.progress.stop()
        try:
            yield
        finally:
            self.progress.start()
