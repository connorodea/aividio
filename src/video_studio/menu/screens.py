"""Full screens pushed over the main app: the live job view, caption editor, confirmations and help."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Input, Label, ProgressBar, RichLog, Static

from video_studio.menu.app import SECTIONS, ApiFailed, StatusHeader
from video_studio.menu.logic import TERMINAL, caption_cues, caption_preview, eta, fmt_seconds, stage_timeline


def slug(text: str) -> str:
    from video_studio.cli import _slug

    return _slug(text)


def open_in_player(path: Path) -> str | None:
    """Open a file with the system player. Returns an error message, or None on success."""
    opener = "open" if sys.platform == "darwin" else shutil.which("xdg-open")
    if not opener:
        return f"No player opener on this system; the file is at {path}"
    subprocess.run([opener, str(path)], check=False)
    return None


# ---------------------------------------------------------------- confirmations


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", "Cancel")]

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self.title_text, self.body = title, body

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="title")
            yield Static(self.body)
            with Horizontal(classes="buttons"):
                yield Button("Yes", id="yes", variant="error")
                yield Button("No", id="no")

    @on(Button.Pressed)
    def _answer(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class PurgeScreen(ModalScreen[bool]):
    """Two-step confirmation: the user must type `delete` before the Delete button is enabled."""

    BINDINGS = [Binding("escape", "dismiss(False)", "Cancel")]

    def __init__(self, job: dict, downloaded_to: Path | None) -> None:
        super().__init__()
        self.job, self.downloaded_to = job, downloaded_to

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog danger"):
            yield Label("I downloaded it — delete it from the server", classes="title")
            yield Static(
                id="purge-body",
                content=Text.assemble(
                    "The video, captions, timeline and source media of job ",
                    (self.job["id"][:8], "bold magenta"),
                    " will be deleted from the server. This cannot be undone.\n\n",
                    (
                        f"Downloaded in this session to {self.downloaded_to}"
                        if self.downloaded_to
                        else (
                            "⚠ You have NOT downloaded this job in this session. "
                            "Download it first unless you have a copy."
                        ),
                        "green" if self.downloaded_to else "bold yellow",
                    ),
                ),
            )
            yield Input(placeholder="Type delete to confirm", id="purge-confirm")
            with Horizontal(classes="buttons"):
                yield Button("Delete from server", id="purge-yes", variant="error", disabled=True)
                yield Button("Keep it", id="purge-no")

    @on(Input.Changed, "#purge-confirm")
    def _typed(self, event: Input.Changed) -> None:
        self.query_one("#purge-yes", Button).disabled = event.value.strip().lower() != "delete"

    @on(Button.Pressed)
    def _answer(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "purge-yes")


# ---------------------------------------------------------------- help


class HelpScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,question_mark", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        t = Table(title="Keys", show_header=False, box=None, padding=(0, 2))
        t.add_column(style="bold cyan")
        t.add_column()
        for _, label, key in SECTIONS:
            t.add_row(key, label)
        for key, what in (
            ("F2", "open or close the menu"),
            ("n", "new video"),
            ("r", "refresh the current screen"),
            ("tab / shift+tab", "move focus"),
            ("enter", "open / submit"),
            ("escape", "back / close"),
            ("?", "this help"),
            ("q", "quit"),
            ("mouse", "click anything; scroll with the wheel"),
        ):
            t.add_row(key, what)
        with Vertical(classes="dialog"):
            yield Static(t)
            yield Button("Close", id="close")

    @on(Button.Pressed, "#close")
    def _close(self) -> None:
        self.dismiss()


# ---------------------------------------------------------------- live job view


class JobScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "Back"),
        Binding("d", "download", "Download"),
        Binding("o", "open_player", "Open"),
        Binding("s", "storyboard", "Storyboard"),
        Binding("e", "edit", "Edit captions"),
        Binding("c", "cancel_job", "Cancel"),
        Binding("x", "purge", "Delete from server"),
    ]

    def __init__(self, job_id: str) -> None:
        super().__init__()
        self.job_id = job_id
        self.job: dict | None = None
        self.started = time.monotonic()
        self.tick = 0
        self.timer = None
        self._polling = False
        self.last_stage: tuple | None = None
        self.timeline: dict | None = None

    def compose(self) -> ComposeResult:
        yield StatusHeader(id="job-header")
        with VerticalScroll(id="job-body"):
            yield Static("loading…", id="job-title")
            yield Static("", id="job-stages")
            with Horizontal(id="job-progress-row"):
                yield ProgressBar(total=1.0, show_eta=False, id="job-progress")
                yield Static("", id="job-eta")
            yield Static("", id="job-detail", classes="dim")
            with Horizontal(classes="buttons", id="job-actions"):
                yield Button("Download", id="act-download", variant="success")
                yield Button("Open in player", id="act-open")
                yield Button("Storyboard", id="act-storyboard")
                yield Button("Export square", id="act-square")
                yield Button("Export landscape", id="act-landscape")
                yield Button("Edit captions", id="act-edit")
                yield Button("I downloaded it → delete from server", id="act-purge", variant="error")
                yield Button("Cancel job", id="act-cancel", variant="warning")
            yield Static("", id="job-files")
            yield Static("", id="job-preview")
            yield RichLog(id="job-log", max_lines=200, markup=False, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        app = self.app
        self.query_one(StatusHeader).show(
            app.client.cfg.url if app.client else None,
            (app.account_info or {}).get("plan"),
            app.api_status,
            app.latency_ms,
        )
        self.set_buttons()
        self.poll()

    def on_unmount(self) -> None:
        if self.timer is not None:
            self.timer.stop()
            self.timer = None

    # ------------------------------------------------------------ polling

    def start_polling(self) -> None:
        if self.timer is None:
            self.timer = self.set_interval(self.app.poll_interval, self._tick_poll)

    def _tick_poll(self) -> None:
        if not self._polling:
            self.poll()

    @work(exclusive=True, group="job-poll")
    async def poll(self) -> None:
        if self._polling:
            return
        self._polling = True
        try:
            job = await self.app.call(self.app.require_client().job, self.job_id, quiet=self.job is not None)
        except ApiFailed as exc:
            if self.job is None and self.is_attached:
                with contextlib.suppress(NoMatches):
                    self.query_one("#job-title", Static).update(Text(f"Could not load job: {exc}", style="red"))
            return
        finally:
            self._polling = False
        if not self.is_attached:
            return
        self.tick += 1
        with contextlib.suppress(NoMatches):
            self.show(job)
        if job["status"] in TERMINAL:
            if self.timer is not None:
                self.timer.stop()
                self.timer = None
        else:
            self.start_polling()

    def show(self, job: dict) -> None:
        first = self.job is None
        self.job = job
        if first and job.get("started_at") is None:
            self.started = time.monotonic()
        title = Text.assemble(
            ("Job ", "bold"),
            (job["id"][:8], "bold magenta"),
            "  ",
            (
                job["status"],
                {"succeeded": "bold green", "failed": "bold red", "cancelled": "bold yellow"}.get(
                    job["status"], "bold cyan"
                ),
            ),
            ("   template ", "dim"),
            (job["template"], "bold"),
        )
        if job.get("source_job_id"):
            title.append(f"   from {job['source_job_id'][:8]}", style="dim")
        title.append(f"\n{job['topic']}", style="italic")
        self.query_one("#job-title", Static).update(title)
        self.query_one("#job-stages", Static).update(stage_timeline(job, self.tick))
        progress = float(job.get("progress") or 0)
        self.query_one("#job-progress", ProgressBar).update(progress=progress)
        elapsed = time.monotonic() - self.started
        self.query_one("#job-eta", Static).update(f"  elapsed {fmt_seconds(elapsed)}   ETA {eta(progress, elapsed)}")
        detail = job.get("error") or job.get("detail") or ("waiting for a worker" if job["status"] == "queued" else "")
        self.query_one("#job-detail", Static).update(detail)
        marker = (job["status"], job.get("stage"), job.get("detail"))
        if marker != self.last_stage:
            self.last_stage = marker
            self.query_one(RichLog).write(
                f"{time.strftime('%H:%M:%S')}  {job['status']:<9} {job.get('stage') or '-':<9} {detail}"
            )
        if job["status"] == "succeeded" and (first or not self.timeline):
            result = job.get("result") or {}
            if result:
                t = Table(show_header=False, box=None, padding=(0, 2))
                t.add_column(style="bold")
                t.add_column()
                t.add_row("title", str(result.get("title", "")))
                t.add_row("resolution", f"{result.get('width')}×{result.get('height')}")
                t.add_row("duration", f"{(result.get('duration_ms') or 0) / 1000:.1f} s")
                t.add_row("scenes / captions", f"{result.get('scenes')} / {result.get('captions')}")
                t.add_row("size", f"{(result.get('size_bytes') or 0) / 1e6:.1f} MB")
                if job.get("purged_at"):
                    t.add_row("files", Text(f"deleted from the server at {job['purged_at'][:19]}", style="yellow"))
                self.query_one("#job-files", Static).update(t)
        self.set_buttons()

    def set_buttons(self) -> None:
        job = self.job or {}
        ok = job.get("status") == "succeeded" and not job.get("purged_at")
        for bid in (
            "act-download",
            "act-open",
            "act-storyboard",
            "act-square",
            "act-landscape",
            "act-edit",
            "act-purge",
        ):
            self.query_one(f"#{bid}", Button).display = ok
        self.query_one("#act-cancel", Button).display = bool(job) and job.get("status") not in TERMINAL

    # ------------------------------------------------------------ actions

    @on(Button.Pressed, "#act-download")
    def action_download(self) -> None:
        self.download()

    @work(exclusive=True, group="job-action")
    async def download(self) -> dict[str, Path] | None:
        return await self.ensure_downloaded()

    async def ensure_downloaded(self) -> dict[str, Path] | None:
        app = self.app
        if not self._succeeded():
            return None
        if self.job_id in app.downloaded:
            return app.downloaded[self.job_id]
        client = app.require_client()
        out = app.download_dir / f"{self.job_id[:8]}-{slug(self.job['topic'])}"
        self.query_one("#job-detail", Static).update("downloading…")
        try:
            links = await app.call(client.files, self.job_id)
            files = {}
            for name, url in links.items():
                files[name] = await app.call(client.download, url, out / name)
        except ApiFailed:
            return None
        app.downloaded[self.job_id] = files
        self.timeline = json.loads(files["timeline.json"].read_text()) if "timeline.json" in files else None
        lines = Text("Downloaded:\n", style="bold green")
        for name, path in files.items():
            lines.append(f"  {name:<14} {path}\n")
        if self.timeline:
            lines.append("\nCaption preview\n", style="bold underline")
            lines.append_text(caption_preview(self.timeline))
        self.query_one("#job-files", Static).update(lines)
        self.query_one("#job-detail", Static).update(f"saved to {out}")
        app.notify(f"Saved {len(files)} files to {out}", title="Downloaded")
        return files

    def _succeeded(self) -> bool:
        if not self.job or self.job["status"] != "succeeded":
            self.app.notify("The job has not succeeded yet.", severity="warning")
            return False
        if self.job.get("purged_at"):
            self.app.notify("The files were deleted from the server.", severity="warning")
            return False
        return True

    @on(Button.Pressed, "#act-open")
    def action_open_player(self) -> None:
        self.open_player()

    @work(exclusive=True, group="job-action")
    async def open_player(self) -> None:
        files = await self.ensure_downloaded()
        if files and "output.mp4" in files:
            error = await asyncio.to_thread(open_in_player, files["output.mp4"])
            self.app.notify(error or f"Opened {files['output.mp4'].name}", severity="warning" if error else "info")

    @on(Button.Pressed, "#act-storyboard")
    def action_storyboard(self) -> None:
        self.storyboard()

    @work(exclusive=True, group="job-action")
    async def storyboard(self) -> None:
        from video_studio import tui

        files = await self.ensure_downloaded()
        if not files or not self.timeline:
            return
        timeline = self.timeline
        scenes = sorted((i for i in timeline["items"] if i["type"] == "visual"), key=lambda i: i["start_ms"])
        times = [(s["start_ms"] + s["duration_ms"] / 2) / 1000 for s in scenes][:6]
        out = files["output.mp4"].parent

        def build():
            frames = tui.extract_frames(files["output.mp4"], times, out / "frames")
            parts = [Text("Timeline", style="bold underline"), tui.timeline_strip(timeline)]
            wave = tui.waveform(files["output.mp4"])
            if wave is not None:
                parts.append(wave)
            if frames:
                parts += [
                    Text("Storyboard (scene midpoints)", style="bold underline"),
                    tui.storyboard(frames, [f"{t:4.1f}s" for t in times], cols=14),
                ]
                sheet = tui.contact_sheet(frames, out / "contact_sheet.png")
                parts.append(Text(f"contact sheet: {sheet}", style="dim"))
            else:
                parts.append(Text("ffmpeg not found: no storyboard frames", style="yellow"))
            return Group(*parts)

        try:
            view = await asyncio.to_thread(build)
        except (OSError, subprocess.SubprocessError) as exc:
            self.app.notify(f"Storyboard failed: {exc}", severity="error")
            return
        self.query_one("#job-preview", Static).update(view)

    @on(Button.Pressed, "#act-square")
    def _square(self) -> None:
        self.export("square")

    @on(Button.Pressed, "#act-landscape")
    def _landscape(self) -> None:
        self.export("landscape")

    @work(exclusive=True, group="job-action")
    async def export(self, preset: str) -> None:
        if not self._succeeded():
            return
        try:
            child = await self.app.call(self.app.require_client().export, self.job_id, preset)
        except ApiFailed:
            return
        self.app.notify(f"Export {preset} queued as job {child['id'][:8]}.", title="Export")
        self.app.switch_screen(JobScreen(child["id"]))

    @on(Button.Pressed, "#act-edit")
    def action_edit(self) -> None:
        self.edit()

    @work(exclusive=True, group="job-action")
    async def edit(self) -> None:
        files = await self.ensure_downloaded()
        if not files or not self.timeline:
            return
        self.app.push_screen(CaptionEditor(self.job_id, caption_cues(self.timeline)))

    @on(Button.Pressed, "#act-cancel")
    def action_cancel_job(self) -> None:
        self.cancel_job()

    @work(exclusive=True, group="job-action")
    async def cancel_job(self) -> None:
        if not self.job or self.job["status"] in TERMINAL:
            return
        try:
            job = await self.app.call(self.app.require_client().cancel, self.job_id)
        except ApiFailed:
            return
        self.app.notify(f"Cancel requested; job is {job['status']}.")
        self.show(job)

    @on(Button.Pressed, "#act-purge")
    def action_purge(self) -> None:
        if not self._succeeded():
            return
        files = self.app.downloaded.get(self.job_id)
        where = files["output.mp4"].parent if files and "output.mp4" in files else None

        def done(confirmed: bool | None) -> None:
            if confirmed:
                self.purge()
            else:
                self.app.notify("Not deleted.")

        self.app.push_screen(PurgeScreen(self.job, where), done)

    @work(exclusive=True, group="job-action")
    async def purge(self) -> None:
        try:
            job = await self.app.call(self.app.require_client().purge, self.job_id)
        except ApiFailed:
            return
        self.app.notify(f"Files of job {job['id'][:8]} deleted from the server.", title="Deleted")
        self.job = None
        self.show(job)


# ---------------------------------------------------------------- caption editor


class CaptionEditor(Screen):
    """Pick a caption, type new text, render the edit as a new job."""

    BINDINGS = [Binding("escape", "app.pop_screen", "Back")]

    def __init__(self, job_id: str, cues: list[dict]) -> None:
        super().__init__()
        self.job_id, self.cues = job_id, cues
        self.edits: dict[int, str] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="editor"):
            yield Label(f"Edit captions — job {self.job_id[:8]}. Select a row, type, press Enter.", classes="title")
            yield DataTable(id="cap-table", cursor_type="row", zebra_stripes=True)
            yield Input(placeholder="New caption text", id="cap-text")
            yield Static("", id="cap-summary", classes="dim")
            with Horizontal(classes="buttons"):
                yield Button("Render edited video", id="cap-render", variant="success")
                yield Button("Back", id="cap-back")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#cap-table", DataTable)
        t.add_columns("#", "start", "caption", "edited")
        self.refresh_table()

    def refresh_table(self) -> None:
        t = self.query_one("#cap-table", DataTable)
        row = t.cursor_row
        t.clear()
        for i, c in enumerate(self.cues):
            new = self.edits.get(i)
            t.add_row(
                str(i),
                f"{c['start_ms'] / 1000:.1f}s",
                new or c.get("text", ""),
                Text("✎", style="bold yellow") if new else "",
                key=str(i),
            )
        if self.cues:
            t.move_cursor(row=min(row, len(self.cues) - 1))
        self.query_one("#cap-summary", Static).update(f"{len(self.edits)} caption(s) edited")

    @on(DataTable.RowHighlighted, "#cap-table")
    def _pick(self, event: DataTable.RowHighlighted) -> None:
        i = int(event.row_key.value)
        self.query_one("#cap-text", Input).value = self.edits.get(i, self.cues[i].get("text", ""))

    @on(Input.Submitted, "#cap-text")
    def _apply(self, event: Input.Submitted) -> None:
        i = self.query_one("#cap-table", DataTable).cursor_row
        text = event.value.strip()
        if text and text != self.cues[i].get("text"):
            self.edits[i] = text
        else:
            self.edits.pop(i, None)
        self.refresh_table()

    @on(Button.Pressed, "#cap-back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(Button.Pressed, "#cap-render")
    def _render_pressed(self) -> None:
        self.render_edit()

    @work(exclusive=True, group="caption-edit")
    async def render_edit(self) -> None:
        if not self.edits:
            self.app.notify("No caption changed yet.", severity="warning")
            return
        captions = [{"index": i, "text": text} for i, text in sorted(self.edits.items())]
        try:
            job = await self.app.call(self.app.require_client().edit, self.job_id, captions)
        except ApiFailed:
            return
        self.app.notify(f"Edit queued as job {job['id'][:8]}.", title="Re-rendering")
        self.app.pop_screen()
        self.app.switch_screen(JobScreen(job["id"]))
