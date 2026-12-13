"""Textual Pilot tests for the interactive app. Offline: every call goes to tests.fake_studio.FakeClient."""

import asyncio
import json
import threading

import httpx
import pytest
from textual.widgets import Button, DataTable, Input, OptionList, Select, Static, TextArea
from textual.worker import WorkerCancelled

import video_studio.client as client_mod
from tests.fake_studio import FakeClient, make_job
from video_studio.client import ClientConfig, ClientError
from video_studio.menu import screens
from video_studio.menu.app import StudioApp
from video_studio.menu.screens import CaptionEditor, HelpScreen, JobScreen, PurgeScreen

pytestmark = pytest.mark.asyncio
SIZE = (150, 50)


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch, tmp_path):
    monkeypatch.setattr(client_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)


def make_app(tmp_path, client=None, **kw):
    kw.setdefault("poll_interval", 0.02)
    return StudioApp(client if client is not None else FakeClient(), download_dir=tmp_path / "dl", **kw)


async def settle(pilot, rounds: int = 3) -> None:
    for _ in range(rounds):
        await pilot.pause()
        for worker in list(pilot.app.workers):
            try:
                await worker.wait()
            except WorkerCancelled:  # an exclusive worker (the job poll) was replaced by a newer one: expected
                pass
    await pilot.pause()


async def until(pilot, condition, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not condition():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await pilot.pause(0.02)


def notes(app) -> list[str]:
    return [n.message for n in app._notifications]


def static_text(app, selector: str) -> str:
    widget = app.screen.query_one(selector, Static)
    content = widget.render()
    return getattr(content, "plain", str(content))


def rendered(app, selector: str, width: int = 160) -> str:
    import io

    from rich.console import Console

    console = Console(file=io.StringIO(), width=width, record=True, color_system=None)
    console.print(app.screen.query_one(selector, Static).content)
    return console.export_text()


# ---------------------------------------------------------------- navigation & header


async def test_navigation_keys_header_and_help(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        header = rendered(app, "#status-header")
        assert "http://fake:8080" in header and "pro" in header and "ok" in header and "12 ms" in header
        for key, section in zip(
            "123456789",
            ["dashboard", "create", "library", "batches", "experiments", "analytics", "templates", "account", "doctor"],
            strict=True,
        ):
            app.action_focus_nav()
            await pilot.press(key)
            await settle(pilot)
            assert app.query_one("#views").current == section
        app.action_focus_nav()
        await pilot.press("n")
        assert app.query_one("#views").current == "create"
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.click("#close")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)
        await pilot.press("question_mark")
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)


async def test_sidebar_click_and_refresh(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        nav = app.query_one("#nav", OptionList)
        nav.focus()
        nav.highlighted = nav.get_option_index("analytics")
        await pilot.press("enter")
        await settle(pilot)
        assert app.query_one("#views").current == "analytics"
        before = fc.calls.count("analytics")
        await pilot.press("r")
        await settle(pilot)
        assert fc.calls.count("analytics") == before + 1


async def test_header_shows_unauthorized_and_down(tmp_path):
    app = make_app(tmp_path, FakeClient(fail={"account": ClientError("HTTP 401: invalid API key", status=401)}))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert "unauthorized" in rendered(app, "#status-header")
        assert "Not authorized (401)" in rendered(app, "#dash-quota")
    app = make_app(tmp_path, FakeClient(fail={"account": ClientError("HTTP 404: Not Found", status=404)}))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        header = rendered(app, "#status-header")
        assert "API ● ok" in header and "plan -" in header
        assert "unavailable: Not found (404)" in rendered(app, "#dash-quota")
        assert app.query_one("#dash-jobs", DataTable).row_count == 4
    app = make_app(
        tmp_path, FakeClient(fail={"probe": httpx.ConnectError("refused"), "health": httpx.ConnectError("refused")})
    )
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert "down" in rendered(app, "#status-header")
        assert "API unreachable" in rendered(app, "#dash-health")
    app = make_app(tmp_path, FakeClient(ready_status="degraded"))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert "degraded" in rendered(app, "#status-header")


async def test_starts_on_account_when_not_logged_in(tmp_path):
    app = StudioApp(download_dir=tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app.client is None and app.query_one("#views").current == "account"
        assert any("not logged in" in n for n in notes(app))
        assert "logged out" in rendered(app, "#status-header")
        app.action_section("dashboard")
        await settle(pilot)
        assert "Not logged in" in rendered(app, "#dash-health")
        app.action_section("create")
        await settle(pilot)
        assert any("Log in first" in n for n in notes(app))


async def test_loads_saved_config(tmp_path):
    ClientConfig("http://saved:8080", "vs_saved_key_123456").save()
    made = []

    def factory(cfg):
        made.append(cfg)
        return FakeClient(cfg.url, cfg.api_key)

    app = StudioApp(client_factory=factory, download_dir=tmp_path)
    assert made[0].url == "http://saved:8080" and app.client.cfg.api_key == "vs_saved_key_123456"


# ---------------------------------------------------------------- dashboard


async def test_dashboard_health_quota_sparkline_and_jobs(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        health = rendered(app, "#dash-health")
        assert "database" in health and "redis" in health and "0.3.2" in health
        quota = rendered(app, "#dash-quota")
        assert "4500/6000s" in quota and "75%" in quota and "1/3" in quota and "pro plan" in quota
        assert "jobs in 14 days" in static_text(app, "#dash-spark-label")
        table = app.query_one("#dash-jobs", DataTable)
        assert table.row_count == 4
        table.focus()
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)


async def test_dashboard_partial_failure_keeps_health(tmp_path):
    app = make_app(tmp_path, FakeClient(fail={"jobs": ClientError("HTTP 503: down", status=503)}))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert "database" in rendered(app, "#dash-health")
        assert any("Server error (503)" in n for n in notes(app))


# ---------------------------------------------------------------- create → live job


async def test_create_flow_runs_to_success(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        templates = app.query_one("#template-list", OptionList)
        assert templates.option_count == 3
        assert "recommended" in str(templates.get_option("minimal").prompt)
        assert app.query_one("#create").selected_template == "minimal"
        templates.highlighted = 0
        await pilot.pause()
        assert app.query_one("#create").selected_template == "bold"
        assert "Big punchy" in static_text(app, "#template-detail")
        examples = app.query_one("#examples", OptionList)
        examples.focus()
        examples.highlighted = 3
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#topic", Input).value == "How bees make honey"
        await pilot.press("enter")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, JobScreen)
        await until(pilot, lambda: screen.job and screen.job["status"] == "succeeded")
        await settle(pilot)
        assert screen.job["template"] == "bold"
        assert "Render" in static_text(app, "#job-stages")
        assert "1080×1920" in rendered(app, "#job-files")
        assert app.screen.query_one("#act-download", Button).display
        assert not app.screen.query_one("#act-cancel", Button).display
        log = app.screen.query_one("#job-log")
        assert len(log.lines) >= 5
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, JobScreen)


async def test_create_validation_and_errors(tmp_path):
    fc = FakeClient(
        fail={
            "create_job": ClientError("HTTP 429: monthly render quota exceeded", status=429, retry_after=3600),
            "recommendation": httpx.ConnectError("x"),
        }
    )
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        assert app.query_one("#create").recommended is None
        await pilot.click("#submit")
        await settle(pilot)
        assert any("at least 3 characters" in n for n in notes(app))
        app.query_one("#topic", Input).value = "A fine topic"
        await pilot.click("#submit")
        await settle(pilot)
        assert any("Too many requests (429)" in n and "Retry in 3600 s" in n for n in notes(app))
        assert not isinstance(app.screen, JobScreen)
    app = make_app(tmp_path, FakeClient(fail={"templates": httpx.ConnectError("refused")}))
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        assert any("Cannot reach the server" in n for n in notes(app))


async def test_job_screen_actions(tmp_path, monkeypatch):
    fc = FakeClient()
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    opened = []
    monkeypatch.setattr(screens, "open_in_player", lambda path: opened.append(path))
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_job(done["id"])
        await settle(pilot)
        screen = app.screen
        await pilot.press("d")
        await settle(pilot)
        files = app.downloaded[done["id"]]
        assert set(files) == {"output.mp4", "captions.srt", "timeline.json"}
        assert all(p.exists() for p in files.values())
        text = rendered(app, "#job-files")
        assert "Caption preview" in text and "Bees visit flowers" in text
        await pilot.press("o")
        await settle(pilot)
        assert opened == [files["output.mp4"]]
        fc.calls.clear()
        await pilot.press("d")
        await settle(pilot)
        assert "files" not in fc.calls
        monkeypatch.setattr("video_studio.tui.extract_frames", lambda *a, **k: [])
        monkeypatch.setattr("video_studio.tui.waveform", lambda *a, **k: None)
        await pilot.press("s")
        await settle(pilot)
        preview = rendered(app, "#job-preview")
        assert "Timeline" in preview and "ffmpeg not found" in preview
        await pilot.click("#act-square")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen) and app.screen is not screen
        await until(pilot, lambda: app.screen.job and app.screen.job["status"] == "succeeded")
        assert app.screen.job["source_job_id"] == done["id"]


