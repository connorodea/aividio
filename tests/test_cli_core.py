import contextlib
import json
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from video_studio import cli, tui


def _ok_job(job_id="job-123", status="succeeded", progress=1.0, error=None, detail=None):
    return {
        "id": job_id,
        "topic": "How bees make honey",
        "template": "bold",
        "status": status,
        "stage": "render",
        "progress": progress,
        "error": error,
        "detail": detail,
        "created_at": "2025-01-01T00:00:00",
        "result": {
            "title": "Honey",
            "width": 1080,
            "height": 1920,
            "duration_ms": 10000,
            "video_codec": "h264",
            "audio_codec": "aac",
            "scenes": 2,
            "captions": 1,
            "size_bytes": 1_000_000,
            "sha256": "ab" * 32,
        },
    }


def _fake_files(job_id):
    return {
        "output.mp4": "http://x/f/output.mp4",
        "timeline.json": "http://x/f/timeline.json",
        "captions.srt": "http://x/f/captions.srt",
    }


TIMELINE = {"duration_ms": 10000, "items": []}
SRT = "1\n00:00:00,000 --> 00:00:01,000\nhi\n"

FAKE_CONTENT = {
    "timeline.json": json.dumps(TIMELINE).encode(),
    "output.mp4": b"\x00\x00mp4",
    "captions.srt": SRT.encode(),
}


class FakeClient:
    def __init__(self, job=None, jobs_list=None, fail=None, health=None):
        self.cfg = type("C", (), {"url": "http://testserver"})()
        self._job, self._jobs, self._fail, self._health = job, jobs_list or [], fail, health
        self.calls = []

    def health(self):
        self.calls.append("health")
        if self._fail == "health":
            raise __import__("video_studio.client", fromlist=["ClientError"]).ClientError("boom")
        return self._health or {"status": "ok"}

    def jobs(self, limit=20):
        self.calls.append(("jobs", limit))
        return self._jobs

    def job(self, job_id):
        self.calls.append(("job", job_id))
        return self._job

    def create_job(self, topic, key=None, template="bold"):
        self.calls.append(("create", topic, key, template))
        return _ok_job("job-abc", status="queued", progress=0.0)

    def cancel(self, job_id):
        self.calls.append(("cancel", job_id))
        return {"id": job_id, "status": "cancelled"}

    def files(self, job_id):
        return _fake_files(job_id)

    def download(self, url, dest: Path):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(FAKE_CONTENT.get(Path(url).name, b"x"))
        return dest


@pytest.fixture
def plain_console(monkeypatch):
    c = Console(width=100, color_system=None, force_terminal=False)
    monkeypatch.setattr(cli, "_console", lambda: c)
    return c


@pytest.fixture
def fake_client_factory(plain_console, monkeypatch):
    holders = {}

    def _install(client):
        holders["client"] = client
        monkeypatch.setattr(cli, "_client", lambda: client)

    return _install


