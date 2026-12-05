"""The sections shown in the main area of the app. Each has `load(force=False)` to fetch its data."""

from __future__ import annotations

import asyncio

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Input,
    Label,
    OptionList,
    ProgressBar,
    Select,
    Sparkline,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

from video_studio.client import ClientConfig
from video_studio.menu.app import ApiFailed
from video_studio.menu.logic import (
    EXAMPLE_TOPICS,
    LOCAL_URL,
    PRODUCTION_URL,
    TERMINAL,
    bar,
    bar_chart,
    column_chart,
    filter_jobs,
    mask_key,
    quota_line,
    run_doctor,
    sparkline,
    status_chip,
)
from video_studio.menu.production import ProductionView

STATUSES = ["all", "queued", "running", "succeeded", "failed", "cancelled"]


def _duration(job: dict) -> str:
    result = job.get("result") or {}
    return f"{result['duration_ms'] / 1000:.1f}s" if result.get("duration_ms") else ""


class View(VerticalScroll):
    """Base for a section: loads once when first shown, again on `r`."""

    loaded = False
    reload_on_show = False

    def load(self, force: bool = False) -> None:
        if force or self.reload_on_show or not self.loaded:
            self.loaded = True
            self.fetch()

    def fetch(self) -> None:  # pragma: no cover - every view overrides it
        pass


# ---------------------------------------------------------------- 1. dashboard


class DashboardView(View):
    reload_on_show = True

    def compose(self) -> ComposeResult:
        yield Label("Home", classes="title")
        with Horizontal(classes="row"):
            yield Static("loading…", id="dash-health", classes="card")
            yield Static("loading…", id="dash-quota", classes="card")
        yield Label("Jobs per day (last 14 days)", classes="subtitle")
        yield Sparkline([0], id="dash-spark")
        yield Static("", id="dash-spark-label", classes="dim")
        yield Label("Recent jobs — Enter opens a job", classes="subtitle")
        yield DataTable(id="dash-jobs", cursor_type="row", zebra_stripes=True, cursor_foreground_priority="renderable")

    def on_mount(self) -> None:
        t = self.query_one("#dash-jobs", DataTable)
        t.add_columns("id", "status", "progress", "template", "topic", "created")
        self.load()

    @work(exclusive=True, group="dashboard")
    async def fetch(self) -> None:
        app = self.app
        try:
            client = app.require_client()
        except ApiFailed:
            self.query_one("#dash-health", Static).update(Text("Not logged in. Open Account (8).", style="yellow"))
            self.query_one("#dash-quota", Static).update("")
            return
        try:
            health = await app.call(client.health)
            ready = await app.call(client.ready)
        except ApiFailed as exc:
            if app.client is not client:
                return
            self.query_one("#dash-health", Static).update(Text(f"API unreachable\n{exc}", style="red"))
            return
        if app.client is not client:
            return
        t = Table.grid(padding=(0, 2))
        t.add_column(style="bold")
        t.add_column()
        for name in ("status", "database", "redis", "storage"):
            value = ready.get(name, "?")
            t.add_row(name, Text(f"● {value}", style="green" if value == "ok" else "red"))
        t.add_row("version", health.get("version", "?"))
        t.add_row("server", client.cfg.url)
        self.query_one("#dash-health", Static).update(Group(Text("Server health", style="bold underline"), t))
        try:
            acct = await app.call(client.account, quiet=True)
        except ApiFailed as exc:
            if app.client is not client:
                return
            self.query_one("#dash-quota", Static).update(
                Group(Text("Quota", style="bold underline"), Text(f"unavailable: {exc}", style="yellow"))
            )
        else:
            if app.client is not client:
                return
            app.account_info = acct
            app.update_header()
            limits, usage = acct["limits"], acct["usage"]
            self.query_one("#dash-quota", Static).update(
                Group(
                    Text(f"Quota — {acct['name']} ({acct['plan']} plan)", style="bold underline"),
                    quota_line(
                        "render seconds", usage["render_seconds_used"], limits["monthly_render_seconds"], "s", 18
                    ),
                    quota_line("running jobs", usage["jobs_running"], limits["max_concurrent_jobs"], "", 18),
                    Text(
                        f"period {usage['period_start']} → {usage['period_end']}  ·  max video "
                        f"{limits['max_video_seconds']}s",
                        style="dim",
                    ),
                )
            )
        try:
            jobs = await app.call(client.jobs, limit=8)
            stats = await app.call(client.analytics, 14)
        except ApiFailed:
            return
        if app.client is not client:
            return
        counts = [d["created"] for d in stats["daily"]]
        self.query_one("#dash-spark", Sparkline).data = counts
        self.query_one("#dash-spark-label", Static).update(
            f"{sum(counts)} jobs in 14 days · max {max(counts, default=0)}/day · {sparkline(counts)}"
        )
        table = self.query_one("#dash-jobs", DataTable)
        table.clear()
        for j in jobs:
            table.add_row(
                j["id"][:8],
                status_chip(j["status"]),
                f"{float(j['progress'] or 0):.0%}",
                j["template"],
                j["topic"][:48],
                j["created_at"][:16].replace("T", " "),
                key=j["id"],
            )

    @on(DataTable.RowSelected, "#dash-jobs")
    def _open(self, event: DataTable.RowSelected) -> None:
        self.app.open_job(event.row_key.value)


# ---------------------------------------------------------------- 2. create