async def test_storyboard_with_frames(tmp_path, monkeypatch):
    from PIL import Image

    def frames(video, times, out_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, _ in enumerate(times):
            p = out_dir / f"f{i}.png"
            Image.new("RGB", (27, 48), (200, 100, 50)).save(p)
            paths.append(p)
        return paths

    from rich.text import Text

    monkeypatch.setattr("video_studio.tui.extract_frames", frames)
    monkeypatch.setattr("video_studio.tui.waveform", lambda *a, **k: Text("audio    ▁▂▃"))
    fc = FakeClient()
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.click("#act-storyboard")
        await settle(pilot)
        preview = rendered(app, "#job-preview")
        assert "Storyboard" in preview and "contact sheet" in preview and "audio" in preview
        assert (app.downloaded[done["id"]]["output.mp4"].parent / "contact_sheet.png").exists()


async def test_storyboard_failure_is_reported(tmp_path, monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr("video_studio.tui.extract_frames", boom)
    fc = FakeClient()
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        assert any("Storyboard failed" in n for n in notes(app))


async def test_purge_requires_typed_confirmation(tmp_path):
    fc = FakeClient()
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, PurgeScreen)
        assert "NOT downloaded" in rendered(app, "#purge-body")
        assert app.screen.query_one("#purge-yes", Button).disabled
        await pilot.click("#purge-no")
        await settle(pilot)
        assert "purge" not in fc.calls and any("Not deleted" in n for n in notes(app))
        await pilot.press("d")
        await settle(pilot)
        await pilot.click("#act-purge")
        await pilot.pause()
        assert "Downloaded in this session" in rendered(app, "#purge-body")
        await pilot.press(*"delete")
        await pilot.pause()
        assert not app.screen.query_one("#purge-yes", Button).disabled
        await pilot.click("#purge-yes")
        await settle(pilot)
        assert "purge" in fc.calls
        assert isinstance(app.screen, JobScreen) and app.screen.job["purged_at"]
        assert not app.screen.query_one("#act-download", Button).display
        assert "deleted from the server" in rendered(app, "#job-files")
        await pilot.press("x")
        await pilot.press("d")
        await settle(pilot)
        assert any("deleted from the server" in n for n in notes(app))


async def test_job_errors_404_410_and_unfinished(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job("00000000-0000-0000-0000-000000000000")
        await settle(pilot)
        assert "Not found (404)" in static_text(app, "#job-title")
    fc = FakeClient(fail={"files": ClientError("HTTP 410: job files were purged", status=410)})
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.press("d")
        await settle(pilot)
        assert any("Gone (410)" in n for n in notes(app))
        await pilot.press("e")
        await settle(pilot)
        assert not isinstance(app.screen, CaptionEditor)
    fc = FakeClient()
    failed = next(j for j in fc.jobs_by_id.values() if j["status"] == "failed")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(failed["id"])
        await settle(pilot)
        assert "render failed" in static_text(app, "#job-detail")
        assert "✘" in static_text(app, "#job-stages")
        app.screen.download()
        await settle(pilot)
        app.screen.export("square")
        await settle(pilot)
        assert sum("not succeeded" in n for n in notes(app)) == 2


async def test_cancel_running_job(tmp_path):
    fc = FakeClient()
    job = fc.create_job("stuck job that never moves")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(job["id"])
        await settle(pilot)
        assert app.screen.query_one("#act-cancel", Button).display
        assert "waiting for a worker" in static_text(app, "#job-detail")
        await pilot.press("c")
        await settle(pilot)
        assert app.screen.job["status"] == "cancelled"
        assert not app.screen.query_one("#act-cancel", Button).display
        calls = len(fc.calls)
        app.screen.cancel_job()
        await settle(pilot)
        assert "cancel" not in fc.calls[calls:]


async def test_cancel_error_is_shown(tmp_path):
    fc = FakeClient(fail={"cancel": ClientError("HTTP 409: job already finished", status=409)})
    job = fc.create_job("stuck job")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(job["id"])
        await settle(pilot)
        await pilot.click("#act-cancel")
        await settle(pilot)
        assert any("Conflict (409)" in n for n in notes(app))


async def test_cancel_error_is_shown_under_slow_poll_and_cancel(tmp_path):
    import time

    class SlowPollAndCancelClient(FakeClient):
        def job(self, job_id):
            time.sleep(0.03)
            return super().job(job_id)

        def cancel(self, job_id):
            time.sleep(0.12)
            return super().cancel(job_id)

    fc = SlowPollAndCancelClient(fail={"cancel": ClientError("HTTP 409: job already finished", status=409)})
    job = fc.create_job("stuck job")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(job["id"])
        await settle(pilot)
        await pilot.click("#act-cancel")
        await settle(pilot)
        assert any("Conflict (409)" in n for n in notes(app))


async def test_poll_error_after_first_load_is_quiet(tmp_path):
    fc = FakeClient()
    job = fc.create_job("stuck job")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(job["id"])
        await settle(pilot)
        fc.fail["job"] = httpx.ConnectError("refused")
        await pilot.pause(0.1)
        await settle(pilot)
        assert not any("Cannot reach" in n for n in notes(app))
        assert app.screen.job["status"] == "queued"


async def test_edit_captions_renders_new_job(tmp_path):
    fc = FakeClient()
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.press("e")
        await settle(pilot)
        editor = app.screen
        assert isinstance(editor, CaptionEditor)
        table = editor.query_one("#cap-table", DataTable)
        assert table.row_count == 3
        await pilot.click("#cap-render")
        await settle(pilot)
        assert any("No caption changed" in n for n in notes(app))
        table.move_cursor(row=1)
        await pilot.pause()
        field = editor.query_one("#cap-text", Input)
        assert field.value == "They carry nectar home"
        field.focus()
        field.value = "They carry nectar back to the hive"
        await pilot.press("enter")
        await pilot.pause()
        assert editor.edits == {1: "They carry nectar back to the hive"}
        assert "1 caption(s) edited" in static_text(app, "#cap-summary")
        table.move_cursor(row=0)
        await pilot.pause()
        field.value = "Bees visit flowers"
        await pilot.press("enter")
        await pilot.pause()
        assert editor.edits == {1: "They carry nectar back to the hive"}
        await pilot.click("#cap-render")
        await settle(pilot)
        assert fc.last_edit == [{"index": 1, "text": "They carry nectar back to the hive"}]
        assert isinstance(app.screen, JobScreen) and app.screen.job_id != done["id"]


async def test_caption_editor_back_and_edit_error(tmp_path):
    fc = FakeClient(fail={"edit": ClientError("HTTP 409: source job is not finished", status=409)})
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.click("#act-edit")
        await settle(pilot)
        editor = app.screen
        editor.edits[0] = "changed"
        await pilot.click("#cap-render")
        await settle(pilot)
        assert any("Conflict (409)" in n for n in notes(app)) and app.screen is editor
        await pilot.click("#cap-back")
        await pilot.pause()
        assert isinstance(app.screen, JobScreen)


async def test_open_player_helper(monkeypatch, tmp_path):
    runs = []
    monkeypatch.setattr(screens.subprocess, "run", lambda args, check: runs.append(args))
    monkeypatch.setattr(screens.sys, "platform", "darwin")
    assert screens.open_in_player(tmp_path / "v.mp4") is None and runs[-1][0] == "open"
    monkeypatch.setattr(screens.sys, "platform", "linux")
    monkeypatch.setattr(screens.shutil, "which", lambda name: None)
    assert "No player" in screens.open_in_player(tmp_path / "v.mp4")
    monkeypatch.setattr(screens.shutil, "which", lambda name: "/usr/bin/xdg-open")
    assert screens.open_in_player(tmp_path / "v.mp4") is None and runs[-1][0] == "/usr/bin/xdg-open"


async def test_open_player_reports_missing_opener(tmp_path, monkeypatch):
    monkeypatch.setattr(screens, "open_in_player", lambda path: f"No player opener; the file is at {path}")
    fc = FakeClient()
    done = next(j for j in fc.jobs_by_id.values() if j["status"] == "succeeded")
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.open_job(done["id"])
        await settle(pilot)
        await pilot.click("#act-open")
        await settle(pilot)
        assert any("No player opener" in n for n in notes(app))


# ---------------------------------------------------------------- library


async def test_library_filter_sort_and_open(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("library")
        await settle(pilot)
        table = app.query_one("#lib-table", DataTable)
        assert table.row_count == 4
        app.query_one("#lib-filter", Input).value = "bees"
        await pilot.pause()
        assert table.row_count == 1
        app.query_one("#lib-filter", Input).value = ""
        app.query_one("#lib-status", Select).value = "failed"
        await pilot.pause()
        assert table.row_count == 1 and "1 of 4" in static_text(app, "#lib-summary")
        app.query_one("#lib-status", Select).value = "all"
        await pilot.pause()
        view = app.query_one("#library")
        table.post_message(
            DataTable.HeaderSelected(table, table.ordered_columns[4].key, 4, table.ordered_columns[4].label)
        )
        await pilot.pause()
        assert view.sort == "topic" and view.descending
        table.post_message(
            DataTable.HeaderSelected(table, table.ordered_columns[4].key, 4, table.ordered_columns[4].label)
        )
        await pilot.pause()
        assert not view.descending and "sorted by topic ↑" in static_text(app, "#lib-summary")
        table.post_message(
            DataTable.HeaderSelected(table, table.ordered_columns[0].key, 0, table.ordered_columns[0].label)
        )
        await pilot.pause()
        assert view.sort == "topic"
        assert not app.query_one("#lib-more", Button).display
        table.focus()
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)


async def test_library_empty_filtered_and_signed_out_states_at_narrow_width(tmp_path):
    app = StudioApp(auto_connect=False, download_dir=tmp_path / "dl")
    async with app.run_test(size=(32, 24)) as pilot:
        app.action_section("library")
        await settle(pilot)
        assert "Sign in from Account" in static_text(app, "#lib-state")
        assert not app.query_one("#lib-controls").display
        table = app.query_one("#lib-table", DataTable)
        assert not table.display and not table.show_cursor and not table.row_count

        client = FakeClient()
        client.jobs_by_id.clear()
        app.set_client(client)
        app.action_section("library")
        await settle(pilot)
        assert "No jobs yet." in static_text(app, "#lib-state")
        view = app.query_one("#library")
        assert view.has_class("library-stacked") and view.has_class("library-compact")

        job = make_job("A narrated first cut")
        client.jobs_by_id[job["id"]] = job
        app.action_section("library")
        await settle(pilot)
        assert table.display and table.show_cursor and table.row_count == 1
        assert [col.key.value for col in table.ordered_columns] == ["topic", "status"]
        app.query_one("#lib-filter", Input).value = "missing title"
        await pilot.pause()
        assert "No jobs match these filters." == static_text(app, "#lib-state")
        assert not table.display and not table.show_cursor and not table.row_count
        await pilot.press("enter")
        assert not isinstance(app.screen, JobScreen)


async def test_library_pagination_uses_oldest_loaded_date(tmp_path):
    client = FakeClient()
    older_jobs = [make_job(f"Video {offset}", minutes=offset) for offset in range(55)]
    client.jobs_by_id = {job["id"]: job for job in older_jobs}
    app = make_app(tmp_path, client)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("library")
        await settle(pilot)
        table = app.query_one("#lib-table", DataTable)
        more = app.query_one("#lib-more", Button)
        assert table.row_count == 50 and more.display and not more.disabled
        await pilot.click("#lib-more")
        await settle(pilot)
        assert table.row_count == 55 and not more.display
        assert "55 jobs" in static_text(app, "#lib-summary")


@pytest.mark.parametrize("size", [(32, 24), (120, 30)])
async def test_library_full_page_fits_terminal_width_and_pages_with_keyboard(tmp_path, size):
    client = FakeClient()
    jobs = [
        make_job(f"A long video title that exceeds the available width of the topic column {offset}", minutes=offset)
        for offset in range(55)
    ]
    client.jobs_by_id = {job["id"]: job for job in jobs}
    app = make_app(tmp_path, client)
    async with app.run_test(size=size) as pilot:
        app.action_section("library")
        await settle(pilot)
        view = app.query_one("#library")
        table = app.query_one("#lib-table", DataTable)
        more = app.query_one("#lib-more", Button)
        assert table.row_count == 50 and table.show_vertical_scrollbar
        assert not table.show_horizontal_scrollbar
        assert not view.show_vertical_scrollbar
        assert view.scrollable_content_region.contains_region(more.region)

        app.query_one("#lib-status", Select).focus()
        await pilot.press("tab")
        assert more.has_focus
        await pilot.press("enter")
        await settle(pilot)
        assert table.row_count == 55 and not more.display


@pytest.mark.parametrize(
    ("status", "message"), [(401, "Sign in from Account"), (503, "Could not load jobs. Press r to retry.")]
)
async def test_library_error(tmp_path, status, message):
    app = make_app(tmp_path, FakeClient(fail={"jobs": ClientError(f"HTTP {status}: request rejected", status=status)}))
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("library")
        await settle(pilot)
        assert app.query_one("#lib-table", DataTable).row_count == 0
        assert message in static_text(app, "#lib-state")
        assert any(str(status) in n for n in notes(app))


# ---------------------------------------------------------------- batches


async def test_batch_create_and_watch(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("batches")
        await settle(pilot)
        app.query_one("#batch-name", Input).value = "ocean week"
        await pilot.click("#batch-create")
        await settle(pilot)
        view = app.query_one("#batches")
        assert len(view.batch["jobs"]) == 3
        await until(pilot, lambda: view.batch["counts"].get("succeeded") == 3)
        await settle(pilot)
        assert view.timer is None
        summary = rendered(app, "#batch-summary")
        assert "ocean week" in summary and "finished" in summary and "100%" in summary
        table = app.query_one("#batch-table", DataTable)
        assert table.row_count == 3
        view.load(force=True)
        await settle(pilot)
        table.focus()
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)


async def test_batch_open_by_id_and_errors(tmp_path):
    fc = FakeClient()
    existing = fc.create_batch("old", ["stuck one", "stuck two"])
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("batches")
        await settle(pilot)
        view = app.query_one("#batches")
        view.fetch()
        app.query_one("#batch-topics", TextArea).text = "  \n"
        await pilot.click("#batch-create")
        await settle(pilot)
        assert any("at least one topic" in n for n in notes(app))
        field = app.query_one("#batch-id", Input)
        field.value = "nope"
        field.focus()
        await pilot.press("enter")
        await settle(pilot)
        assert any("Not found (404)" in n for n in notes(app))
        field.value = existing["id"]
        await pilot.press("enter")
        await settle(pilot)
        assert view.batch["id"] == existing["id"] and view.timer is not None
        fc.fail["batch"] = httpx.ConnectError("x")
        await pilot.pause(0.1)
        await settle(pilot)
        assert view.batch["name"] == "old"
        fc.fail["create_batch"] = ClientError("HTTP 429: these jobs would exceed the monthly render quota", status=429)
        app.query_one("#batch-topics", TextArea).text = "one\ntwo"
        await pilot.click("#batch-create")
        await settle(pilot)
        assert any("would exceed" in n for n in notes(app))


# ---------------------------------------------------------------- experiments


async def test_experiment_create_record_and_winner(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("experiments")
        await settle(pilot)
        await pilot.click("#obs-record")
        await settle(pilot)
        assert any("Create or open an experiment" in n for n in notes(app))
        app.query_one("#exp-topic", Input).value = "Why cats purr"
        await pilot.click("#exp-create")
        await settle(pilot)
        view = app.query_one("#experiments")
        assert view.experiment and app.query_one("#exp-id", Input).value == view.experiment["id"]
        assert "needs >= 100 impressions" in rendered(app, "#exp-results")
        await pilot.click("#obs-record")
        await settle(pilot)
        assert any("Fill impressions" in n for n in notes(app))
        for variant, views in (("A", 60), ("B", 30)):
            app.query_one("#obs-variant", Select).value = variant
            app.query_one("#obs-impressions", Input).value = "200"
            app.query_one("#obs-views", Input).value = str(views)
            app.query_one("#obs-watch", Input).value = "300.5"
            app.query_one("#obs-likes", Input).value = "4"
            await pilot.click("#obs-record")
            await settle(pilot)
        results = rendered(app, "#exp-results")
        assert "Winner: A" in results and "p = 0.0020" in results and "significant" in results
        assert "30.0%" in results and "View rate by variant" in results
        view.load(force=True)
        await settle(pilot)
        assert fc.calls[-1] == "experiment"


async def test_experiment_open_and_errors(tmp_path):
    fc = FakeClient()
    exp = fc.create_experiment("Saved one", ["bold", "minimal"])
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("experiments")
        await settle(pilot)
        field = app.query_one("#exp-id", Input)
        field.value = exp["id"]
        field.focus()
        await pilot.press("enter")
        await settle(pilot)
        assert "Saved one" in rendered(app, "#exp-results")
        field.value = "missing"
        await pilot.press("enter")
        await settle(pilot)
        assert any("Not found (404)" in n for n in notes(app))
        app.query_one("#exp-templates", Input).value = "bold"
        await pilot.click("#exp-create")
        await settle(pilot)
        assert any("Invalid input (422)" in n for n in notes(app))
        fc.fail["record_observation"] = ClientError("HTTP 422: views must be <= impressions", status=422)
        for name, value in (("#obs-impressions", "1"), ("#obs-views", "5"), ("#obs-watch", "1")):
            app.query_one(name, Input).value = value
        await pilot.click("#obs-record")
        await settle(pilot)
        assert any("views must be <= impressions" in n for n in notes(app))
        fc.fail["experiment"] = httpx.ConnectError("x")
        app.query_one("#experiments").reload()
        await settle(pilot)
        assert any("Cannot reach" in n for n in notes(app))


# ---------------------------------------------------------------- analytics, templates


async def test_analytics_kpis_and_charts(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("analytics")
        await settle(pilot)
        kpis = rendered(app, "#an-kpis")
        assert "42" in kpis and "95%" in kpis and "batch jobs" in kpis
        by = rendered(app, "#an-templates")
        assert "bold" in by and "█" in by and "900s" in by
        assert "Jobs per day" in rendered(app, "#an-daily")
        app.query_one("#an-days", Select).value = 7
        await settle(pilot)
        assert len([c for c in fc.calls if c == "analytics"]) >= 2
    app = make_app(tmp_path, FakeClient(fail={"analytics": ClientError("HTTP 422: days out of range", status=422)}))
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("analytics")
        await settle(pilot)
        assert any("Invalid input" in n for n in notes(app))


async def test_templates_gallery(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("templates")
        await settle(pilot)
        gallery = rendered(app, "#tpl-gallery")
        assert "Bold" in gallery and "★ Minimal" in gallery and "recommended for your account" in gallery
    app = make_app(tmp_path, FakeClient(fail={"recommendation": httpx.ConnectError("x")}))
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("templates")
        await settle(pilot)
        assert "★" not in rendered(app, "#tpl-gallery")
    app = make_app(tmp_path, FakeClient(fail={"templates": httpx.ConnectError("x")}))
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("templates")
        await settle(pilot)
        assert "loading" in rendered(app, "#tpl-gallery")


# ---------------------------------------------------------------- account


async def test_account_updates_after_delayed_status_response(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class SlowAccount(FakeClient):
        def account(self):
            entered.set()
            if not release.wait(timeout=10):
                raise TimeoutError("account response was not released")
            return super().account()

    app = make_app(tmp_path, SlowAccount())
    async with app.run_test(size=SIZE) as pilot:
        try:
            app.action_section("account")
            await until(pilot, entered.is_set)
            assert "pro" not in rendered(app, "#acct-current")
            app.query_one("#acct-url", Input).value = ""
        finally:
            release.set()
        await settle(pilot)
        assert "pro" in rendered(app, "#acct-current")
        assert app.query_one("#acct-url", Input).value == ""
        app.action_section("templates")
        app.account_info = {**app.account_info, "plan": "premium"}
        app.update_header()
        app.action_section("account")
        assert "premium" in rendered(app, "#acct-current")
        assert app.query_one("#acct-url", Input).value == ""


@pytest.mark.parametrize("unauthorized", [False, True])
async def test_account_ignores_old_response_after_logout(tmp_path, unauthorized):
    entered = threading.Event()
    release = threading.Event()

    class SlowAccount(FakeClient):
        def account(self):
            entered.set()
            if not release.wait(timeout=10):
                raise TimeoutError("account response was not released")
            if unauthorized:
                raise ClientError("HTTP 401: invalid API key", status=401)
            return super().account()

    app = make_app(tmp_path, SlowAccount())
    async with app.run_test(size=SIZE) as pilot:
        try:
            app.action_section("account")
            await until(pilot, entered.is_set)
            app.set_client(None)
        finally:
            release.set()
        await settle(pilot)
        assert app.account_info is None and app.api_status == "logged out"
        assert "pro" not in rendered(app, "#acct-current")


async def test_account_ignores_old_dashboard_response_after_switch(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    calls = 0

    class OldAccount(FakeClient):
        def account(self):
            nonlocal calls
            with lock:
                calls += 1
                if calls == 2:
                    entered.set()
            if not release.wait(timeout=10):
                raise TimeoutError("account response was not released")
            return {**super().account(), "name": "Old account", "plan": "old-plan"}

    class NewAccount(FakeClient):
        def account(self):
            return {**super().account(), "name": "New account", "plan": "new-plan"}

    app = make_app(tmp_path, OldAccount())
    async with app.run_test(size=SIZE) as pilot:
        try:
            app.action_section("account")
            await until(pilot, entered.is_set)
            app.set_client(NewAccount())
            await until(pilot, lambda: (app.account_info or {}).get("name") == "New account")
        finally:
            release.set()
        await settle(pilot)
        current = rendered(app, "#acct-current")
        assert "New account" in current and "new-plan" in current
        assert "Old account" not in current and "old-plan" not in current


async def test_account_shows_masked_key_and_switches_server(tmp_path):
    made = []

    def factory(cfg):
        made.append(cfg)
        return FakeClient(cfg.url, cfg.api_key)

    app = make_app(tmp_path, client_factory=factory)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("account")
        await settle(pilot)
        current = rendered(app, "#acct-current")
        assert "vs_fa…7890" in current and "vs_fake_key_1234567890" not in current and "pro" in current
        await pilot.click("#acct-prod")
        assert app.query_one("#acct-url", Input).value == "https://studio.aividio.com"
        await pilot.click("#acct-local")
        assert app.query_one("#acct-url", Input).value == "http://localhost:8080"
        app.query_one("#acct-key", Input).value = "vs_new_key_abcdefghij"
        await pilot.click("#acct-save")
        await settle(pilot)
        assert made[-1] == ClientConfig("http://localhost:8080", "vs_new_key_abcdefghij")
        saved = json.loads(client_mod.CONFIG_PATH.read_text())
        assert saved == {"url": "http://localhost:8080", "api_key": "vs_new_key_abcdefghij"}
        assert app.client.cfg.url == "http://localhost:8080" and app.query_one("#acct-key", Input).value == ""
        assert any("Logged in to http://localhost:8080" in n for n in notes(app))
        app.query_one("#acct-url", Input).value = "localhost"
        await pilot.click("#acct-save")
        await settle(pilot)
        assert any("http(s) server URL" in n for n in notes(app))


async def test_account_save_works_on_a_server_without_account_route(tmp_path):
    def factory(cfg):
        return FakeClient(cfg.url, cfg.api_key, fail={"account": ClientError("HTTP 404: Not Found", status=404)})

    app = make_app(tmp_path, client_factory=factory)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("account")
        await settle(pilot)
        await pilot.click("#acct-prod")
        app.query_one("#acct-key", Input).value = "vs_prod_key_abcdefghij"
        await pilot.click("#acct-save")
        await settle(pilot)
        assert json.loads(client_mod.CONFIG_PATH.read_text())["url"] == "https://studio.aividio.com"
        assert app.client.cfg.url == "https://studio.aividio.com"


async def test_account_save_rejects_bad_key_and_unsaved_config(tmp_path, monkeypatch):
    def factory(cfg):
        return FakeClient(cfg.url, cfg.api_key, fail={"jobs": ClientError("HTTP 401: invalid API key", status=401)})

    app = make_app(tmp_path, client_factory=factory)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("account")
        await settle(pilot)
        app.query_one("#acct-key", Input).value = "vs_bad"
        await pilot.click("#acct-save")
        await settle(pilot)
        assert not client_mod.CONFIG_PATH.exists() and app.client.cfg.api_key == "vs_fake_key_1234567890"

    def broken_save(self):
        raise PermissionError("read-only")

    monkeypatch.setattr(ClientConfig, "save", broken_save)
    app = make_app(tmp_path, client_factory=lambda cfg: FakeClient(cfg.url, cfg.api_key))
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("account")
        await settle(pilot)
        await pilot.click("#acct-save")
        await settle(pilot)
        assert any("Could not save the config" in n for n in notes(app))


async def test_logout_removes_key(tmp_path):
    ClientConfig("http://fake:8080", "vs_fake_key_1234567890").save()
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("account")
        await settle(pilot)
        await pilot.click("#acct-logout")
        await pilot.pause()
        await pilot.click("#no")
        await pilot.pause()
        assert app.client is not None
        await pilot.click("#acct-logout")
        await pilot.pause()
        await pilot.click("#yes")
        await settle(pilot)
        assert app.client is None
        assert json.loads(client_mod.CONFIG_PATH.read_text()) == {"url": "http://fake:8080", "api_key": ""}
        assert "not logged in" in rendered(app, "#acct-current")
        with pytest.raises(ClientError, match="not logged in"):
            ClientConfig.load()


async def test_logout_reports_unwritable_config(tmp_path, monkeypatch):
    ClientConfig("http://fake:8080", "k").save()

    def broken_save(self):
        raise PermissionError("read-only")

    monkeypatch.setattr(ClientConfig, "save", broken_save)
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("account")
        await settle(pilot)
        await pilot.click("#acct-logout")
        await pilot.pause()
        await pilot.click("#yes")
        await settle(pilot)
        assert app.client is not None and any("Could not update the config" in n for n in notes(app))


# ---------------------------------------------------------------- doctor


async def test_doctor_table(tmp_path, monkeypatch):
    monkeypatch.setattr("video_studio.menu.logic.shutil.which", lambda name: None)
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("doctor")
        await settle(pilot)
        table = app.query_one("#doc-table", DataTable)
        assert table.row_count == 8
        results = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
        assert results.count(" PASS ") == 6 and results.count(" FAIL ") == 2
        assert "6/8 passed" in static_text(app, "#doc-summary")
        await pilot.click("#doc-run")
        await settle(pilot)
        assert table.row_count == 8


# ---------------------------------------------------------------- entry points


async def test_cli_opens_menu_without_command(monkeypatch):
    from video_studio import cli
    from video_studio.menu import app as app_mod

    seen = []
    monkeypatch.setattr(app_mod, "run", lambda no_color=False: seen.append(no_color) or 0)
    monkeypatch.delenv("NO_COLOR", raising=False)
    from video_studio import cli_output

    # Without a terminal, bare `video-studio` prints help instead of opening the menu (agents and pipes).
    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: False)
    assert cli.main([]) == 0
    assert seen == []
    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: True)
    assert cli.main([]) == 0
    assert cli.main(["menu"]) == 0
    assert cli.main(["--no-color", "menu"]) == 0
    assert seen == [False, False, True]
    import os

    assert os.environ.pop("NO_COLOR") == "1"


async def test_run_sets_no_color(monkeypatch):
    from video_studio.menu import app as app_mod

    ran = []
    monkeypatch.setattr(app_mod.StudioApp, "run", lambda self: ran.append(self))
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert app_mod.run(no_color=True) == 0
    import os

    assert os.environ.pop("NO_COLOR") == "1" and len(ran) == 1


async def test_no_color_env_renders_monochrome(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    app = make_app(tmp_path)
    assert app.no_color
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app.query_one("#views").current == "dashboard"


# ---------------------------------------------------------------- create: voice picker


async def test_create_with_voice_speed_and_preview(tmp_path, monkeypatch):
    played = []
    monkeypatch.setattr(screens, "open_in_player", lambda path: played.append(path))
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        select = app.query_one("#voice", Select)
        assert not select.disabled and "2 voices installed" in static_text(app, "#voice-detail")
        assert app.query_one("#preview-voice", Button).disabled
        select.value = "bm_george"
        await settle(pilot)
        assert not app.query_one("#preview-voice", Button).disabled
        app.query_one("#create").preview_voice()
        await settle(pilot)
        assert "voice_preview:bm_george" in fc.calls
        assert played and played[0].name == "bm_george.wav" and played[0].read_bytes().startswith(b"RIFF")
        app.query_one("#speed", Input).value = "1.2"
        app.query_one("#topic", Input).value = "How tides work"
        await pilot.click("#submit")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, JobScreen)
        assert fc.jobs_by_id[screen.job_id]["options"] == {"voice": "bm_george", "speed": 1.2}


@pytest.mark.parametrize("size", [(100, 24), (120, 30), SIZE])
async def test_render_button_is_on_screen_at_any_terminal_height(tmp_path, size):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=size) as pilot:
        app.action_section("create")
        await settle(pilot)
        app.query_one("#visuals", Select).value = "stock"  # adds a detail line to the form
        await settle(pilot)
        button = app.query_one("#submit", Button).region
        assert button.height > 0 and button.bottom <= size[1]
        app.query_one("#topic", Input).value = "How tides work"
        await pilot.click("#submit")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)


async def test_create_rejects_bad_speed_and_survives_missing_voices(tmp_path):
    fc = FakeClient(fail={"voices": ClientError("HTTP 503: voices file unreadable", status=503)})
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        assert app.query_one("#voice", Select).disabled
        assert "default voice" in static_text(app, "#voice-detail")
        app.query_one("#topic", Input).value = "How tides work"
        for bad, msg in (("fast", "must be a number"), ("1.5", "between 0.7 and 1.3")):
            app.query_one("#speed", Input).value = bad
            await pilot.click("#submit")
            await settle(pilot)
            assert any(msg in n for n in notes(app))
            assert not isinstance(app.screen, JobScreen)
        app.query_one("#speed", Input).value = ""
        await pilot.click("#submit")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)
        assert fc.jobs_by_id[app.screen.job_id]["options"] is None


# ---------------------------------------------------------------- create: caption style


async def test_create_with_caption_style_and_font(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        assert "always on" in static_text(app, "#caption-detail")
        app.query_one("#caption-style", Select).value = "neon"
        await settle(pilot)
        assert "violet outline" in static_text(app, "#caption-detail")
        font = app.query_one("#caption-font", Select)
        assert not font.disabled
        font.value = "font-1"
        app.query_one("#topic", Input).value = "How tides work"
        await pilot.click("#submit")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)
        assert fc.jobs_by_id[app.screen.job_id]["options"] == {"caption_style": "neon", "caption_font": "font-1"}


async def test_create_without_caption_choice_sends_nothing_and_survives_errors(tmp_path):
    fc = FakeClient(fail={"caption_styles": ClientError("HTTP 503: down", status=503)})
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        app.query_one("#topic", Input).value = "How tides work"
        await pilot.click("#submit")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)
        assert fc.jobs_by_id[app.screen.job_id]["options"] is None


# ---------------------------------------------------------------- create: visuals


async def test_create_with_stock_visuals_shows_cost_note(tmp_path):
    fc = FakeClient()
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        assert "AI images: paid" in static_text(app, "#visuals-detail")  # the server default and its cost
        app.query_one("#visuals", Select).value = "stock"
        await settle(pilot)
        assert "no paid media calls" in static_text(app, "#visuals-detail")
        app.query_one("#topic", Input).value = "How tides work"
        await pilot.click("#submit")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)
        assert fc.jobs_by_id[app.screen.job_id]["options"] == {"visuals": "stock"}


