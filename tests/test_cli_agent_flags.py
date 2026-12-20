"""Tests for the global agent harness: --json, --no-input, --url, --api-key, --idempotency-key, --wait/--no-wait,
--quiet, structured stderr JSON errors, semantic exit codes, free-text routing guard, `version`, and `completion`."""

# ruff: noqa: F811

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import FakeClient, console, no_ffmpeg, use_client  # noqa: F401
from video_studio import __version__, cli, cli_output
from video_studio.client import Client, ClientConfig, ClientError

JOB = {
    "id": "11111111-aaaa-4000-8000-000000000001",
    "topic": "How tides work",
    "template": "bold",
    "status": "succeeded",
    "stage": None,
    "progress": 1.0,
    "detail": None,
    "error": None,
    "created_at": "2026-12-01T10:00:00",
    "result": {
        "title": "Tides",
        "width": 1080,
        "height": 1920,
        "duration_ms": 5000,
        "video_codec": "h264",
        "audio_codec": "aac",
        "scenes": 2,
        "captions": 2,
        "size_bytes": 100000,
        "sha256": "ab" * 32,
    },
}

QUEUED_JOB = {**JOB, "status": "queued", "progress": 0.0, "result": None}


def _mock_client_factory(monkeypatch, handler):
    def _factory():
        ctx = cli_output.current_context()
        cfg = ClientConfig.load(url=ctx.url, api_key=ctx.api_key)
        http = httpx.Client(
            base_url=cfg.url,
            headers={"Authorization": f"Bearer {cfg.api_key}"},
            transport=httpx.MockTransport(handler),
        )
        return Client(cfg, http=http, idempotency_key=ctx.idempotency_key)

    monkeypatch.setattr(cli, "_client", _factory)


# ------------------------------------------------------------------ version & completion


def test_version_plain_quiet_and_json(capsys):
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"video-studio {__version__}"

    assert cli.main(["version", "--quiet"]) == 0
    assert capsys.readouterr().out.strip() == __version__

    for argv in (["version", "--json"], ["--json", "version"]):
        assert cli.main(argv) == 0
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert payload["name"] == "video-studio"
        assert payload["version"] == __version__
        assert isinstance(payload["python"], str) and payload["python"]


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_outputs_valid_script(shell, capsys):
    assert cli.main(["completion", shell]) == 0
    script = capsys.readouterr().out
    flag_tokens = ("-l json", "-l no-input") if shell == "fish" else ("--json", "--no-input")
    for expected in ("video-studio", "make", "jobs", "batch", "export", "version", "completion", *flag_tokens):
        assert expected in script

    if shell == "bash" and shutil.which("bash"):
        res = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        assert res.returncode == 0, res.stderr
    if shell == "zsh" and shutil.which("zsh"):
        res = subprocess.run(["zsh", "-n"], input=script, text=True, capture_output=True)
        assert res.returncode == 0, res.stderr


