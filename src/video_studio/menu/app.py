"""The interactive Video Studio terminal app (`video-studio` with no arguments, or `video-studio menu`)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import ContentSwitcher, Footer, OptionList, Static
from textual.widgets.option_list import Option

from video_studio import __version__
from video_studio.client import Client, ClientConfig, ClientError
from video_studio.menu.logic import describe_error

NAV_GROUPS = (
    ("Studio", (("dashboard", "Home", "1"), ("library", "Library", "3"))),
    (
        "Production",
        (
            ("production", "Episode agents", "0"),
            ("create", "Create video", "2"),
            ("batches", "Batches", "4"),
            ("templates", "Templates", "7"),
        ),
    ),
    ("Insights", (("analytics", "Analytics", "6"), ("experiments", "A/B experiments", "5"))),
    ("Settings", (("account", "Account & settings", "8"), ("doctor", "Doctor", "9"))),
)
SECTIONS = [section for _, group in NAV_GROUPS for section in group]
NAV_LABEL_WIDTH = max(len(label) for _, label, _ in SECTIONS)


def navigation_options():
    for name, group in NAV_GROUPS:
        yield Option(Text(name, style="bold"), disabled=True)
        for sid, label, key in group:
            yield Option(Text.assemble(f"  {label:<{NAV_LABEL_WIDTH}}  ", (key, "dim")), id=sid)


class ApiFailed(Exception):
    """An API call failed; the user has already been told why."""


class StatusHeader(Static):
    """Keep the product and API state visible as the terminal narrows."""

    _status: tuple[str | None, str | None, str, float | None] | None = None

    def show(self, url: str | None, plan: str | None, api: str, latency_ms: float | None) -> None:
        self._status = (url, plan, api, latency_ms)
        self._render_status()

    def on_resize(self) -> None:
        self._render_status()

    def _render_status(self) -> None:
        if self._status is None:
            return
        url, plan, api, latency_ms = self._status
        width = self.content_size.width
        status = "logged out" if url is None else f"API ● {api}"
        separator = "  ·  " if width >= 44 else " · "
        line = Text(no_wrap=True, overflow="ellipsis")
        for label in ("Video Studio", "Studio"):
            if not width or len(label) + len(separator) + len(status) <= width:
                line.append(label, style="bold")
                line.append(separator, style="dim")
                break
        if url is None:
            line.append("logged out", style="yellow")
            if width >= 44:
                line.append(f"  ·  v{__version__}", style="dim")
        else:
            color = {"ok": "green", "degraded": "yellow", "unknown": "dim"}.get(api, "red")
            line.append("API ", style="dim")
            line.append(f"● {api}", style=color)
            if latency_ms is not None and width >= 38:
                line.append(f"  ·  {latency_ms:.0f} ms", style="dim")
            if width >= 62:
                line.append("  ·  plan ", style="dim")
                line.append(plan or "-")
            if width >= 82:
                line.append("  ·  server ", style="dim")
                line.append(url)
                version = f"  ·  v{__version__}"
                if line.cell_len + len(version) <= width:
                    line.append(version, style="dim")
        self.update(line)


class StudioApp(App):
    """Full-screen Video Studio client. Every action goes through `video_studio.client.Client`."""

    TITLE = "Video Studio"
    CSS_PATH = "studio.tcss"
    HORIZONTAL_BREAKPOINTS = [(0, "-compact"), (84, "-wide")]
    BINDINGS = [
        Binding("f2", "menu", "Menu"),
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("n", "section('create')", "New video"),
        *[Binding(key, f"section('{sid}')", label, show=False) for sid, label, key in SECTIONS],
        Binding("question_mark", "help", "Help"),
        Binding("escape", "focus_nav", "Menu", show=False),
    ]

    def __init__(
        self,
        client: Client | None = None,
        *,
        client_factory: Callable[[ClientConfig], Client] = Client,
        download_dir: Path | None = None,
        poll_interval: float = 0.5,
        auto_connect: bool = True,
    ) -> None:
        super().__init__()
        self.client_factory = client_factory
        self.download_dir = download_dir or Path(os.environ.get("VS_DOWNLOAD_DIR", "videos"))
        self.poll_interval = poll_interval
        self.account_info: dict | None = None
        self.api_status = "unknown"
        self.latency_ms: float | None = None
        self.downloaded: dict[str, dict[str, Path]] = {}
        self.client = client
        self.login_error: str | None = None
        if client is None and auto_connect:
            try:
                self.client = client_factory(ClientConfig.load())
            except ClientError as exc:
                self.login_error = str(exc)

    # ------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        from video_studio.menu.views import VIEW_CLASSES

        yield StatusHeader(id="status-header")
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                yield OptionList(*navigation_options(), id="nav")
            with ContentSwitcher(initial="dashboard", id="views"):
                for sid, _, _ in SECTIONS:
                    yield VIEW_CLASSES[sid](id=sid)
        yield Footer(compact=True)

    def on_mount(self) -> None:
        self.update_header()
        self.set_interval(20, self.refresh_status)
        self.refresh_status()
        if self.client is None:
            self.action_section("account")
            self.notify(
                (self.login_error or "Log in on the Account screen.") + " Press 0 for episode agents.",
                title="Not logged in",
                severity="warning",
                timeout=8,
            )

    # ------------------------------------------------------------ API plumbing

    async def call(self, fn: Callable, *args, quiet: bool = False, **kwargs):
        """Run a blocking client call off the UI thread; on failure tell the user and raise ApiFailed."""
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:
            message = describe_error(exc)
            if not quiet:
                self.notify(message, title="Request failed", severity="error", timeout=8)
            if isinstance(exc, ClientError) and exc.status == 401 and getattr(fn, "__self__", None) is self.client:
                self.api_status = "unauthorized"
                self.update_header()
            raise ApiFailed(message) from exc

    def require_client(self) -> Client:
        if self.client is None:
            self.notify("Log in first: Account & settings (8).", severity="warning")
            raise ApiFailed("not logged in")
        return self.client

    def set_client(self, client: Client | None) -> None:
        if self.client is not client:
            self.client = client
            create = self.query_one("#create")
            create.clear_catalog()
            current = self.query_one("#views", ContentSwitcher).current
            if client is not None and current == "create":
                create.load()
            if current == "library":
                self.query_one("#library").load(force=True)
        self.account_info = None
        self.api_status = "unknown" if client else "logged out"
        self.update_header()
        if client is not None:
            self.refresh_status()

    def update_header(self) -> None:
        url = self.client.cfg.url if self.client else None
        plan = (self.account_info or {}).get("plan")
        self.query_one(StatusHeader).show(url, plan, self.api_status if self.client else "logged out", self.latency_ms)
        if self.query_one("#views", ContentSwitcher).current == "account":
            self.query_one("#account").show_current()

    @work(exclusive=True, group="status")
    async def refresh_status(self) -> None:
        client = self.client
        if client is None:
            self.update_header()
            return
        try:
            _, elapsed, _ = await self.call(client.probe, quiet=True)
            ready = await self.call(client.ready, quiet=True)
            if self.client is not client:
                return
            self.latency_ms = elapsed * 1000
            self.api_status = "ok" if ready.get("status") == "ok" else "degraded"
        except ApiFailed:
            if self.client is not client:
                return
            self.api_status = "down"
        else:
            try:
                account_info = await self.call(client.account, quiet=True)
            except ApiFailed as exc:
                if self.client is not client:
                    return
                # A server older than /v1/account answers 404: the API is fine, only the plan is unknown.
                if "(401)" in str(exc):
                    self.api_status = "unauthorized"
            else:
                if self.client is not client:
                    return
                self.account_info = account_info
        self.update_header()

    # ------------------------------------------------------------ navigation

    def action_section(self, section: str) -> None:
        self.query_one("#views", ContentSwitcher).current = section
        nav = self.query_one("#nav", OptionList)
        nav.highlighted = nav.get_option_index(section)
        self.screen.remove_class("nav-open")
        if self.screen.has_class("-compact"):
            self.query_one(f"#{section}").focus()
        view = self.query_one(f"#{section}")
        if hasattr(view, "load"):
            view.load()

    @on(OptionList.OptionSelected, "#nav")
    def _nav(self, event: OptionList.OptionSelected) -> None:
        sid = event.option.id
        if sid is not None:
            self.action_section(sid)

    def action_menu(self) -> None:
        if self.screen.has_class("-compact") and self.screen.has_class("nav-open"):
            self.action_section(self.query_one("#views", ContentSwitcher).current)
        else:
            self.action_focus_nav()

    def action_focus_nav(self) -> None:
        self.screen.add_class("nav-open")
        self.query_one("#nav", OptionList).focus()

    def action_refresh(self) -> None:
        self.refresh_status()
        current = self.query_one("#views", ContentSwitcher).current
        view = self.query_one(f"#{current}")
        if hasattr(view, "load"):
            view.load(force=True)

    def action_help(self) -> None:
        from video_studio.menu.screens import HelpScreen

        self.push_screen(HelpScreen())

    def open_job(self, job_id: str) -> None:
        from video_studio.menu.screens import JobScreen

        self.push_screen(JobScreen(job_id))


def run(no_color: bool = False) -> int:
    if no_color:
        os.environ["NO_COLOR"] = "1"
    StudioApp().run()
    return 0