async def test_create_visuals_unavailable_keeps_server_default(tmp_path):
    fc = FakeClient(fail={"visuals": ClientError("HTTP 503: down", status=503)})
    app = make_app(tmp_path, fc)
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        assert "server's default" in static_text(app, "#visuals-detail")
        app.query_one("#topic", Input).value = "How tides work"
        await pilot.click("#submit")
        await settle(pilot)
        assert isinstance(app.screen, JobScreen)
        assert fc.jobs_by_id[app.screen.job_id]["options"] is None


@pytest.mark.parametrize("size", [(124, 36), (62, 26)])
async def test_production_receipts_keyboard_and_resize(tmp_path, size):
    run = tmp_path / "Episode one"
    run.mkdir()
    ledger = {
        "episode": "railway time",
        "calls": [
            {
                "stage": "research",
                "status": "metered",
                "usage": {"prompt_tokens": 501, "completion_tokens": 82, "cost_usd": 0.000105},
            },
            {"stage": "script", "status": "unconfirmed"},
        ],
    }
    (run / "agent-costs.json").write_text(json.dumps(ledger))
    app = StudioApp(auto_connect=False)
    async with app.run_test(size=size) as pilot:
        await pilot.press("f2")
        nav = app.query_one("#nav", OptionList)
        assert nav.display and app.focused is nav
        nav.highlighted = nav.get_option_index("production")
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#views").current == "production"
        assert app.query_one("#sidebar").display is (size[0] >= 84)
        app.query_one("#episode-folder", Input).value = str(run)
        await pilot.click("#open-receipt")
        await settle(pilot)
        text = rendered(app, "#receipt-output")
        assert all(word in text for word in ("railway time", "Video research", "$0.000105", "Receipt pending", "501"))
        assert "unconfirmed" in text
        damaged = {
            "stages": {"research": {"status": "complete", "attempts": [{"usage": [ledger["calls"][0]["usage"]]}]}}
        }
        (run / "checkpoint.json").write_text(json.dumps(damaged))
        (run / "agent-costs.json").write_text(json.dumps({"episode": "railway time", "calls": []}))
        app.action_refresh()
        await settle(pilot)
        assert "cost report disagree" in rendered(app, "#receipt-output")
        assert "$0" not in rendered(app, "#receipt-output")
        await pilot.resize_terminal(54, 23)
        await pilot.press("f2")
        await pilot.pause()
        assert app.query_one("#sidebar").display and not app.query_one("#views").display
        await pilot.press("f2")
        await pilot.pause()
        assert not app.query_one("#sidebar").display and app.query_one("#views").display