class CreateView(View):
    def compose(self) -> ComposeResult:
        yield Label("Create video", classes="title")
        yield Input(placeholder="Topic, e.g. How tides are created by the moon", id="topic")
        yield Label("Example topics (click or Enter to use)", classes="subtitle")
        yield OptionList(*[Option(t, id=f"ex{i}") for i, t in enumerate(EXAMPLE_TOPICS)], id="examples")
        yield Label("Template", classes="subtitle")
        yield OptionList(Option("loading templates…", id="_loading", disabled=True), id="template-list")
        yield Static("", id="template-detail", classes="dim")
        from video_studio.templates import transition_catalog

        with Horizontal(classes="look"):
            yield Select(
                [(t["name"], t["id"]) for t in transition_catalog()],
                value="auto",
                allow_blank=False,
                prompt="Transition",
                id="transition",
            )
            yield Checkbox("Film effects (grade, texture, music)", value=True, id="effects")
        yield Label("Voice and speed", classes="subtitle")
        with Horizontal(classes="buttons"):
            yield Select([], prompt="Server default voice", allow_blank=True, id="voice")
            yield Input(placeholder="speed 0.7-1.3 (blank = template pace)", id="speed", max_length=4)
            yield Button("▶ Preview voice", id="preview-voice", disabled=True)
        yield Static("", id="voice-detail", classes="dim")
        yield Label("Captions and visuals", classes="subtitle")
        with Horizontal(classes="buttons"):
            yield Select([], prompt="Template captions", allow_blank=True, id="caption-style")
            yield Select([], prompt="Default font", allow_blank=True, id="caption-font", disabled=True)
            yield Select([], prompt="Server default visuals", allow_blank=True, id="visuals")
        yield Static("", id="caption-detail", classes="dim")
        yield Static("", id="visuals-detail", classes="dim")
        with Horizontal(id="create-actions"):  # docked: the form is taller than most terminals
            yield Button("Render video  ⏎", id="submit", variant="success")

    def look(self) -> dict:
        """Create-job options that differ from the defaults (template transition, effects on)."""
        transition = self.query_one("#transition", Select).value
        effects = self.query_one("#effects", Checkbox).value
        out: dict = {}
        if transition not in ("auto", Select.BLANK):
            out["transition"] = transition
        if not effects:
            out["effects"] = False
        return out

    def on_mount(self) -> None:
        self.templates: list[dict] = []
        self.voices: list[dict] = []
        self.recommended: str | None = None
        self.selected_template = "bold"
        self.load()

    def selected_caption(self) -> dict:
        """caption_style/caption_font for create_job: only what was picked (captions stay on either way)."""
        style = self.query_one("#caption-style", Select).value
        font = self.query_one("#caption-font", Select).value
        out = {"caption_style": style if isinstance(style, str) else None}
        out["caption_font"] = font if isinstance(font, str) and out["caption_style"] else None
        return {k: v for k, v in out.items() if v is not None}

    def _show_captions(self, styles, fonts) -> None:
        self.caption_styles = styles
        self.query_one("#caption-style", Select).set_options(
            (f"{s['name']}  ·  {s['animation']} · {s['position']}", s["id"]) for s in self.caption_styles
        )
        font_select = self.query_one("#caption-font", Select)
        font_select.set_options((f"{f['name']}  ({f['format']})", f["id"]) for f in fonts)
        font_select.disabled = not fonts
        self.query_one("#caption-detail", Static).update(
            "Burned-in captions are always on. Pick a style to change their look."
        )

    @on(Select.Changed, "#caption-style")
    def _caption_style(self) -> None:
        style = self.query_one("#caption-style", Select).value
        spec = next((s for s in getattr(self, "caption_styles", []) if s["id"] == style), None)
        self.query_one("#caption-detail", Static).update(
            spec["description"] if spec else "Burned-in captions are always on. Pick a style to change their look."
        )

    def selected_visuals(self) -> str | None:
        """ "ai" | "stock" for create_job, or None for the server default."""
        value = self.query_one("#visuals", Select).value
        return value if isinstance(value, str) else None

    def _show_visuals(self, visuals) -> None:
        self.visuals = visuals
        default = self.visuals.get("default")
        self.query_one("#visuals", Select).set_options(
            (f"{o['name']}{' (default)' if o['id'] == default else ''}  ·  {o['cost_note']}", o["id"])
            for o in self.visuals.get("options", [])
            if o["available"]
        )
        self._visuals_detail()

    def _visuals_detail(self) -> None:
        info = getattr(self, "visuals", None) or {"default": None, "options": []}
        wanted = self.selected_visuals() or info.get("default")
        spec = next((o for o in info.get("options", []) if o["id"] == wanted), None)
        self.query_one("#visuals-detail", Static).update(
            f"{spec['name']}: {spec['cost_note']}" if spec else "Visuals: the server's default."
        )

    @on(Select.Changed, "#visuals")
    def _visuals_changed(self) -> None:
        self._visuals_detail()

    def selected_voice(self) -> str | None:
        value = self.query_one("#voice", Select).value
        return value if isinstance(value, str) else None

    def chosen_speed(self) -> float | None:
        """The typed speed, or None when blank. Raises ValueError with a user-facing message when invalid."""
        text = self.query_one("#speed", Input).value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            raise ValueError("Speed must be a number such as 1.2.") from None
        if not 0.7 <= value <= 1.3:
            raise ValueError("Speed must be between 0.7 and 1.3.")
        return value

    def _show_voices(self, voices) -> None:
        self.voices = voices
        select = self.query_one("#voice", Select)
        select.set_options(
            (f"{v['name']}  ·  {v['language_name']} · {v['gender']}  ({v['id']})", v["id"]) for v in self.voices
        )
        select.disabled = not self.voices
        self.query_one("#voice-detail", Static).update(
            f"{len(self.voices)} voices installed. Pick one, then ▶ to hear it."
            if self.voices
            else "This server narrates with its default voice (no Kokoro voices installed)."
        )

    @on(Select.Changed, "#voice")
    def _voice(self) -> None:
        self.query_one("#preview-voice", Button).disabled = self.selected_voice() is None

    @on(Button.Pressed, "#preview-voice")
    def _preview(self) -> None:
        self.preview_voice()

    @work(exclusive=True, group="voice-preview")
    async def preview_voice(self) -> None:
        voice = self.selected_voice()
        if voice is None:
            return
        app = self.app
        self.query_one("#voice-detail", Static).update(f"Rendering a preview of {voice}…")
        try:
            dest = app.download_dir / "voice-previews" / f"{voice}.wav"
            path = await app.call(app.require_client().voice_preview, voice, dest)
        except ApiFailed:
            self.query_one("#voice-detail", Static).update(f"No preview for {voice}.")
            return
        from video_studio.menu.screens import open_in_player

        problem = open_in_player(path)
        self.query_one("#voice-detail", Static).update(problem or f"Playing {voice} — saved at {path}")

    def clear_catalog(self) -> None:
        """Drop the previous account's choices before the form can submit for a new account."""
        self.loaded = False
        self.templates, self.voices, self.caption_styles = [], [], []
        self.visuals, self.recommended, self.selected_template = {}, None, "bold"
        self.query_one("#template-list", OptionList).clear_options()
        for selector in ("#voice", "#visuals", "#caption-style", "#caption-font"):
            self.query_one(selector, Select).set_options([])
        self.query_one("#caption-font", Select).disabled = True
        self.query_one("#voice", Select).disabled = True
        self.query_one("#preview-voice", Button).disabled = True
        for selector in ("#template-detail", "#voice-detail", "#visuals-detail", "#caption-detail"):
            self.query_one(selector, Static).update("")

    @work(exclusive=True, group="create")
    async def fetch(self) -> None:
        app = self.app
        try:
            client = app.require_client()
            templates = await app.call(client.templates)
        except ApiFailed:
            return
        if app.client is not client:
            return

        async def optional(fetch, fallback):
            if app.client is not client:
                return fallback
            try:
                return await app.call(fetch, quiet=True)
            except ApiFailed:
                return fallback

        voices = await optional(client.voices, [])
        styles = await optional(client.caption_styles, [])
        fonts = await optional(client.caption_fonts, [])
        visuals = await optional(client.visuals, {})
        rec = await optional(client.recommendation, {})
        if app.client is not client or self.query_one_optional("#template-list", OptionList) is None:
            return
        self.templates = templates
        self._show_voices(voices)
        self._show_captions(styles, fonts)
        self._show_visuals(visuals)
        self.recommended = rec.get("template")
        self.rec_confidence = rec.get("confidence", "none")
        lst = self.query_one("#template-list", OptionList)
        lst.clear_options()
        for tpl in self.templates:
            star = "★ " if tpl["id"] == self.recommended else "  "
            style = tpl.get("caption_style", {})
            line = Text.assemble(
                (star, "bold yellow"), (f"{tpl['name']:<10}", "bold"), "  ", (tpl["description"][:60], "dim")
            )
            if tpl["id"] == self.recommended:
                line.append(f"  recommended ({self.rec_confidence})", style="yellow")
            line.append(f"\n     captions {style.get('font_size', '?')}px  ", style="dim")
            line.append(
                "Aa",
                style=f"bold {style.get('text_color', '#FFFFFF')[:7]} on {(style.get('box_color') or '#000000')[:7]}",
            )
            lst.add_option(Option(line, id=tpl["id"]))
        lst.add_option(
            Option(
                Text.assemble(("  auto", "bold"), "      use the recommended template at creation", style="dim"),
                id="auto",
            )
        )
        pick = self.recommended if self.recommended in {t["id"] for t in self.templates} else "bold"
        idx = lst.get_option_index(pick) if pick in {t["id"] for t in self.templates} else 0
        lst.highlighted = idx
        self.selected_template = lst.get_option_at_index(idx).id
        self._describe()

    def _describe(self) -> None:
        tpl = next((t for t in self.templates if t["id"] == self.selected_template), None)
        text = f"Selected: {self.selected_template}" + (f" — {tpl['description']}" if tpl else "")
        self.query_one("#template-detail", Static).update(text)

    @on(OptionList.OptionHighlighted, "#template-list")
    def _template(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id and event.option.id != "_loading":
            self.selected_template = event.option.id
            self._describe()

    @on(OptionList.OptionSelected, "#examples")
    def _example(self, event: OptionList.OptionSelected) -> None:
        self.query_one("#topic", Input).value = str(event.option.prompt)
        self.query_one("#topic", Input).focus()

    @on(Input.Submitted, "#topic")
    @on(Button.Pressed, "#submit")
    def _submit(self) -> None:
        self.submit()

    @work(exclusive=True, group="create-submit")
    async def submit(self) -> None:
        topic = self.query_one("#topic", Input).value.strip()
        if len(topic) < 3:
            self.app.notify("Type a topic of at least 3 characters.", severity="warning")
            return
        try:
            speed = self.chosen_speed()
        except ValueError as exc:
            self.app.notify(str(exc), severity="warning")
            return
        try:
            client = self.app.require_client()
            job = await self.app.call(
                client.create_job,
                topic,
                None,
                self.selected_template,
                voice=self.selected_voice(),
                speed=speed,
                **self.look(),
                **self.selected_caption(),
                **({"visuals": v} if (v := self.selected_visuals()) else {}),
            )
        except ApiFailed:
            return
        self.app.notify(f"Job {job['id'][:8]} queued with template {job['template']}.", title="Created")
        self.query_one("#topic", Input).value = ""
        self.app.open_job(job["id"])


# ---------------------------------------------------------------- 3. library


class LibraryView(View):
    reload_on_show = True

    PAGE_SIZE = 50
    COLUMNS = ("id", "status", "progress", "template", "topic", "created", "duration")
    COMPACT_COLUMNS = ("topic", "status")
    COLUMN_WIDTHS = {"id": 8, "status": 11, "progress": 8, "template": 13, "created": 16, "duration": 8}

    def compose(self) -> ComposeResult:
        yield Label("Library", classes="title")
        with Horizontal(id="lib-controls", classes="row"):
            yield Input(placeholder="Filter jobs", id="lib-filter")
            yield Select(
                [("All statuses", "all"), *((status.capitalize(), status) for status in STATUSES[1:])],
                value="all",
                allow_blank=False,
                id="lib-status",
            )
        yield Static("", id="lib-summary", classes="dim")
        yield Static("", id="lib-state")
        yield Button("Load older", id="lib-more", disabled=True)
        yield DataTable(id="lib-table", cursor_type="row", zebra_stripes=True, cursor_foreground_priority="renderable")

    def on_mount(self) -> None:
        self.jobs: list[dict] = []
        self.sort, self.descending = "created", True
        self._columns: tuple[str, ...] = ()
        self._topic_width = 0
        self._client = None
        self._loading = False
        self._has_older = False
        self._error = ""
        self._signed_out = self.app.client is None
        self._update_layout()
        self.load()

    def on_resize(self) -> None:
        if self._columns:
            self._update_layout()

    def _update_layout(self) -> None:
        # Reserve space for the Library scroll bar before the table adds its own.
        width = self.content_size.width - self.styles.scrollbar_size_vertical
        compact = width < 86
        self.set_class(compact, "library-compact")
        self.set_class(width < 35, "library-stacked")
        columns = self.COMPACT_COLUMNS if compact else self.COLUMNS
        # Reserve the fixed columns, cell padding and the possible vertical scrollbar.
        reserved = sum(self.COLUMN_WIDTHS.get(key, 0) + 2 for key in columns) + 2
        topic_width = min(50, max(5, width - reserved))
        if columns == self._columns and topic_width == self._topic_width:
            return
        self._columns, self._topic_width = columns, topic_width
        table = self.query_one("#lib-table", DataTable)
        table.clear(columns=True)
        for key in columns:
            table.add_column(
                key.capitalize() if key != "id" else "ID",
                key=key,
                width=topic_width if key == "topic" else self.COLUMN_WIDTHS[key],
            )
        self.render_rows()

    @work(exclusive=True, group="library")
    async def fetch(self, more: bool = False) -> None:
        app = self.app
        client = app.client
        if client is not self._client:
            self.jobs = []
            self._has_older = False
            more = False
        self._client = client
        self._error = ""
        self._signed_out = client is None
        self._loading = client is not None
        self.render_rows()
        if client is None:
            return

        before = self.jobs[-1]["created_at"] if more and self.jobs else None
        try:
            page = await app.call(client.jobs, limit=self.PAGE_SIZE, before=before)
        except ApiFailed as exc:
            if app.client is not client:
                return
            if getattr(exc.__cause__, "status", None) == 401:
                self._signed_out = True
                self.jobs = []
                self._has_older = False
            else:
                self._error = (
                    "Could not load older jobs. Try again." if more else "Could not load jobs. Press r to retry."
                )
        else:
            if app.client is not client:
                return
            self.jobs = [*self.jobs, *page] if more else page
            self._has_older = len(page) == self.PAGE_SIZE
            if more and not page:
                app.notify("No older jobs.")
        self._loading = False
        self.render_rows()

    def render_rows(self) -> None:
        text = self.query_one("#lib-filter", Input).value
        status = self.query_one("#lib-status", Select).value
        rows = filter_jobs(self.jobs, text, status, self.sort, self.descending)
        table = self.query_one("#lib-table", DataTable)
        table.clear()
        for job in rows:
            cells = {
                "id": job["id"][:8],
                "status": status_chip(job["status"]),
                "progress": f"{float(job['progress'] or 0):.0%}",
                "template": job["template"],
                "topic": Text(job["topic"], overflow="ellipsis", no_wrap=True),
                "created": job["created_at"][:16].replace("T", " "),
                "duration": _duration(job),
            }
            table.add_row(*(cells[column] for column in self._columns), key=job["id"])
        table.display = bool(rows)
        table.show_cursor = bool(rows)
        self.query_one("#lib-controls", Horizontal).display = not self._signed_out

        summary = self.query_one("#lib-summary", Static)
        summary.display = bool(self.jobs)
        arrow = "↓" if self.descending else "↑"
        count = f"{len(rows)} of {len(self.jobs)}" if len(rows) != len(self.jobs) else str(len(rows))
        unit = "job" if len(self.jobs) == 1 else "jobs"
        summary.update(f"{count} {unit} · sorted by {self.sort} {arrow}")
        message = self._error
        if self._signed_out:
            message = "Sign in from Account (8) to view your jobs."
        elif not rows and not message:
            if self._loading:
                message = "Loading jobs…"
            elif self.jobs:
                message = "No jobs match these filters."
            else:
                message = "No jobs yet. Open Create (2) to start one."
        state = self.query_one("#lib-state", Static)
        state.update(message)
        state.display = bool(message)

        more = self.query_one("#lib-more", Button)
        more.display = self._has_older
        more.disabled = self._loading

    @on(Input.Changed, "#lib-filter")
    @on(Select.Changed, "#lib-status")
    def _filter(self) -> None:
        self.render_rows()

    @on(Button.Pressed, "#lib-more")
    def _more(self) -> None:
        if self._has_older and not self._loading:
            self.fetch(more=True)

    @on(DataTable.HeaderSelected, "#lib-table")
    def _sort(self, event: DataTable.HeaderSelected) -> None:
        key = event.column_key.value
        if key == "id":
            return
        self.descending = not self.descending if key == self.sort else True
        self.sort = key
        self.render_rows()

    @on(DataTable.RowSelected, "#lib-table")
    def _open(self, event: DataTable.RowSelected) -> None:
        self.app.open_job(event.row_key.value)


# ---------------------------------------------------------------- 4. batches


class BatchesView(View):
    def compose(self) -> ComposeResult:
        yield Label("Batches — one video per topic line", classes="title")
        with Horizontal(classes="row"):
            yield Input(placeholder="Batch name", id="batch-name")
            yield Input(
                placeholder="Template (bold, calm, vintage-film, vhs, cinematic, auto…)",
                value="bold",
                id="batch-template",
            )
        yield TextArea("", id="batch-topics")
        with Horizontal(classes="buttons"):
            yield Button("Create batch", id="batch-create", variant="success")
            yield Input(placeholder="…or open a batch id", id="batch-id")
        yield Static("", id="batch-summary")
        yield ProgressBar(total=1.0, show_eta=False, id="batch-progress")
        yield DataTable(
            id="batch-table", cursor_type="row", zebra_stripes=True, cursor_foreground_priority="renderable"
        )

    def on_mount(self) -> None:
        self.batch: dict | None = None
        self.timer = None
        self._polling = False
        self.query_one("#batch-table", DataTable).add_columns("#", "id", "status", "progress", "topic", "detail")
        self.query_one("#batch-topics", TextArea).text = "\n".join(
            ["How volcanoes form", "Why the sky is blue", "How bees make honey"]
        )

    def on_unmount(self) -> None:
        if self.timer is not None:
            self.timer.stop()
            self.timer = None

    def fetch(self) -> None:
        if self.batch:
            self.poll()

    @on(Button.Pressed, "#batch-create")
    def _create(self) -> None:
        self.create()

    @work(exclusive=True, group="batch-create")
    async def create(self) -> None:
        topics = [line.strip() for line in self.query_one("#batch-topics", TextArea).text.splitlines() if line.strip()]
        name = self.query_one("#batch-name", Input).value.strip() or "menu batch"
        template = self.query_one("#batch-template", Input).value.strip() or "bold"
        if not topics:
            self.app.notify("Add at least one topic, one per line.", severity="warning")
            return
        try:
            client = self.app.require_client()
            self.batch = await self.app.call(client.create_batch, name, topics, template)
        except ApiFailed:
            return
        self.app.notify(f"Batch {self.batch['id'][:8]} queued with {len(self.batch['jobs'])} jobs.", title="Created")
        self.show_batch()
        self.start_polling()

    @on(Input.Submitted, "#batch-id")
    def _open_batch(self, event: Input.Submitted) -> None:
        self.open_batch(event.value.strip())

    @work(exclusive=True, group="batch-open")
    async def open_batch(self, batch_id: str) -> None:
        try:
            client = self.app.require_client()
            self.batch = await self.app.call(client.batch, batch_id)
        except ApiFailed:
            return
        self.show_batch()
        self.start_polling()

    def start_polling(self) -> None:
        if self.timer is None:
            self.timer = self.set_interval(self.app.poll_interval, self._tick_poll)

    def _tick_poll(self) -> None:
        if not self._polling:
            self.poll()

    @work(exclusive=True, group="batch-poll")
    async def poll(self) -> None:
        if not self.batch or self._polling:
            return
        self._polling = True
        try:
            self.batch = await self.app.call(self.app.require_client().batch, self.batch["id"], quiet=True)
        except ApiFailed:
            return
        finally:
            self._polling = False
        if not self.is_attached:
            return
        self.show_batch()

    def show_batch(self) -> None:
        b = self.batch
        done = all(j["status"] in TERMINAL for j in b["jobs"])
        counts = "  ".join(f"{k} {v}" for k, v in sorted(b["counts"].items()) if v)
        self.query_one("#batch-summary", Static).update(
            Text.assemble(
                ("Batch ", "bold"),
                (b["id"][:8], "bold magenta"),
                f"  {b['name']}  ·  {b['template']}  ·  ",
                (f"{b['progress']:.0%}", "bold"),
                f"  ·  {counts}",
                ("  ✔ finished" if done else "  ⟳ running", "green" if done else "cyan"),
            )
        )
        self.query_one("#batch-progress", ProgressBar).update(progress=float(b["progress"]))
        t = self.query_one("#batch-table", DataTable)
        t.clear()
        for i, j in enumerate(b["jobs"], 1):
            t.add_row(
                str(i),
                j["id"][:8],
                status_chip(j["status"]),
                bar(float(j["progress"] or 0), 16, "cyan"),
                j["topic"][:40],
                (j.get("detail") or "")[:40],
                key=j["id"],
            )
        if done and self.timer is not None:
            self.timer.stop()
            self.timer = None

    @on(DataTable.RowSelected, "#batch-table")
    def _open(self, event: DataTable.RowSelected) -> None:
        self.app.open_job(event.row_key.value)


# ---------------------------------------------------------------- 5. experiments


class ExperimentsView(View):
    def compose(self) -> ComposeResult:
        yield Label("A/B experiments", classes="title")
        with Horizontal(classes="row"):
            yield Input(placeholder="Topic to test", id="exp-topic")
            yield Input(value="bold,minimal", placeholder="2-4 templates, comma-separated", id="exp-templates")
            yield Button("Create", id="exp-create", variant="success")
        with Horizontal(classes="row"):
            yield Input(placeholder="Open experiment id", id="exp-id")
        yield Label("Record an observation", classes="subtitle")
        with Horizontal(classes="row"):
            yield Select([(v, v) for v in "ABCD"], value="A", allow_blank=False, id="obs-variant")
            yield Input(placeholder="impressions", id="obs-impressions", type="integer")
            yield Input(placeholder="views", id="obs-views", type="integer")
            yield Input(placeholder="watch seconds", id="obs-watch", type="number")
            yield Input(placeholder="likes", id="obs-likes", type="integer")
            yield Button("Record", id="obs-record")
        yield Static("Create or open an experiment to see results.", id="exp-results")

    def on_mount(self) -> None:
        self.experiment: dict | None = None

    def fetch(self) -> None:
        if self.experiment:
            self.reload()

    @work(exclusive=True, group="exp")
    async def reload(self) -> None:
        try:
            self.experiment = await self.app.call(self.app.require_client().experiment, self.experiment["id"])
        except ApiFailed:
            return
        self.show()

    @on(Button.Pressed, "#exp-create")
    def _create(self) -> None:
        self.create()

    @work(exclusive=True, group="exp")
    async def create(self) -> None:
        topic = self.query_one("#exp-topic", Input).value.strip()
        templates = [t.strip() for t in self.query_one("#exp-templates", Input).value.split(",") if t.strip()]
        try:
            self.experiment = await self.app.call(self.app.require_client().create_experiment, topic, templates)
        except ApiFailed:
            return
        self.query_one("#exp-id", Input).value = self.experiment["id"]
        self.app.notify(f"Experiment {self.experiment['id'][:8]} created with {len(templates)} variants.")
        self.show()

    @on(Input.Submitted, "#exp-id")
    def _open_experiment(self, event: Input.Submitted) -> None:
        self.open_experiment(event.value.strip())

    @work(exclusive=True, group="exp")
    async def open_experiment(self, experiment_id: str) -> None:
        try:
            self.experiment = await self.app.call(self.app.require_client().experiment, experiment_id)
        except ApiFailed:
            return
        self.show()

    @on(Button.Pressed, "#obs-record")
    def _record(self) -> None:
        self.record()

    @work(exclusive=True, group="exp")
    async def record(self) -> None:
        if not self.experiment:
            self.app.notify("Create or open an experiment first.", severity="warning")
            return
        try:
            numbers = {
                "impressions": int(self.query_one("#obs-impressions", Input).value),
                "views": int(self.query_one("#obs-views", Input).value),
                "watch_seconds": float(self.query_one("#obs-watch", Input).value),
                "likes": int(self.query_one("#obs-likes", Input).value or 0),
            }
        except ValueError:
            self.app.notify("Fill impressions, views and watch seconds with numbers.", severity="warning")
            return
        variant = self.query_one("#obs-variant", Select).value
        try:
            self.experiment = await self.app.call(
                self.app.require_client().record_observation, self.experiment["id"], variant=variant, **numbers
            )
        except ApiFailed:
            return
        self.app.notify(f"Recorded variant {variant}.")
        self.show()

    def show(self) -> None:
        exp = self.experiment
        res = exp.get("results") or {}
        stats = res.get("variants") or {}
        t = Table(title=f"Experiment {exp['id'][:8]} — {exp['topic']}", title_justify="left", expand=True)
        for col in ("variant", "template", "job", "impressions", "views", "view rate", "avg watch"):
            t.add_column(col)
        top_rate = max((s.get("view_rate") or 0 for s in stats.values()), default=0) or 1
        rates = []
        for v in exp["variants"]:
            s = stats.get(v["key"], {})
            rate = s.get("view_rate")
            rates.append((f"{v['key']} {v['template']}", (rate or 0) * 100))
            t.add_row(
                Text(v["key"], style="bold yellow" if res.get("winner") == v["key"] else "bold"),
                v["template"],
                Text.assemble(v["job_id"][:8] + " ", status_chip(v["status"])),
                str(s.get("impressions", 0)),
                str(s.get("views", 0)),
                Text.assemble(bar((rate or 0) / top_rate, 10, "cyan"), f" {rate:.1%}" if rate is not None else " -"),
                "-" if s.get("avg_watch_s") is None else f"{s['avg_watch_s']:.1f}s",
            )
        winner = res.get("winner")
        verdict = Text.assemble(("Winner: ", "bold"), (winner or "none yet", "bold green" if winner else "yellow"))
        if res.get("p") is not None:
            verdict.append(f"   z = {res['z']:.2f}   p = {res['p']:.4f}", style="bold")
            verdict.append(
                "  (significant)" if res["p"] < 0.05 else "  (not significant)",
                style="green" if res["p"] < 0.05 else "dim",
            )
        if res.get("reason"):
            verdict.append(f"\n{res['reason']}", style="dim")
        self.query_one("#exp-results", Static).update(
            Group(
                t,
                Text(""),
                Text("View rate by variant (%)", style="bold underline"),
                bar_chart(rates, 30, "{:.1f}%"),
                verdict,
            )
        )


# ---------------------------------------------------------------- 6. analytics


class AnalyticsView(View):
    reload_on_show = True

    def compose(self) -> ComposeResult:
        yield Label("Analytics", classes="title")
        yield Select([("7 days", 7), ("30 days", 30), ("90 days", 90)], value=30, allow_blank=False, id="an-days")
        yield Static("loading…", id="an-kpis")
        with Horizontal(classes="row"):
            yield Static("", id="an-templates", classes="card")
            yield Static("", id="an-daily", classes="card")

    @on(Select.Changed, "#an-days")
    def _days(self) -> None:
        if self.loaded:
            self.fetch()

    @work(exclusive=True, group="analytics")
    async def fetch(self) -> None:
        days = self.query_one("#an-days", Select).value
        try:
            s = await self.app.call(self.app.require_client().analytics, days)
        except ApiFailed:
            return
        rate = "n/a" if s["success_rate"] is None else f"{s['success_rate']:.0%}"
        kpis = Table.grid(padding=(0, 3))
        cells = [
            ("jobs", s["jobs_total"]),
            ("success", rate),
            ("rendered", f"{s['rendered_seconds']:.0f}s"),
            ("median", f"{s['median_turnaround_s'] or '-'}s"),
            ("p95", f"{s['p95_turnaround_s'] or '-'}s"),
            ("retries", s["retries"]),
            ("edits", s["edits"]),
            ("batch jobs", s["batch_jobs"]),
        ]
        for _ in cells:
            kpis.add_column(justify="center")
        kpis.add_row(*[Text(str(v), style="bold cyan") for _, v in cells])
        kpis.add_row(*[Text(k, style="dim") for k, _ in cells])
        self.query_one("#an-kpis", Static).update(kpis)
        by = sorted(s["by_template"].items(), key=lambda kv: -kv[1]["jobs"])
        self.query_one("#an-templates", Static).update(
            Group(
                Text("Jobs by template", style="bold underline"),
                bar_chart([(k, v["jobs"]) for k, v in by], 24),
                Text("Rendered seconds by template", style="bold underline"),
                bar_chart([(k, v["rendered_seconds"]) for k, v in by], 24, "{:.0f}s"),
            )
        )
        daily = s["daily"]
        counts = [d["created"] for d in daily]
        ok = sum(d["succeeded"] for d in daily)
        failed = sum(d["failed"] for d in daily)
        labels = (daily[0]["date"][5:], daily[-1]["date"][5:]) if daily else None
        self.query_one("#an-daily", Static).update(
            Group(
                Text(f"Jobs per day — max {max(counts, default=0)}", style="bold underline"),
                column_chart(counts[-60:], 8, labels),
                Text.assemble(("succeeded ", "dim"), (str(ok), "green"), ("   failed ", "dim"), (str(failed), "red")),
            )
        )


# ---------------------------------------------------------------- 7. templates


class TemplatesView(View):
    def compose(self) -> ComposeResult:
        yield Label("Templates gallery", classes="title")
        yield Static("loading…", id="tpl-gallery")

    @work(exclusive=True, group="templates")
    async def fetch(self) -> None:
        try:
            client = self.app.require_client()
            templates = await self.app.call(client.templates)
        except ApiFailed:
            return
        try:
            recommended = (await self.app.call(client.recommendation, quiet=True)).get("template")
        except ApiFailed:
            recommended = None
        grid = Table.grid(padding=(1, 2))
        grid.add_column()
        grid.add_column()
        cards = []
        for tpl in templates:
            st = tpl.get("caption_style", {})
            fg, box = st.get("text_color", "#FFFFFF")[:7], (st.get("box_color") or "#000000")[:7]
            card = Table(
                title=Text.assemble(("★ " if tpl["id"] == recommended else "", "yellow"), (tpl["name"], "bold")),
                show_header=False,
                width=46,
                border_style="yellow" if tpl["id"] == recommended else "magenta",
                title_justify="left",
            )
            card.add_column()
            card.add_row(Text(tpl["description"], style="italic"))
            card.add_row(Text.assemble(("  The quick brown fox  ", f"bold {fg} on {box}")))
            card.add_row(
                Text(
                    f"id {tpl['id']} · font {st.get('font_size', '?')}px · stroke "
                    f"{st.get('stroke_width', '?')} · y {st.get('y_ratio', '?')}",
                    style="dim",
                )
            )
            if tpl["id"] == recommended:
                card.add_row(Text("recommended for your account", style="yellow"))
            cards.append(card)
        for i in range(0, len(cards), 2):
            grid.add_row(*cards[i : i + 2])
        if gallery := self.query_one_optional("#tpl-gallery", Static):
            gallery.update(grid)


# ---------------------------------------------------------------- 8. account


class AccountView(View):
    reload_on_show = True
    _url_initialized = False

    def compose(self) -> ComposeResult:
        yield Label("Account & settings", classes="title")
        yield Static("", id="acct-current", classes="card")
        yield Label("Server URL", classes="subtitle")
        yield Input(id="acct-url")
        with Horizontal(classes="buttons"):
            yield Button("Local", id="acct-local")
            yield Button("Production", id="acct-prod")
        yield Label("API key (leave empty to keep the saved key)", classes="subtitle")
        yield Input(password=True, placeholder="vs_…", id="acct-key")
        with Horizontal(classes="buttons"):
            yield Button("Save & test", id="acct-save", variant="success")
            yield Button("Log out", id="acct-logout", variant="error")

    def fetch(self) -> None:
        self.show()

    def show(self) -> None:
        self.show_current()
        url = self.query_one("#acct-url", Input)
        if not self._url_initialized:
            self._url_initialized = True
            if not url.value:
                cfg = self.app.client.cfg if self.app.client else None
                url.value = cfg.url if cfg else LOCAL_URL

    def show_current(self) -> None:
        from video_studio.client import CONFIG_PATH

        app = self.app
        cfg = app.client.cfg if app.client else None
        acct = app.account_info or {}
        t = Table.grid(padding=(0, 2))
        t.add_column(style="bold")
        t.add_column()
        t.add_row("server", cfg.url if cfg else Text("not logged in", style="yellow"))
        t.add_row("API key", mask_key(cfg.api_key if cfg else None))
        t.add_row("account", acct.get("name", "-"))
        t.add_row("plan", Text(acct.get("plan", "-"), style="bold cyan"))
        t.add_row("config file", str(CONFIG_PATH))
        self.query_one("#acct-current", Static).update(t)

    @on(Button.Pressed, "#acct-local")
    def _local(self) -> None:
        self.query_one("#acct-url", Input).value = LOCAL_URL

    @on(Button.Pressed, "#acct-prod")
    def _prod(self) -> None:
        self.query_one("#acct-url", Input).value = PRODUCTION_URL

    @on(Button.Pressed, "#acct-save")
    def _save(self) -> None:
        self.save()

    @work(exclusive=True, group="account")
    async def save(self) -> None:
        app = self.app
        url = self.query_one("#acct-url", Input).value.strip().rstrip("/")
        key = self.query_one("#acct-key", Input).value.strip() or (app.client.cfg.api_key if app.client else "")
        if not url.startswith(("http://", "https://")) or not key:
            app.notify("Enter an http(s) server URL and an API key.", severity="warning")
            return
        cfg = ClientConfig(url, key)
        try:
            client = app.client_factory(cfg)
            await app.call(client.health)
            await app.call(client.jobs, limit=1)  # proves the key on every server version, like `login`
            path = await asyncio.to_thread(cfg.save)
        except ApiFailed:
            return
        except OSError as exc:
            app.notify(f"Could not save the config: {exc}", severity="error")
            return
        self.query_one("#acct-key", Input).value = ""
        app.set_client(client)
        app.notify(f"Logged in to {url} — saved to {path} (mode 600).", title="Saved")
        self.show()

    @on(Button.Pressed, "#acct-logout")
    def logout(self) -> None:
        from video_studio.menu.screens import ConfirmScreen

        def done(ok: bool | None) -> None:
            if not ok:
                return
            from video_studio.client import CONFIG_PATH

            try:
                if CONFIG_PATH.exists():
                    ClientConfig(self.app.client.cfg.url if self.app.client else LOCAL_URL, "").save()
            except OSError as exc:
                self.app.notify(f"Could not update the config: {exc}", severity="error")
                return
            self.app.set_client(None)
            self.app.notify("Logged out. The API key was removed from the config file.")
            self.show()

        self.app.push_screen(
            ConfirmScreen("Log out?", "The saved API key is removed from the config file. The server URL is kept."),
            done,
        )


# ---------------------------------------------------------------- 9. doctor


class DoctorView(View):
    def compose(self) -> ComposeResult:
        yield Label("Doctor — connectivity, auth, clock, tools, latency", classes="title")
        yield Button("Run checks", id="doc-run", variant="primary")
        yield Static("", id="doc-summary")
        yield DataTable(id="doc-table", zebra_stripes=True)

    def on_mount(self) -> None:
        self.query_one("#doc-table", DataTable).add_columns("check", "result", "detail")

    @on(Button.Pressed, "#doc-run")
    def _run(self) -> None:
        self.fetch()

    @work(exclusive=True, group="doctor")
    async def fetch(self) -> None:
        self.query_one("#doc-summary", Static).update(Text("running…", style="cyan"))
        checks = await asyncio.to_thread(run_doctor, self.app.client)
        t = self.query_one("#doc-table", DataTable)
        t.clear()
        for c in checks:
            t.add_row(
                c.name,
                Text(" PASS ", style="bold black on green") if c.ok else Text(" FAIL ", style="bold white on red"),
                c.detail,
            )
        passed = sum(c.ok for c in checks)
        self.query_one("#doc-summary", Static).update(
            Text(f"{passed}/{len(checks)} passed", style="bold green" if passed == len(checks) else "bold red")
        )


VIEW_CLASSES = {
    "dashboard": DashboardView,
    "create": CreateView,
    "library": LibraryView,
    "batches": BatchesView,
    "experiments": ExperimentsView,
    "analytics": AnalyticsView,
    "templates": TemplatesView,
    "account": AccountView,
    "doctor": DoctorView,
    "production": ProductionView,
}