def test_completion_json_mode(capsys):
    assert cli.main(["--json", "completion", "bash"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["shell"] == "bash"
    assert "_video_studio_completions" in payload["script"]


# ------------------------------------------------------------------ global --json across existing commands


def test_global_json_before_and_after_subcommands(use_client, console, capsys):  # noqa: F811
    jobs_rows = [JOB]
    use_client(FakeClient(jobs=jobs_rows))
    for argv in (["--json", "jobs"], ["jobs", "--json"]):
        assert cli.main(argv) == 0
        out = capsys.readouterr().out
        assert json.loads(out) == jobs_rows
        assert "Jobs (" not in out


def test_existing_table_commands_emit_valid_json(use_client, console, capsys, tmp_path, monkeypatch):  # noqa: F811
    templates = [{"id": "bold", "name": "Bold", "description": "Big captions"}]
    transitions = [{"id": "fade", "kind": "xfade", "name": "Fade"}]
    voices = [{"id": "af_bella", "name": "Bella", "language_name": "English", "gender": "female"}]
    visuals = {
        "default": "stock",
        "options": [{"id": "stock", "name": "Stock", "available": True, "cost_note": "free"}],
    }
    cstyles = [
        {
            "id": "pop",
            "name": "Pop",
            "animation": "pop",
            "position": "bottom",
            "box": False,
            "emoji": True,
            "description": "d",
        }
    ]
    fonts = [
        {
            "id": "f1",
            "name": "Inter",
            "family": "Inter",
            "format": "ttf",
            "size_bytes": 100,
            "license_attestation": "OFL",
        }
    ]
    channels = [
        {
            "id": "ch1",
            "slug": "ops",
            "name": "Ops",
            "version": 1,
            "youtube_channel_id": None,
            "credential": {"connected": False},
        }
    ]
    pubs = [
        {
            "id": "p1",
            "state": "draft",
            "metadata": {"title": "T"},
            "metadata_version": 1,
            "publish_at_local": None,
            "external_video_id": None,
            "last_error": None,
        }
    ]
    keys = [{"id": "k1", "created_at": "2026-12-01T00:00:00", "revoked_at": None, "current": True}]
    assets = [{"name": "wave.mp4", "size_bytes": 12, "tags": ["ocean"], "license": "CC0", "author": "A"}]
    drafts = [
        {
            "id": "d1",
            "topic": "t",
            "title": "T",
            "script": "hello",
            "style": None,
            "provider": "fake",
            "job_id": None,
            "created_at": "2026-12-01",
        }
    ]
    uploads = [
        {
            "id": "u1",
            "kind": "video",
            "filename": "a.mp4",
            "status": "ready",
            "size_bytes": 10,
            "duration_ms": 5000,
            "created_at": "2026-12-01",
        }
    ]
    commissions = [
        {
            "commission_id": "c1",
            "topic_key": "tides",
            "status": "ready_for_review",
            "revision": {"revision": 1, "content_hash": "abc"},
        }
    ]
    analytics = {
        "window_days": 7,
        "jobs_total": 1,
        "success_rate": 1.0,
        "rendered_seconds": 10,
        "median_turnaround_s": 5,
        "p95_turnaround_s": 5,
        "retries": 0,
        "edits": 0,
        "batch_jobs": 0,
        "daily": [{"date": "2026-12-01", "created": 1}],
        "by_template": {"bold": {"jobs": 1, "succeeded": 1, "rendered_seconds": 10}},
    }
    rec = {"template": "bold", "confidence": "high", "reason": "best", "scores": {}}
    exp = {
        "id": "e1",
        "topic": "tides",
        "variants": [{"key": "A", "template": "bold", "job_id": "j1", "status": "succeeded"}],
        "results": {"winner": "A", "variants": {}},
    }
    acct = {"tenant_id": "t1", "name": "Acme", "plan": "pro", "limits": {}, "usage": {}}
    wh_status = {"id": "w1", "status": "delivered"}
    cat_types = [
        {"id": "shorts", "name": "Short", "description": "d", "templates": ["bold"], "default_template": "bold"}
    ]
    cat_models = [{"id": "m1", "name": "M1", "vendor": "V", "wired": True, "strengths": "fast"}]
    cat_detail = {
        "id": "shorts",
        "name": "Short",
        "description": "d",
        "default_template": "bold",
        "templates": [{"id": "bold", "name": "Bold"}],
        "references": [],
        "more_like_this": [],
    }

    fake = FakeClient(
        templates=templates,
        transitions=transitions,
        voices=voices,
        visuals=visuals,
        caption_styles=cstyles,
        caption_fonts=fonts,
        get_font=fonts[0],
        channels=channels,
        channel=channels[0],
        publications=pubs,
        publication=pubs[0],
        keys=keys,
        assets=assets,
        drafts=drafts,
        draft=drafts[0],
        uploads=uploads,
        commissions=commissions,
        analytics=analytics,
        recommendation=rec,
        experiment=exp,
        account=acct,
        job_webhook=wh_status,
        webhook_secret={"configured": True, "created_at": "2026-12-01T00:00:00", "secret": "NEVER_LEAK"},
        catalog_types=cat_types,
        catalog_models=cat_models,
        catalog_type=cat_detail,
        make_like={"type": "shorts", "template": "bold", "prompt": "Make one"},
        cancel={"id": JOB["id"], "status": "cancelled"},
        purge={"id": JOB["id"], "purged_at": "2026-12-01T00:00:00"},
    )
    use_client(fake)

    cases = [
        (["templates", "--json"], templates),
        (["transitions", "--json"], transitions),
        (["voices", "--json"], voices),
        (["visuals", "--json"], visuals),
        (["caption-styles", "--json"], cstyles),
        (["fonts", "list", "--json"], fonts),
        (["fonts", "show", "f1", "--json"], fonts[0]),
        (["channels", "list", "--json"], channels),
        (["channels", "show", "ch1", "--json"], channels[0]),
        (["publications", "list", "--json"], pubs),
        (["publications", "show", "p1", "--json"], pubs[0]),
        (["keys", "list", "--json"], keys),
        (["assets", "list", "--json"], assets),
        (["drafts", "list", "--json"], drafts),
        (["drafts", "show", "d1", "--json"], drafts[0]),
        (["uploads", "list", "--json"], uploads),
        (["commissioning", "list", "--json"], commissions),
        (["stats", "--json"], analytics),
        (["recommend", "--json"], rec),
        (["experiment", "show", "e1", "--json"], exp),
        (["account", "--json"], acct),
        (["--json", "account"], acct),
        (["webhooks", "status", "j1", "--json"], wh_status),
        (["--json", "webhooks", "secret", "show"], {"configured": True, "created_at": "2026-12-01T00:00:00"}),
        (["styles", "--json"], {"types": cat_types, "models": cat_models}),
        (["styles", "show", "shorts", "--json"], cat_detail),
        (["styles", "make-like", "shorts", "--json"], {"type": "shorts", "template": "bold", "prompt": "Make one"}),
        (["cancel", JOB["id"], "--json"], {"id": JOB["id"], "status": "cancelled"}),
        (["purge", JOB["id"], "--yes", "--json"], {"id": JOB["id"], "purged_at": "2026-12-01T00:00:00"}),
    ]
    for argv, expected in cases:
        assert cli.main(argv) == 0, argv
        out = capsys.readouterr().out
        assert json.loads(out) == expected, f"mismatch for {argv}: {out}"
        assert "NEVER_LEAK" not in out

    # Empty lists still emit valid JSON []
    use_client(FakeClient(voices=[], assets=[], drafts=[], uploads=[]))
    for argv in (
        ["voices", "--json"],
        ["assets", "list", "--json"],
        ["drafts", "list", "--json"],
        ["uploads", "list", "--json"],
    ):
        assert cli.main(argv) == 0
        assert json.loads(capsys.readouterr().out) == []


# ------------------------------------------------------------------ --wait / --no-wait on make / batch / export


def test_make_no_wait_returns_job_json_immediately(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(create_job=QUEUED_JOB))
    assert cli.main(["make", "How tides work", "--no-wait", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == QUEUED_JOB["id"]
    assert payload["status"] == "queued"
    assert [name for name, *_ in c.calls] == ["create_job"]  # never polled job()


def test_make_wait_json_polls_and_returns_files(use_client, console, capsys, tmp_path, no_ffmpeg):  # noqa: F811
    c = use_client(FakeClient(create_job=QUEUED_JOB, job=[QUEUED_JOB, JOB]))
    assert cli.main(["make", "How tides work", "--wait", "--json", "--out", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == JOB["id"]
    assert payload["status"] == "succeeded"
    assert "output.mp4" in payload["files"]
    assert Path(payload["files"]["output.mp4"]).exists()
    assert [name for name, *_ in c.calls].count("job") == 2


def test_batch_no_wait_and_wait_json(use_client, console, capsys, tmp_path):  # noqa: F811
    topics = tmp_path / "topics.txt"
    topics.write_text("Topic A\nTopic B\n")
    queued_batch = {"id": "batch-1", "name": "topics", "counts": {"succeeded": 0}, "jobs": [QUEUED_JOB]}
    done_batch = {"id": "batch-1", "name": "topics", "counts": {"succeeded": 1}, "jobs": [JOB]}

    c = use_client(FakeClient(create_batch=queued_batch, batch=[done_batch]))
    assert cli.main(["batch", str(topics), "--no-wait", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == "batch-1"
    assert [name for name, *_ in c.calls] == ["create_batch"]

    c2 = use_client(FakeClient(create_batch=queued_batch, batch=[done_batch]))
    assert cli.main(["batch", str(topics), "--wait", "--json"]) == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["counts"]["succeeded"] == 1
    assert [name for name, *_ in c2.calls] == ["create_batch", "batch"]


def test_export_no_wait_and_wait_json(use_client, console, capsys, tmp_path, no_ffmpeg):  # noqa: F811
    c = use_client(FakeClient(export=QUEUED_JOB))
    assert cli.main(["export", JOB["id"], "--preset", "square", "--no-wait", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == QUEUED_JOB["id"]
    assert [name for name, *_ in c.calls] == ["export"]

    c2 = use_client(FakeClient(export=QUEUED_JOB, job=[JOB]))
    assert cli.main(["export", JOB["id"], "--preset", "square", "--wait", "--json", "--out", str(tmp_path)]) == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["status"] == "succeeded"
    assert "output.mp4" in payload2["files"]
    assert ("job", (QUEUED_JOB["id"],), {}) in c2.calls


# ------------------------------------------------------------------ --quiet


def test_quiet_mode_prints_ids_only(use_client, console, capsys, tmp_path):  # noqa: F811
    use_client(FakeClient(jobs=[JOB], create_job=QUEUED_JOB, export=QUEUED_JOB))
    assert cli.main(["--quiet", "jobs"]) == 0
    assert capsys.readouterr().out.strip() == JOB["id"]

    assert cli.main(["make", "How tides work", "--no-wait", "--quiet"]) == 0
    assert capsys.readouterr().out.strip() == QUEUED_JOB["id"]

    assert cli.main(["export", JOB["id"], "--preset", "square", "--no-wait", "--quiet"]) == 0
    assert capsys.readouterr().out.strip() == QUEUED_JOB["id"]


# ------------------------------------------------------------------ --url, --api-key, --idempotency-key


def test_url_and_api_key_flags_override_env_and_config(monkeypatch, tmp_path, capsys):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"url": "http://config.example", "api_key": "vs_from_config"}))
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)
    monkeypatch.setenv("VS_API_URL", "http://env.example")
    monkeypatch.setenv("VS_API_KEY", "vs_from_env")

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization", "")))
        return httpx.Response(200, json=[])

    _mock_client_factory(monkeypatch, handler)

    assert cli.main(["--url", "http://flag.example", "--api-key", "vs_from_flag", "jobs", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert seen[-1] == ("http://flag.example/v1/jobs?limit=20", "Bearer vs_from_flag")

    # Also works when passed after the subcommand
    assert cli.main(["jobs", "--url", "http://after.example", "--api-key", "vs_after", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert seen[-1] == ("http://after.example/v1/jobs?limit=20", "Bearer vs_after")


def test_idempotency_key_passthrough_on_post_creating_commands(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("VS_API_URL", "http://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test")
    captured: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, request.url.path, request.headers.get("idempotency-key")))
        if request.url.path == "/v1/jobs" and request.method == "POST":
            return httpx.Response(202, json=QUEUED_JOB)
        if request.url.path == "/v1/jobs" and request.method == "GET":
            return httpx.Response(200, json=[])
        if request.url.path == "/v1/batches":
            return httpx.Response(202, json={"id": "b1", "name": "t", "jobs": [QUEUED_JOB], "counts": {"succeeded": 0}})
        if request.url.path.endswith("/exports"):
            return httpx.Response(202, json=QUEUED_JOB)
        if request.url.path == "/v1/drafts":
            return httpx.Response(
                201, json={"id": "d1", "topic": "t", "title": "t", "script": "s", "provider": "p", "created_at": "now"}
            )
        if request.url.path.endswith("/render"):
            return httpx.Response(202, json=QUEUED_JOB)
        if request.url.path == "/v1/channels":
            return httpx.Response(201, json={"id": "ch1", "slug": "ops", "name": "ops", "version": 1})
        if request.url.path == "/v1/publications":
            return httpx.Response(
                201, json={"id": "p1", "state": "draft", "metadata_version": 1, "metadata": {"title": "t"}}
            )
        if request.url.path == "/v1/experiments":
            return httpx.Response(
                201, json={"id": "e1", "topic": "t", "variants": [], "results": {"winner": None, "variants": {}}}
            )
        if request.url.path == "/v1/keys":
            return httpx.Response(201, json={"id": "k1", "api_key": "vs_new"})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    _mock_client_factory(monkeypatch, handler)
    topics = tmp_path / "topics.txt"
    topics.write_text("Topic one\n")

    invocations = [
        (
            ["--idempotency-key", "k-make", "make", "How tides work", "--no-wait", "--json"],
            "POST",
            "/v1/jobs",
            "k-make",
        ),
        (
            ["--idempotency-key", "k-batch", "batch", str(topics), "--no-wait", "--json"],
            "POST",
            "/v1/batches",
            "k-batch",
        ),
        (
            ["--idempotency-key", "k-exp-job", "export", JOB["id"], "--preset", "square", "--no-wait", "--json"],
            "POST",
            f"/v1/jobs/{JOB['id']}/exports",
            "k-exp-job",
        ),
        (["--idempotency-key", "k-draft", "drafts", "create", "Tides", "--json"], "POST", "/v1/drafts", "k-draft"),
        (
            ["--idempotency-key", "k-render", "drafts", "render", "d1", "--json"],
            "POST",
            "/v1/drafts/d1/render",
            "k-render",
        ),
        (["--idempotency-key", "k-chan", "channels", "create", "ops", "--json"], "POST", "/v1/channels", "k-chan"),
        (
            ["--idempotency-key", "k-pub", "publications", "create", JOB["id"], "--json"],
            "POST",
            "/v1/publications",
            "k-pub",
        ),
        (
            ["--idempotency-key", "k-exp", "experiment", "create", "Tides", "--templates", "bold,calm", "--json"],
            "POST",
            "/v1/experiments",
            "k-exp",
        ),
        (["--idempotency-key", "k-key", "keys", "create", "--json"], "POST", "/v1/keys", "k-key"),
        # GET must NOT carry Idempotency-Key
        (["--idempotency-key", "k-get", "jobs", "--json"], "GET", "/v1/jobs", None),
    ]
    for argv, method, path, expected_key in invocations:
        assert cli.main(argv) == 0, argv
        capsys.readouterr()
        assert captured[-1] == (method, path, expected_key), argv


# ------------------------------------------------------------------ --no-input & non-TTY behavior


def test_bare_cli_with_no_tty_prints_help_not_tui(monkeypatch, capsys):
    from video_studio.menu import app as menu_app

    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: False)
    monkeypatch.setattr(menu_app, "run", lambda **kw: pytest.fail("must not launch TUI without a TTY"))
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert "Usage: video-studio" in out


def test_bare_cli_with_explicit_no_input_or_json_prints_help_even_with_tty(monkeypatch, capsys):
    from video_studio.menu import app as menu_app

    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(menu_app, "run", lambda **kw: pytest.fail("must not launch TUI with --no-input/--json"))
    for argv in (["--no-input"], ["--json"]):
        assert cli.main(argv) == 0
        assert "Usage: video-studio" in capsys.readouterr().out


def test_menu_command_refuses_no_input(monkeypatch, capsys):
    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: True)
    assert cli.main(["menu", "--no-input", "--json"]) == cli_output.EXIT_USAGE
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "no_input"


def test_no_input_refuses_every_interactive_prompt(use_client, console, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not call input()"))
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_: pytest.fail("must not call getpass()"))
    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: False)

    use_client(
        FakeClient(
            purge={"id": "j1", "purged_at": "now"},
            revoke_key={"id": "k1", "revoked_at": "now"},
            delete_draft=None,
            delete_asset={"deleted": "a.mp4"},
            delete_upload=None,
            publication={"id": "p1", "metadata": {"title": "T"}, "metadata_version": 1, "artifact_sha256": "a" * 64},
            webhook_secret={"configured": True, "created_at": "2026-12-01T00:00:00"},
        )
    )

    prompts = [
        ["login", "--url", "http://x"],
        ["purge", "j1"],
        ["keys", "revoke", "k1"],
        ["drafts", "delete", "d1"],
        ["assets", "delete", "a.mp4"],
        ["uploads", "delete", "u1"],
        ["publications", "approve", "p1"],
        ["webhooks", "secret", "create"],
        ["channels", "credential", "remove", "ch1"],
        ["ask"],
        ["record"],
    ]
    for argv in prompts:
        rc = cli.main([*argv, "--json"])
        assert rc == cli_output.EXIT_USAGE, argv
        captured = capsys.readouterr()
        assert captured.out == "", argv
        err = json.loads(captured.err)
        assert err["error"]["code"] == "no_input", argv
        assert err["error"]["retryable"] is False


# ------------------------------------------------------------------ Structured errors & semantic exit codes


@pytest.mark.parametrize(
    ("exc", "expected_rc", "expected_code", "expected_status", "expected_retryable", "expected_req_id"),
    [
        (
            ClientError("HTTP 401: invalid key", status=401, request_id="req-401"),
            3,
            "unauthorized",
            401,
            False,
            "req-401",
        ),
        (ClientError("HTTP 403: forbidden", status=403, request_id="req-403"), 3, "forbidden", 403, False, "req-403"),
        (ClientError("HTTP 404: missing", status=404, request_id="req-404"), 4, "not_found", 404, False, "req-404"),
        (ClientError("HTTP 409: conflict", status=409, request_id="req-409"), 5, "conflict", 409, False, "req-409"),
        (
            ClientError("HTTP 429: slow down", status=429, retry_after=30.0, request_id="req-429"),
            6,
            "rate_limited",
            429,
            True,
            "req-429",
        ),
        (
            ClientError("HTTP 422: bad topic", status=422, request_id="req-422"),
            7,
            "validation_error",
            422,
            False,
            "req-422",
        ),
        (
            ClientError("HTTP 503: unavailable", status=503, request_id="req-503"),
            8,
            "server_error",
            503,
            True,
            "req-503",
        ),
        (
            ClientError("HTTP 500: boom", status=500, code="internal_boom", request_id="req-500"),
            8,
            "internal_boom",
            500,
            True,
            "req-500",
        ),
        (httpx.ReadTimeout("timed out"), 9, "timeout", None, True, None),
        (httpx.ConnectTimeout("connect timed out"), 9, "timeout", None, True, None),
        (httpx.ConnectError("connection refused"), 8, "network_error", None, True, None),
        (httpx.RemoteProtocolError("server disconnected"), 8, "network_error", None, True, None),
        (httpx.RequestError("transport broke"), 8, "network_error", None, True, None),
        (httpx.HTTPError("http transport failure"), 8, "network_error", None, True, None),
        (ClientError("job j1 still running after 10s", code="timeout"), 9, "timeout", None, True, None),
        (ClientError("connection failed", code="network_error"), 8, "network_error", None, True, None),
        (ClientError("generic failure"), 1, "error", None, False, None),
    ],
)
def test_structured_json_errors_and_semantic_exit_codes(
    use_client,
    console,  # noqa: F811
    capsys,
    exc,
    expected_rc,
    expected_code,
    expected_status,
    expected_retryable,
    expected_req_id,
):
    use_client(FakeClient(jobs=exc))
    rc = cli.main(["--json", "jobs"])
    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    body = json.loads(captured.err)
    assert {"code", "message", "retryable", "category", "exitCode", "status", "request_id", "error"} == set(body)
    assert body["code"] == expected_code
    assert body["status"] == expected_status
    assert body["retryable"] is expected_retryable
    assert body["request_id"] == expected_req_id
    assert body["exitCode"] == expected_rc
    assert isinstance(body["category"], str) and body["category"]
    err = body["error"]
    assert {"code", "message", "status", "retryable", "request_id", "category", "exitCode"} == set(err)
    assert err["code"] == expected_code
    assert err["status"] == expected_status
    assert err["retryable"] is expected_retryable
    assert err["request_id"] == expected_req_id
    assert err["exitCode"] == expected_rc
    assert err["message"]


def test_http_response_request_id_flows_into_structured_error(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_URL", "http://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"detail": "rate limit exceeded"},
            headers={"X-Request-Id": "rid-999", "Retry-After": "12"},
        )

    _mock_client_factory(monkeypatch, handler)
    rc = cli.main(["--json", "jobs"])
    assert rc == cli_output.EXIT_RATE_LIMITED
    err_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    err = next(obj["error"] for obj in reversed(err_lines) if "error" in obj)
    assert err["code"] == "rate_limited"
    assert err["status"] == 429
    assert err["retryable"] is True
    assert err["request_id"] == "rid-999"


# ------------------------------------------------------------------ Free-text routing guard


@pytest.mark.parametrize(
    ("argv", "expected_suggestion"),
    [
        (["--no-input", "mkae", "tides"], "make"),
        (["--json", "mkae", "tides"], "make"),
        (["--no-input", "jbs", "--limit", "5"], "jobs"),
        (["--json", "download", "the", "last", "video"], "show"),
        (["--no-input", "lsit", "my", "videos"], "jobs"),
    ],
)
def test_free_text_does_not_hijack_typos_with_no_input_or_json(monkeypatch, capsys, argv, expected_suggestion):
    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: True)
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == cli_output.EXIT_USAGE
    err = capsys.readouterr().err
    assert f"Did you mean '{expected_suggestion}'" in err
    if "--json" in argv:
        payload = json.loads(err)
        assert payload["error"]["code"] == "usage_error"


def test_free_text_disabled_for_multiword_sentence_with_no_input_or_json(monkeypatch, capsys):
    monkeypatch.setattr(cli_output, "stdin_is_tty", lambda: True)
    for prefix in (["--no-input"], ["--json"]):
        with pytest.raises(SystemExit) as exc:
            cli.main([*prefix, "show", "me", "my", "videos"])
        assert exc.value.code == cli_output.EXIT_USAGE
        captured = capsys.readouterr()
        assert captured.out == ""
        if "--json" in prefix:
            assert json.loads(captured.err)["error"]["code"] == "usage_error"


# ------------------------------------------------------------------ httpx transport errors & --timeout


@pytest.mark.parametrize(
    ("exc", "expected_rc", "expected_code"),
    [
        (httpx.ReadTimeout("read timed out"), cli_output.EXIT_TIMEOUT, "timeout"),
        (httpx.ConnectTimeout("connect timed out"), cli_output.EXIT_TIMEOUT, "timeout"),
        (httpx.ConnectError("connection refused"), cli_output.EXIT_SERVER, "network_error"),
        (httpx.RemoteProtocolError("peer closed"), cli_output.EXIT_SERVER, "network_error"),
        (httpx.HTTPError("generic httpx error"), cli_output.EXIT_SERVER, "network_error"),
    ],
)
def test_httpx_transport_errors_caught_centrally_in_main(monkeypatch, capsys, exc, expected_rc, expected_code):
    monkeypatch.setenv("VS_API_URL", "http://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test")
    monkeypatch.setattr("video_studio.client.time.sleep", lambda *_: None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    _mock_client_factory(monkeypatch, handler)

    # JSON mode: structured error envelope on stderr, empty stdout, retryable=True
    rc = cli.main(["--json", "jobs"])
    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["code"] == expected_code
    assert err["status"] is None
    assert err["retryable"] is True
    assert err["request_id"] is None
    assert err["message"]

    # Plain mode: clean error line on stderr, no Python traceback
    rc_plain = cli.main(["jobs"])
    assert rc_plain == expected_rc
    captured_plain = capsys.readouterr()
    assert captured_plain.out == ""
    assert "Traceback" not in captured_plain.err
    assert captured_plain.err.startswith("✗ error: ")


def test_httpx_empty_message_uses_exception_class_name(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(jobs=httpx.ReadTimeout("")))
    assert cli.main(["jobs"]) == cli_output.EXIT_TIMEOUT
    captured = capsys.readouterr()
    assert "error: ReadTimeout" in captured.err


def test_httpx_status_error_maps_via_response_status(use_client, console, capsys):  # noqa: F811
    req = httpx.Request("GET", "http://api.example/v1/jobs")
    exc_404 = httpx.HTTPStatusError("not found", request=req, response=httpx.Response(404, request=req))
    use_client(FakeClient(jobs=exc_404))
    assert cli.main(["--json", "jobs"]) == cli_output.EXIT_NOT_FOUND
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["code"] == "not_found"
    assert err["status"] == 404
    assert err["retryable"] is False

    exc_503 = httpx.HTTPStatusError("unavailable", request=req, response=httpx.Response(503, request=req))
    use_client(FakeClient(jobs=exc_503))
    assert cli.main(["--json", "jobs"]) == cli_output.EXIT_SERVER
    err503 = json.loads(capsys.readouterr().err)["error"]
    assert err503["code"] == "server_error"
    assert err503["status"] == 503
    assert err503["retryable"] is True


@pytest.mark.parametrize(
    ("exc", "expected_rc", "expected_code"),
    [
        (httpx.ReadTimeout("timed out"), cli_output.EXIT_TIMEOUT, "timeout"),
        (httpx.ConnectError("connection refused"), cli_output.EXIT_SERVER, "network_error"),
        (httpx.HTTPError("bad transport"), cli_output.EXIT_SERVER, "network_error"),
    ],
)
def test_login_catches_httpx_errors_json_and_plain(
    monkeypatch, tmp_path, console, capsys, exc, expected_rc, expected_code
):  # noqa: F811
    cfg_path = tmp_path / "cfg.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)

    class BrokenClient:
        def __init__(self, cfg, timeout=None):
            self.cfg = cfg
            self.timeout = timeout

        def health(self):
            raise exc

    monkeypatch.setattr("video_studio.client.Client", BrokenClient)

    # JSON mode
    rc = cli.main(["--json", "login", "--url", "http://api.example", "--key", "vs_k"])
    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["code"] == expected_code
    assert err["retryable"] is True
    assert err["status"] is None
    assert not cfg_path.exists()

    # Plain mode
    rc_plain = cli.main(["login", "--url", "http://api.example", "--key", "vs_k"])
    assert rc_plain == expected_rc
    assert "login failed:" in console.file.getvalue()
    assert not cfg_path.exists()


def test_global_timeout_sets_client_timeout_before_and_after_subcommand(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_URL", "http://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test")
    created: list[Client] = []

    real_client = Client

    def spy_client(cfg, http=None, idempotency_key=None, timeout=None):
        c = real_client(cfg, http=http, idempotency_key=idempotency_key, timeout=timeout)
        c.http.close()
        c.http = httpx.Client(
            base_url=cfg.url,
            timeout=c.timeout,
            headers={"Authorization": f"Bearer {cfg.api_key}"},
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])),
        )
        created.append(c)
        return c

    monkeypatch.setattr("video_studio.client.Client", spy_client)

    assert cli.main(["--timeout", "45.5", "jobs", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert created[-1].timeout == 45.5
    assert created[-1].http.timeout == httpx.Timeout(45.5)

    assert cli.main(["jobs", "--timeout", "12", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert created[-1].timeout == 12.0
    assert created[-1].http.timeout == httpx.Timeout(12.0)

    # Default remains 30s when --timeout is omitted
    assert cli.main(["jobs", "--json"]) == 0
    capsys.readouterr()
    assert created[-1].timeout == 30.0
    assert created[-1].http.timeout == httpx.Timeout(30.0)


def test_global_timeout_forwarded_to_login_and_client_set_timeout(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", tmp_path / "cfg.json")
    seen_timeouts: list[float | None] = []

    class SpyLoginClient:
        def __init__(self, cfg, timeout=None):
            seen_timeouts.append(timeout)

        def health(self):
            return {"status": "ok"}

        def jobs(self, limit=1):
            return []

    monkeypatch.setattr("video_studio.client.Client", SpyLoginClient)
    assert cli.main(["--timeout", "9.5", "login", "--url", "http://api.example", "--key", "vs_k", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["logged_in"] is True
    assert seen_timeouts == [9.5]

    assert cli.main(["login", "--url", "http://api.example", "--key", "vs_k", "--timeout", "15", "--json"]) == 0
    capsys.readouterr()
    assert seen_timeouts == [9.5, 15.0]

    # Direct Client.set_timeout updates httpx.Client timeout too
    c = Client(ClientConfig("http://api.example", "vs_k"), timeout=20.0)
    try:
        assert c.timeout == 20.0
        assert c.http.timeout == httpx.Timeout(20.0)
        c.set_timeout(75.0)
        assert c.timeout == 75.0
        assert c.http.timeout == httpx.Timeout(75.0)
    finally:
        c.http.close()


def test_global_timeout_does_not_collide_with_subcommand_wait_timeout():
    parser = cli.build_parser()
    args = parser.parse_args(["--timeout", "15", "ask", "--once", "--timeout", "90", "hello"])
    assert args.client_timeout == 15.0
    assert args.timeout == 90.0

    args2 = parser.parse_args(
        ["--timeout", "20", "desktop", "proxy", "in.mp4", "out.mp4", "--host", "mac", "--timeout", "1800"]
    )
    assert args2.client_timeout == 20.0
    assert args2.timeout == 1800


@pytest.mark.parametrize("bad_val", ["0", "-5", "abc", "nan", "inf"])
def test_global_timeout_rejects_invalid_values(capsys, bad_val):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "--timeout", bad_val, "jobs"])
    assert exc.value.code == cli_output.EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["code"] == "usage_error"


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_includes_global_timeout_flag(shell, capsys):
    assert cli.main(["completion", shell]) == 0
    script = capsys.readouterr().out
    assert ("-l timeout" if shell == "fish" else "--timeout") in script