async def test_plan_form_dispatches_real_cli_arguments(tmp_path, monkeypatch):
    from video_studio.menu import production

    called = []

    class Process:
        returncode = 0

        async def communicate(self):
            return b"{}", b""

    async def spawn(*args, **kw):
        called.append(args)
        return Process()

    monkeypatch.setattr(production.asyncio, "create_subprocess_exec", spawn)
    app = make_app(tmp_path)
    async with app.run_test(size=(100, 45)) as pilot:
        await pilot.press("0")
        tabs = app.query_one("#production TabbedContent")
        tabs.active = "production-plan"
        await pilot.pause()
        folder = tmp_path / "ep one"
        app.query_one("#episode-folder", Input).value = str(folder)
        await pilot.click("#episode-run")
        assert not called and "Select a file" in rendered(app, "#episode-status")
        sources = []
        for field in ("brief", "observations"):
            path = tmp_path / (field + " with space.json")
            path.write_text("{}")
            sources.append(str(path))
            app.query_one(f"#episode-{field}", Input).value = str(path)
        app.query_one("#episode-run", Button).focus()
        await pilot.pause(0.35)
        await pilot.press("enter")
        await settle(pilot)
        assert len(called) == 1, rendered(app, "#episode-status")
        assert called[0][:2] == (production.sys.executable, "-m")
        assert called[0][2:] == (
            "video_studio.cli",
            "production",
            "plan",
            *sources,
            str(folder),
            "--provider",
            "openrouter",
            "--model",
            production.DEFAULT_MODEL,
            "--max-usd",
            "0.10",
        )
        assert "Plan saved" in rendered(app, "#episode-status")