def test_jobs_lists_rows(fake_client_factory, capsys):
    fake_client_factory(
        FakeClient(
            jobs_list=[
                {
                    "id": "abcdefgh",
                    "status": "succeeded",
                    "progress": 1.0,
                    "topic": "cats",
                    "created_at": "2025-01-01T12:00:00",
                    "result": {"duration_ms": 5000},
                },
                {
                    "id": "ijklmnop",
                    "status": "failed",
                    "progress": 0.2,
                    "topic": "dogs",
                    "created_at": "2025-01-02T12:00:00",
                    "result": None,
                },
            ]
        )
    )
    assert cli.main(["jobs", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "Jobs (2)" in out and "succeeded" in out and "failed" in out and "cats" in out
    assert "abcdefgh" in out and "5.0s" in out and "2025-01-01 12:00:00" in out and "20%" in out


def test_jobs_passes_limit(fake_client_factory, plain_console, monkeypatch):
    calls = []

    class C(FakeClient):
        def jobs(self, limit=20):
            calls.append(limit)
            return []

    fake_client_factory(C())
    assert cli.main(["jobs", "--limit", "3"]) == 0
    assert calls == [3]


def test_cancel(plain_console, monkeypatch, capsys):
    class C(FakeClient):
        def cancel(self, job_id):
            self.calls = [("cancel", job_id)]
            return {"id": "cancel-me-123", "status": "cancelled"}

    c = C()
    monkeypatch.setattr(cli, "_client", lambda: c)
    assert cli.main(["cancel", "cancel-me-123"]) == 0
    assert "job cancel-m -> cancelled" in capsys.readouterr().out  # ids are shortened to 8 characters
    assert c.calls == [("cancel", "cancel-me-123")]


def test_watch_succeeded_no_download(fake_client_factory, capsys, monkeypatch):
    monkeypatch.setattr(tui, "waveform", lambda *a, **k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *a, **k: [])
    fake_client_factory(FakeClient(job=_ok_job()))
    assert cli.main(["watch", "job-123"]) == 0
    assert "job-123" in capsys.readouterr().out


def test_watch_failed_returns_one(fake_client_factory, capsys):
    fake_client_factory(FakeClient(job=_ok_job(status="failed", error="render blew up")))
    assert cli.main(["watch", "job-1"]) == 1


def test_show_non_succeeded(fake_client_factory, capsys):
    fake_client_factory(FakeClient(job=_ok_job(status="failed", error="kaboom")))
    assert cli.main(["show", "job-9"]) == 1
    out = capsys.readouterr().out
    assert "failed" in out and "kaboom" in out


def test_show_succeeded_reports(fake_client_factory, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(tui, "waveform", lambda *a, **k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *a, **k: [])
    fake_client_factory(FakeClient(job=_ok_job()))
    rc = cli.main(["show", "job-123", "--out", str(tmp_path / "out")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "1080×1920" in out
    assert (tmp_path / "out").exists()


def test_make_happy_and_failed(fake_client_factory, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(tui, "waveform", lambda *a, **k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *a, **k: [])
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    c = FakeClient(job=_ok_job("job-abc"))
    fake_client_factory(c)
    assert (
        cli.main(
            ["make", "How bees make honey", "--out", str(tmp_path), "--idempotency-key", "k1", "--template", "calm"]
        )
        == 0
    )
    assert ("create", "How bees make honey", "k1", "calm") in c.calls
    out = capsys.readouterr().out
    assert "created job job-abc with template bold" in out
    assert (tmp_path / "job-abc-how-bees-make-honey" / "output.mp4").read_bytes() == FAKE_CONTENT["output.mp4"]

    class Fail(FakeClient):
        def create_job(self, topic, key=None, template="bold"):
            self.calls.append(("create", topic, key, template))
            return _ok_job("job-x", status="queued", progress=0.0)

    fc = Fail(job=_ok_job("job-x", status="failed", error="no audio"))
    fake_client_factory(fc)
    assert cli.main(["make", "topic"]) == 1
    assert "failed" in capsys.readouterr().out


def test_make_script_file_markup_is_checked_before_creating(fake_client_factory, tmp_path):
    c = FakeClient(job=_ok_job("job-abc"))
    fake_client_factory(c)
    bad = tmp_path / "bad.txt"
    bad.write_text("The moon pulls on the ocean.\n\n[never closed. That pull makes a bulge.", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"script file: scene 2: \[ is never closed"):
        cli.main(["make", "Tides", "--script-file", str(bad)])
    assert c.calls == []


def test_login_success(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", tmp_path / "cfg.json")

    class FakeHTTPClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def health(self):
            return {"status": "ok"}

        def jobs(self, limit=1):
            return []

    monkeypatch.setattr("video_studio.client.Client", FakeHTTPClient)
    assert cli.main(["login", "--url", "http://testserver/", "--key", "vs_k"]) == 0
    out = capsys.readouterr().out
    assert "logged in" in out and "http://testserver" in out
    saved = json.loads((tmp_path / "cfg.json").read_text())
    assert saved["api_key"] == "vs_k" and saved["url"] == "http://testserver"


def test_login_failure_prints_message(tmp_path, monkeypatch, capsys):
    from video_studio.client import ClientError

    class Bad:
        def __init__(self, cfg):
            pass

        def health(self):
            raise ClientError("HTTP 401: nope")

    monkeypatch.setattr("video_studio.client.Client", Bad)
    rc = cli.main(["login", "--url", "http://testserver", "--key", "vs_k"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "login failed" in out and "HTTP 401" in out
    assert not (tmp_path / "cfg.json").exists()


def test_render_command(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr("video_studio.config.get_settings", lambda: object())
    monkeypatch.setattr("video_studio.pipeline.build_providers", lambda s: None)

    def fake_run(topic, out, providers, settings, on_stage=None, captions=None):
        seen.update(topic=topic, out=out, captions=captions)
        return {"scenes": 2, "duration_ms": 1000}

    monkeypatch.setattr("video_studio.pipeline.run_pipeline", fake_run)
    assert cli.main(["render", "bees", "--out", "videos/bees"]) == 0
    assert seen["topic"] == "bees" and str(seen["out"]).endswith("bees") and seen["captions"] is None
    out = capsys.readouterr().out
    assert '"scenes": 2' in out


def test_render_generic_error_propagates(monkeypatch):
    monkeypatch.setattr("video_studio.config.get_settings", lambda: object())
    monkeypatch.setattr("video_studio.pipeline.build_providers", lambda s: None)
    monkeypatch.setattr(
        "video_studio.pipeline.run_pipeline", lambda *a, **k: (_ for _ in ()).throw(ValueError("disk full"))
    )
    with pytest.raises(ValueError, match="disk full"):
        cli.main(["render", "bees", "--out", "o"])


def test_create_tenant(monkeypatch, capsys):
    class Tenant:
        id = "aaaaaaaa-bbbb"

    @contextlib.contextmanager
    def fake_scope():
        yield object()

    monkeypatch.setattr("video_studio.db.session_scope", fake_scope)
    monkeypatch.setattr("video_studio.db.create_tenant", lambda db, name, plan: (Tenant(), f"vs_{name}_{plan}"))
    assert cli.main(["create-tenant", "acme", "--plan", "pro"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["tenant_id"] == "aaaaaaaa-bbbb" and data["api_key"] == "vs_acme_pro"


def _patch_demo_guts(monkeypatch):
    monkeypatch.setattr(tui, "waveform", lambda *a, **k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *a, **k: [])
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        "video_studio.render.probe",
        lambda path: {
            "format": {"duration": "10.0"},
            "streams": [
                {"codec_type": "video", "width": 1080, "height": 1920, "codec_name": "h264"},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        },
    )
    from video_studio.timeline import Timeline

    monkeypatch.setattr(Timeline, "model_validate_json", staticmethod(lambda data: None))

    def fake_get(url, **kw):
        # the demo forges the signed link by swapping its last 3 characters; an API call with a bad key gets 401
        forged = url.startswith("http://x/f/") and url.endswith("AAA")
        return type("R", (), {"status_code": 403 if forged else 401})()

    monkeypatch.setattr(httpx, "get", fake_get)


def test_demo_all_pass(fake_client_factory, capsys, monkeypatch, tmp_path):
    _patch_demo_guts(monkeypatch)

    class C(FakeClient):
        def job(self, job_id):
            self.calls.append(("job", job_id))
            return _ok_job("job-abc", status="succeeded", progress=1.0)

    fake_client_factory(C())
    assert cli.main(["demo", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") == 11 and "FAIL" not in out
    assert "11/11 passed" in out


@pytest.mark.parametrize("initial_status", ["queued", "running", "succeeded"])
def test_demo_accepts_queued_running_or_succeeded_initial_status(
    fake_client_factory, capsys, monkeypatch, tmp_path, initial_status
):
    _patch_demo_guts(monkeypatch)

    class C(FakeClient):
        def create_job(self, topic, key=None, template="bold"):
            self.calls.append(("create", topic, key, template))
            return _ok_job("job-abc", status=initial_status, progress=1.0 if initial_status == "succeeded" else 0.0)

        def job(self, job_id):
            self.calls.append(("job", job_id))
            return _ok_job("job-abc", status="succeeded", progress=1.0)

    fake_client_factory(C())
    assert cli.main(["--json", "demo", "--out", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    accepted = next(c for c in payload["checks"] if c["name"] == "job accepted")
    assert accepted["ok"] is True


def test_demo_rejects_failed_initial_status(fake_client_factory, capsys, monkeypatch, tmp_path):
    _patch_demo_guts(monkeypatch)

    class C(FakeClient):
        def create_job(self, topic, key=None, template="bold"):
            return _ok_job("job-abc", status="failed", progress=0.0, error="boom")

        def job(self, job_id):
            return _ok_job("job-abc", status="failed", progress=0.0, error="boom")

    fake_client_factory(C())
    assert cli.main(["--json", "demo", "--out", str(tmp_path)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    accepted = next(c for c in payload["checks"] if c["name"] == "job accepted")
    assert accepted["ok"] is False


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("timed out"), httpx.ConnectError("connection refused")])
def test_demo_handles_httpx_transport_errors_without_traceback(fake_client_factory, capsys, exc):
    class C(FakeClient):
        def health(self):
            raise exc

    fake_client_factory(C())
    rc = cli.main(["--json", "demo", "--topic", "x"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload["passed"] is False
    assert any(c["name"] == "no client errors" and not c["ok"] for c in payload["checks"])


def test_demo_client_error_fails(fake_client_factory, capsys):
    class C(FakeClient):
        def health(self):
            raise __import__("video_studio.client", fromlist=["ClientError"]).ClientError("nope")

    fake_client_factory(C())
    rc = cli.main(["demo", "--topic", "x"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "no client errors" in out and "nope" in out
    assert "0/1 passed" in out


def test_main_client_error_is_clean_not_traceback(fake_client_factory, capsys):
    from video_studio.client import ClientError

    class C(FakeClient):
        def job(self, job_id):
            raise ClientError("HTTP 404: no such job")

    fake_client_factory(C())
    rc = cli.main(["show", "missing"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "error: HTTP 404: no such job" in err
    assert "Traceback" not in err


def test_main_no_args_opens_the_interactive_app(monkeypatch):
    from video_studio.menu import app as menu_app

    opened = []
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr(menu_app, "run", lambda no_color=False: opened.append(no_color) or 0)
    assert cli.main([]) == 0
    assert opened == [False]


def test_main_unknown_command_exits():
    with pytest.raises(SystemExit) as exc:
        cli.main(["nope"])
    assert exc.value.code == 2


def test_keyboard_interrupt_returns_130(plain_console, monkeypatch):
    def boom(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_jobs", boom)  # main() binds the handler by global name at call time
    assert cli.main(["jobs"]) == 130


def test_make_passes_caption_options(fake_client_factory, monkeypatch, tmp_path):
    monkeypatch.setattr(tui, "waveform", lambda *a, **k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *a, **k: [])
    seen = {}

    class C(FakeClient):
        def create_job(self, topic, key=None, template="bold", **kw):
            seen.update(kw)
            return _ok_job("job-c")

    fake_client_factory(C(job=_ok_job("job-c")))
    argv = ["make", "Tides", "--out", str(tmp_path), "--caption-style", "neon", "--no-caption-emoji"]
    assert cli.main([*argv, "--caption-font", "f-1"]) == 0
    assert seen == {"caption_style": "neon", "caption_emoji": False, "caption_font": "f-1"}
    seen.clear()
    assert cli.main(["make", "Tides", "--out", str(tmp_path)]) == 0
    assert seen == {}  # nothing sent when no caption flag is given
    with pytest.raises(SystemExit, match="needs --caption-style"):
        cli.main(["make", "Tides", "--caption-emoji"])


def test_caption_styles_and_fonts_commands(fake_client_factory, capsys, tmp_path):
    from tests.caption_font_fixtures import TTF

    calls = []

    class C(FakeClient):
        def caption_styles(self):
            row = {"id": "neon", "name": "Neon", "animation": "highlight", "position": "middle", "box": False}
            return [{**row, "emoji": False, "description": "Glows"}]

        def caption_style_preview(self, style_id, dest):
            calls.append(("preview", style_id))
            return dest

        def caption_fonts(self):
            f = {"id": "f-1", "name": "Blocks", "family": "VS Test Blocks", "format": "ttf", "size_bytes": 4592}
            return [{**f, "license_attestation": "OFL"}]

        def upload_caption_font(self, path, license_attestation, name=""):
            calls.append(("upload", path.name, license_attestation, name))
            return {"id": "f-2", "family": "VS Test Blocks"}

        def delete_caption_font(self, font_id):
            calls.append(("delete", font_id))
            return {"id": font_id, "name": "Blocks"}

    fake_client_factory(C(job=_ok_job()))
    assert cli.main(["caption-styles"]) == 0
    assert "Neon" in capsys.readouterr().out
    assert cli.main(["caption-styles", "--preview", "neon", "--out", str(tmp_path)]) == 0
    assert cli.main(["fonts", "list"]) == 0
    assert "VS Test Blocks" in capsys.readouterr().out
    assert cli.main(["fonts", "upload", str(TTF), "--license", "SIL OFL 1.1"]) == 0
    assert cli.main(["fonts", "delete", "f-1"]) == 0
    assert calls == [("preview", "neon"), ("upload", "VSTestBlocks.ttf", "SIL OFL 1.1", ""), ("delete", "f-1")]
    with pytest.raises(SystemExit):
        cli.main(["fonts", "upload", str(TTF)])  # --license is required


def test_local_render_caption_choice(tmp_path):
    import argparse

    from tests.caption_font_fixtures import TTF

    def ns(**kw):
        return argparse.Namespace(**{"caption_style": None, "caption_emoji": None, "caption_font_file": None, **kw})

    assert cli._local_caption_choice(ns()) is None
    choice = cli._local_caption_choice(ns(caption_style="bounce", caption_font_file=str(TTF)))
    assert choice.style == "bounce" and choice.font_file == TTF and len(choice.font_sha256) == 64
    with pytest.raises(SystemExit, match="unknown caption style"):
        cli._local_caption_choice(ns(caption_style="nope"))
    bad = tmp_path / "bad.ttf"
    bad.write_bytes(b"nope")
    with pytest.raises(SystemExit, match="caption font"):
        cli._local_caption_choice(ns(caption_style="neon", caption_font_file=str(bad)))


def test_channels_commands(fake_client_factory, capsys, tmp_path):
    calls = []
    row = {"id": "c-1", "slug": "ops", "name": "Ops", "version": 2, "youtube_channel_id": None}

    class C(FakeClient):
        def channels(self):
            return [{**row, "credential": {"connected": True}}]

        def channel(self, profile_id):
            return {**row, "config": {"voice": "am_adam"}}

        def create_channel(self, body):
            calls.append(("create", body))
            return {**row, "version": 1}

        def update_channel(self, profile_id, body):
            calls.append(("edit", profile_id, body))
            return row

    cfg = tmp_path / "ops.json"
    cfg.write_text('{"voice": "am_adam", "timezone": "America/Denver"}')
    fake_client_factory(C(job=_ok_job()))
    assert cli.main(["channels", "list"]) == 0
    out = capsys.readouterr().out
    assert "ops" in out and "connected" in out
    assert cli.main(["channels", "show", "c-1"]) == 0
    assert "am_adam" in capsys.readouterr().out
    assert cli.main(["channels", "create", "ops", "--config", str(cfg)]) == 0
    assert cli.main(["channels", "edit", "c-1", "--name", "Ops 2", "--config", str(cfg)]) == 0
    assert calls == [
        ("create", {"slug": "ops", "name": "ops", "config": {"voice": "am_adam", "timezone": "America/Denver"}}),
        ("edit", "c-1", {"name": "Ops 2", "config": {"voice": "am_adam", "timezone": "America/Denver"}}),
    ]


def _pub(**over):
    pub = {
        "id": "p-1",
        "state": "awaiting_review",
        "metadata": {"title": "Rename invoices", "privacy": "private"},
        "metadata_version": 3,
        "artifact_sha256": "ab" * 32,
        "publish_at_local": "2026-11-02T09:00:00-07:00",
        "external_video_id": None,
        "last_error": None,
    }
    return {**pub, **over}


class PubClient(FakeClient):
    def __init__(self, **kw):
        super().__init__(job=_ok_job(), **kw)
        self.pub_calls = []

    def publications(self, channel_id=None, state=None, limit=100):
        self.pub_calls.append(("list", channel_id, state, limit))
        return [_pub(last_error="quota: try later")]

    def publication(self, pub_id):
        self.pub_calls.append(("get", pub_id))
        return _pub(id=pub_id)

    def create_publication(self, body):
        self.pub_calls.append(("create", body))
        return _pub(state="draft")

    def update_publication(self, pub_id, body):
        self.pub_calls.append(("edit", pub_id, body))
        return _pub(metadata_version=4)

    def publication_action(self, pub_id, action, body=None):
        self.pub_calls.append((action, pub_id, body))
        if action == "cancel":
            return {"publication": _pub(state="canceled"), "note": "canceled before upload; nothing was sent"}
        if action == "approve":
            return _pub(state="approved")
        if action == "resolve":
            return _pub(state="published", external_video_id=(body or {}).get("video_id"))
        return _pub()


def test_publications_list_show_create_edit(fake_client_factory, capsys):
    c = PubClient()
    fake_client_factory(c)
    assert cli.main(["publications", "list", "--state", "awaiting_review", "--channel", "ch-1"]) == 0
    out = capsys.readouterr().out
    assert "p-1" in out and "Rename invoices" in out and "quota" in out
    assert cli.main(["publications", "show", "p-1"]) == 0
    assert "artifact_sha256" in capsys.readouterr().out
    argv = ["publications", "create", "job-1", "--tags", "ops, ai,", "--privacy", "unlisted", "--next-slot"]
    assert cli.main(argv) == 0
    assert "draft" in capsys.readouterr().out
    assert cli.main(["publications", "edit", "p-1", "--title", "New", "--publish-at", "2026-11-03T09:00:00Z"]) == 0
    assert cli.main(["publications", "edit", "p-1", "--clear-schedule"]) == 0
    assert c.pub_calls == [
        ("list", "ch-1", "awaiting_review", 100),
        ("get", "p-1"),
        ("create", {"job_id": "job-1", "tags": ["ops", "ai"], "privacy": "unlisted", "next_slot": True}),
        ("edit", "p-1", {"title": "New", "publish_at": "2026-11-03T09:00:00Z"}),
        ("edit", "p-1", {"publish_at": None}),
    ]
    with pytest.raises(SystemExit, match="nothing to change"):
        cli.main(["publications", "edit", "p-1"])
    with pytest.raises(SystemExit):  # argparse: --publish-at and --next-slot are exclusive
        cli.main(["publications", "create", "job-1", "--publish-at", "2026-11-03T09:00:00Z", "--next-slot"])


def test_publications_approve_sends_the_shown_version(fake_client_factory, capsys, monkeypatch):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    c = PubClient()
    fake_client_factory(c)
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert cli.main(["publications", "approve", "p-1"]) == 1
    assert "not approved" in capsys.readouterr().out
    assert [call[0] for call in c.pub_calls] == ["get"]
    monkeypatch.setattr("builtins.input", lambda prompt: "approve")
    assert cli.main(["publications", "approve", "p-1"]) == 0
    out = capsys.readouterr().out
    assert "Rename invoices" in out and "ab" * 32 in out and "approved" in out
    assert c.pub_calls[-1] == ("approve", "p-1", {"metadata_version": 3, "artifact_sha256": "ab" * 32})
    assert cli.main(["publications", "approve", "p-1", "--yes"]) == 0


def test_publications_cancel_submit_reconcile_resolve(fake_client_factory, capsys):
    c = PubClient()
    fake_client_factory(c)
    assert cli.main(["publications", "cancel", "p-1"]) == 0
    out = capsys.readouterr().out
    assert "canceled" in out and "nothing was sent" in out
    assert cli.main(["publications", "submit", "p-1"]) == 0
    assert cli.main(["publications", "reconcile", "p-1"]) == 0
    assert cli.main(["publications", "resolve", "p-1", "--video-id", "dQw4w9WgXcQ"]) == 0
    assert "dQw4w9WgXcQ" in capsys.readouterr().out
    assert cli.main(["publications", "resolve", "p-1", "--confirmed-absent"]) == 0
    assert c.pub_calls == [
        ("cancel", "p-1", None),
        ("submit", "p-1", None),
        ("reconcile", "p-1", None),
        ("resolve", "p-1", {"video_id": "dQw4w9WgXcQ"}),
        ("resolve", "p-1", {"confirmed_absent": True}),
    ]
    for argv in (["resolve", "p-1"], ["resolve", "p-1", "--video-id", "abcdefg", "--confirmed-absent"]):
        with pytest.raises(SystemExit, match="exactly one"):
            cli.main(["publications", *argv])