async def test_delayed_templates_response_after_gallery_unmount(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class SlowRecommendation(FakeClient):
        def recommendation(self):
            entered.set()
            if not release.wait(timeout=10):
                raise TimeoutError("test did not release the recommendation")
            return super().recommendation()

    app = make_app(tmp_path, SlowRecommendation())
    async with app.run_test(size=SIZE) as pilot:
        try:
            app.action_section("templates")
            await until(pilot, entered.is_set)
            await app.query_one("#templates").remove_children()
        finally:
            release.set()
        await settle(pilot)


async def test_delayed_plan_after_production_controls_unmount(tmp_path, monkeypatch):
    from video_studio.menu import production

    started, finish = asyncio.Event(), asyncio.Event()

    class Process:
        returncode = 0

        async def communicate(self):
            started.set()
            await finish.wait()
            return b"{}", b""

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(production.asyncio, "create_subprocess_exec", spawn)
    app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        view = app.query_one("#production")
        worker = view.run_plan([])
        try:
            await asyncio.wait_for(started.wait(), 5)
            await view.remove_children()
        finally:
            finish.set()
        await worker.wait()
        await settle(pilot)


@pytest.mark.parametrize("switch_account", [False, True])
async def test_create_ignores_delayed_catalog_after_account_change(tmp_path, switch_account):
    entered, release = threading.Event(), threading.Event()
    delay = threading.Event()
    old_font_calls = []

    class OldClient(FakeClient):
        def voices(self):
            if delay.is_set():
                entered.set()
                if not release.wait(timeout=10):
                    raise TimeoutError("test did not release voice catalog")
            return super().voices()

        def caption_fonts(self):
            old_font_calls.append("fonts")
            return [{"id": "old-font", "name": "Private old font", "format": "ttf"}]

    class NewClient(FakeClient):
        def caption_fonts(self):
            return [{"id": "new-font", "name": "Private new font", "format": "ttf"}]

    app = make_app(tmp_path, OldClient())
    async with app.run_test(size=SIZE) as pilot:
        app.action_section("create")
        await settle(pilot)
        form = app.query_one("#create")
        font = form.query_one("#caption-font", Select)
        font.value = "old-font"
        form.query_one("#caption-style", Select).value = "neon"
        assert form.selected_caption()["caption_font"] == "old-font"
        delay.set()
        form.load(force=True)
        try:
            await until(pilot, entered.is_set)
            app.set_client(NewClient() if switch_account else None)
            assert form.selected_caption() == {}
        finally:
            release.set()
        await settle(pilot)
        assert old_font_calls == ["fonts"]
        assert font.value is Select.NULL
        if switch_account:
            assert not font.disabled
            font.value = "new-font"
        else:
            assert font.disabled and not form.templates and not form.voices
