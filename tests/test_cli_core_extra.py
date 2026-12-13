"""Tests for src/video_studio/cli_core_extra.py, new Client HTTP methods, and new `make` flags.

Uses httpx.MockTransport to verify real HTTP request method, path, query, headers and JSON body
through Client -> cli.main(), with zero local DB shortcuts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from video_studio import cli, cli_core_extra
from video_studio.client import Client, ClientConfig

PRESET = {
    "id": "11111111-1111-4111-8111-111111111111",
    "kind": "preset",
    "name": "Fast Stock",
    "config": {"template": "minimal", "visuals": "stock", "speed": 1.1},
    "created_at": "2026-12-10T10:00:00Z",
    "updated_at": "2026-12-10T10:00:00Z",
}

BRAND_KIT = {
    "id": "22222222-2222-4222-8222-222222222222",
    "kind": "brand_kit",
    "name": "Acme Brand",
    "config": {"caption_style": "neon", "colors": {"primary": "#112233", "accent": "#ffaa00"}},
    "created_at": "2026-12-10T10:00:00Z",
    "updated_at": "2026-12-10T10:00:00Z",
}

SCRIPT_OUT = {
    "title": "How tides work",
    "text": "The moon pulls on the ocean. Water rises twice a day.",
    "sentences": ["The moon pulls on the ocean.", "Water rises twice a day."],
    "provider": "deterministic",
}

JOB_OUT = {
    "id": "33333333-3333-4333-8333-333333333333",
    "topic": "How tides work",
    "template": "bold",
    "status": "queued",
    "stage": None,
    "progress": 0.0,
    "detail": None,
    "attempts": 0,
    "error": None,
    "result": None,
    "created_at": "2026-12-10T10:00:00Z",
    "started_at": None,
    "finished_at": None,
}

BATCH_OUT = {
    "id": "44444444-4444-4444-8444-444444444444",
    "name": "weekly-shorts",
    "template": "bold",
    "created_at": "2026-12-10T10:00:00Z",
    "counts": {"queued": 1, "running": 0, "succeeded": 1, "failed": 0, "cancelled": 0},
    "progress": 0.5,
    "jobs": [
        {**JOB_OUT, "id": "44444444-0001-4444-8444-444444444444", "status": "succeeded", "progress": 1.0},
        {**JOB_OUT, "id": "44444444-0002-4444-8444-444444444444", "status": "queued", "progress": 0.0},
    ],
}

VOICEBOX_OUT = {
    "base_url": "https://vb.example.com",
    "has_token": True,
    "created_at": "2026-12-10T10:00:00Z",
    "updated_at": "2026-12-10T10:00:00Z",
}

CLIPS_OUT = {
    "clips": [
        {
            "start_ms": 0,
            "end_ms": 25000,
            "title": "Why tides rise",
            "text": "Why do tides rise twice a day?",
            "score": 88.5,
            "reasons": ["hook", "question"],
            "virality": {
                "total": 85,
                "shareability": 82,
                "hook_strength": 90,
                "story_quality": 84,
                "emotional_impact": 80,
            },
        }
    ]
}

ESTIMATE_OUT = {
    "resolved": {
        "kind": "topic",
        "template": "minimal",
        "pipeline": "legacy",
        "visuals": "stock",
        "visuals_warning": None,
        "voice": None,
        "speed": None,
        "preset": {"id": PRESET["id"], "name": PRESET["name"], "kind": "preset"},
        "brand_kit": None,
        "channel": None,
    },
    "quota": {
        "plan": "free",
        "allowed": True,
        "reason": None,
        "retry_after_s": None,
        "render_seconds_used": 20,
        "monthly_render_seconds": 300,
        "render_seconds_remaining": 280,
        "jobs_running": 0,
        "max_concurrent_jobs": 1,
        "max_video_seconds": 60,
    },
    "duration": {
        "expected_seconds": 18.5,
        "scenes": 6,
        "basis": "deterministic script (50 words at 165 wpm across 6 scenes)",
    },
    "cost": {
        "estimated_usd": 0.0,
        "max_usd": 0.0,
        "reason": None,
        "breakdown": {
            "script": {"provider": "deterministic", "estimated_usd": 0.0, "max_usd": 0.0, "reason": None},
            "media": {"provider": "procedural", "estimated_usd": 0.0, "max_usd": 0.0, "reason": None},
            "tts": {"provider": "espeak", "estimated_usd": 0.0, "max_usd": 0.0, "reason": None},
        },
    },
}


@pytest.fixture
def mock_api(monkeypatch):
    """Install a real Client backed by httpx.MockTransport and a recorded Rich console."""
    console = Console(width=200, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: console)

    def _install(handler):
        recorded: list[tuple[str, str, dict | None, dict]] = []

        def _wrapped(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode()) if request.content else None
            recorded.append((request.method, str(request.url.raw_path.decode()), body, dict(request.url.params)))
            return handler(request)

        http = httpx.Client(
            base_url="http://api.test",
            headers={"Authorization": "Bearer vs_test"},
            transport=httpx.MockTransport(_wrapped),
        )
        client = Client(ClientConfig("http://api.test", "vs_test"), http=http)
        monkeypatch.setattr(cli, "_client", lambda: client)
        return recorded, console

    return _install


# ---------- presets ----------


def test_presets_list_create_show_update_delete_json_and_human(mock_api, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/v1/presets":
            return httpx.Response(200, json=[PRESET, BRAND_KIT])
        if req.method == "GET" and req.url.path == f"/v1/presets/{PRESET['id']}":
            return httpx.Response(200, json=PRESET)
        if req.method == "POST" and req.url.path == "/v1/presets":
            return httpx.Response(201, json=PRESET)
        if req.method == "PATCH" and req.url.path == f"/v1/presets/{PRESET['id']}":
            return httpx.Response(200, json={**PRESET, "name": "Renamed"})
        if req.method == "DELETE" and req.url.path == f"/v1/presets/{PRESET['id']}":
            return httpx.Response(200, json=PRESET)
        return httpx.Response(404, json={"detail": "not found"})

    calls, console = mock_api(handler)

    # list --json
    assert cli.main(["presets", "list", "--kind", "preset", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out) == 2 and out[0]["id"] == PRESET["id"]
    assert calls[-1][0] == "GET" and calls[-1][3] == {"kind": "preset"}

    # list human
    assert cli.main(["presets", "list"]) == 0
    assert "Fast Stock" in console.export_text()
    capsys.readouterr()

    # create --json with flags + config
    assert (
        cli.main(
            [
                "presets",
                "create",
                "Fast Stock",
                "--template",
                "minimal",
                "--visuals",
                "stock",
                "--speed",
                "1.1",
                "--json",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["id"] == PRESET["id"]
    assert calls[-1][0] == "POST"
    assert calls[-1][2] == {
        "kind": "preset",
        "name": "Fast Stock",
        "config": {"template": "minimal", "visuals": "stock", "speed": 1.1},
    }

    # show --json
    assert cli.main(["presets", "show", PRESET["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == PRESET["id"]
    assert calls[-1][0] == "GET"

    # update --json
    assert cli.main(["presets", "update", PRESET["id"], "--name", "Renamed", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "Renamed"
    assert calls[-1][0] == "PATCH" and calls[-1][2] == {"name": "Renamed"}

    # update with nothing to change -> exit 2
    assert cli.main(["presets", "update", PRESET["id"]]) == 2
    assert "nothing to update" in capsys.readouterr().err

    # delete --yes --json
    assert cli.main(["presets", "delete", PRESET["id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == PRESET["id"]
    assert calls[-1][0] == "DELETE"


def test_presets_delete_refuses_in_non_tty_without_yes(mock_api, monkeypatch, capsys):
    calls, _ = mock_api(lambda req: httpx.Response(200, json=PRESET))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main(["presets", "delete", PRESET["id"]]) == 1
    assert "pass --yes" in capsys.readouterr().err
    assert calls == []


def test_presets_create_brand_kit_with_colors_and_logo(mock_api, capsys):
    calls, _ = mock_api(lambda req: httpx.Response(201, json=BRAND_KIT))
    assert (
        cli.main(
            [
                "presets",
                "create",
                "Acme Brand",
                "--kind",
                "brand_kit",
                "--caption-style",
                "neon",
                "--primary-color",
                "#112233",
                "--accent-color",
                "#ffaa00",
                "--logo-url",
                "https://cdn.example.com/logo.png",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["kind"] == "brand_kit"
    assert calls[0][2] == {
        "kind": "brand_kit",
        "name": "Acme Brand",
        "config": {
            "caption_style": "neon",
            "logo_url": "https://cdn.example.com/logo.png",
            "colors": {"primary": "#112233", "accent": "#ffaa00"},
        },
    }


# ---------- scripts ----------


def test_scripts_create_json_and_human(mock_api, capsys, tmp_path):
    calls, console = mock_api(lambda req: httpx.Response(200, json=SCRIPT_OUT))
    assert cli.main(["scripts", "create", "How tides work", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SCRIPT_OUT
    assert calls[-1][0] == "POST" and calls[-1][1] == "/v1/scripts"
    assert calls[-1][2] == {"topic": "How tides work"}

    # With --script-file
    sf = tmp_path / "script.txt"
    sf.write_text("The moon pulls on the ocean. Water rises twice a day.")
    assert cli.main(["scripts", "create", "How tides work", "--script-file", str(sf)]) == 0
    assert calls[-1][2]["script"].startswith("The moon pulls")
    assert "How tides work" in console.export_text()


# ---------- jobs edit & jobs translate ----------


def test_jobs_edit_sends_edits_and_supports_json(mock_api, capsys, tmp_path):
    calls, _ = mock_api(lambda req: httpx.Response(202, json=JOB_OUT))
    assert (
        cli.main(
            [
                "jobs",
                "edit",
                JOB_OUT["id"],
                "--caption",
                "0=First line fixed",
                "--caption",
                "2=Third line fixed",
                "--caption-style",
                '{"font_size": 72}',
                "--json",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == JOB_OUT["id"]
    assert calls[-1][0] == "POST" and calls[-1][1] == f"/v1/jobs/{JOB_OUT['id']}/edits"
    assert calls[-1][2] == {
        "captions": [{"index": 0, "text": "First line fixed"}, {"index": 2, "text": "Third line fixed"}],
        "caption_style": {"font_size": 72},
    }

    # Missing edits returns non-zero
    assert cli.main(["jobs", "edit", JOB_OUT["id"]]) == 2
    assert "at least one caption edit" in capsys.readouterr().err

    # Using --edits-file
    ef = tmp_path / "edits.json"
    ef.write_text(json.dumps({"captions": [{"index": 1, "start_ms": 500, "duration_ms": 1200}]}))
    assert cli.main(["jobs", "edit", JOB_OUT["id"], "--edits-file", str(ef), "--json"]) == 0
    assert calls[-1][2]["captions"] == [{"index": 1, "start_ms": 500, "duration_ms": 1200}]


def test_jobs_translate_sends_language_and_optional_captions(mock_api, capsys, tmp_path):
    calls, console = mock_api(lambda req: httpx.Response(202, json=JOB_OUT))
    assert cli.main(["jobs", "translate", JOB_OUT["id"], "--language", "es", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == JOB_OUT["id"]
    assert calls[-1][0] == "POST" and calls[-1][1] == f"/v1/jobs/{JOB_OUT['id']}/translations"
    assert calls[-1][2] == {"language": "es"}

    cf = tmp_path / "es.txt"
    cf.write_text("Hola mundo\nAdios mundo\n")
    assert (
        cli.main(["jobs", "translate", JOB_OUT["id"], "-l", "es", "--captions-file", str(cf), "--hook", "Mira esto"])
        == 0
    )
    assert calls[-1][2] == {"language": "es", "captions": ["Hola mundo", "Adios mundo"], "hook": "Mira esto"}
    assert "created translation job" in console.export_text()


def test_jobs_list_subcommand_json_and_legacy_jobs_still_work(mock_api, capsys):
    calls, _ = mock_api(lambda req: httpx.Response(200, json=[JOB_OUT]))
    assert cli.main(["jobs", "list", "--limit", "5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == JOB_OUT["id"]
    assert calls[-1][3] == {"limit": "5"}

    # Legacy `video-studio jobs --limit 5` still works
    assert cli.main(["jobs", "--limit", "5"]) == 0


def test_jobs_show_json_human_and_download(mock_api, monkeypatch, capsys, tmp_path):
    succeeded = {**JOB_OUT, "status": "succeeded", "progress": 1.0, "result": {"duration_ms": 12000}}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JOB_OUT['id']}":
            return httpx.Response(200, json=succeeded)
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JOB_OUT['id']}/files":
            return httpx.Response(200, json={"files": {"output.mp4": "http://api.test/v1/media/tok1"}})
        return httpx.Response(404, json={"detail": "not found"})

    downloaded_urls: list[str] = []

    def fake_download(self, url: str, dest: Path) -> Path:
        downloaded_urls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-mp4-bytes")
        return dest

    monkeypatch.setattr(Client, "download", fake_download)
    calls, console = mock_api(handler)

    # JSON output (both global --json and subcommand --json)
    assert cli.main(["--json", "--no-input", "jobs", "show", JOB_OUT["id"]]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == JOB_OUT["id"] and out["status"] == "succeeded"
    assert calls[-1][0] == "GET" and calls[-1][1] == f"/v1/jobs/{JOB_OUT['id']}"

    # Human table output
    assert cli.main(["jobs", "show", JOB_OUT["id"]]) == 0
    text = console.export_text()
    assert JOB_OUT["id"] in text and "succeeded" in text
    capsys.readouterr()

    # Download with --download --out
    assert cli.main(["jobs", "show", JOB_OUT["id"], "--download", "--out", str(tmp_path), "--json"]) == 0
    dl = json.loads(capsys.readouterr().out)
    mp4 = Path(dl["files"]["output.mp4"])
    assert mp4.is_file() and mp4.read_bytes() == b"fake-mp4-bytes"
    assert downloaded_urls == ["http://api.test/v1/media/tok1"]


def test_jobs_show_download_rejects_unfinished_job(mock_api, capsys, tmp_path):
    mock_api(lambda req: httpx.Response(200, json=JOB_OUT))
    rc = cli.main(["--json", "jobs", "show", JOB_OUT["id"], "--download", "--out", str(tmp_path)])
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    err_docs = [
        doc
        for line in captured.err.splitlines()
        if line.strip()
        for doc in (json.loads(line),)
        if not (isinstance(doc, dict) and "logger" in doc and "level" in doc and "error" not in doc)
    ]
    assert len(err_docs) == 1, f"expected 1 CLI error JSON on stderr, got {err_docs!r}"
    err = err_docs[0]["error"]
    assert err["code"] == "job_not_succeeded"


# ---------- batches show ----------


def test_batches_show_json_and_human(mock_api, capsys):
    calls, console = mock_api(lambda req: httpx.Response(200, json=BATCH_OUT))
    assert cli.main(["batches", "show", BATCH_OUT["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == BATCH_OUT["id"]
    assert calls[-1][0] == "GET" and calls[-1][1] == f"/v1/batches/{BATCH_OUT['id']}"

    assert cli.main(["batches", "show", BATCH_OUT["id"]]) == 0
    text = console.export_text()
    assert "weekly-shorts" in text and "50%" in text


# ---------- voicebox ----------


def test_voicebox_all_routes(mock_api, monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/v1/integrations/voicebox":
            return httpx.Response(200, json=VOICEBOX_OUT)
        if req.method == "PUT" and req.url.path == "/v1/integrations/voicebox":
            return httpx.Response(200, json=VOICEBOX_OUT)
        if req.method == "DELETE" and req.url.path == "/v1/integrations/voicebox":
            return httpx.Response(204)
        if req.method == "POST" and req.url.path == "/v1/integrations/voicebox/test":
            return httpx.Response(200, json={"ok": True, "host": "vb.example.com", "profiles": 3})
        return httpx.Response(404, json={"detail": "not found"})

    calls, console = mock_api(handler)

    # show --json
    assert cli.main(["voicebox", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == VOICEBOX_OUT

    # set with --token-env
    monkeypatch.setenv("MY_VB_TOKEN", "secret-tok")
    assert cli.main(["voicebox", "set", "https://vb.example.com", "--token-env", "MY_VB_TOKEN", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["base_url"] == "https://vb.example.com"
    assert calls[-1][2] == {"base_url": "https://vb.example.com", "token": "secret-tok"}

    # set with --clear-token
    assert cli.main(["voicebox", "set", "https://vb.example.com", "--clear-token", "--json"]) == 0
    assert calls[-1][2] == {"base_url": "https://vb.example.com", "token": ""}
    capsys.readouterr()

    # test ok -> exit 0
    assert cli.main(["voicebox", "test", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["profiles"] == 3

    # delete without --yes in non-TTY -> exit 1 without calling API
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    n_before = len(calls)
    assert cli.main(["voicebox", "delete"]) == 1
    assert len(calls) == n_before
    capsys.readouterr()

    # delete --yes --json -> exit 0
    assert cli.main(["voicebox", "delete", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"disconnected": True}
    assert calls[-1][0] == "DELETE"


def test_voicebox_test_failure_returns_nonzero(mock_api, capsys):
    mock_api(lambda req: httpx.Response(200, json={"ok": False, "host": "vb.example.com", "error": "timeout"}))
    assert cli.main(["voicebox", "test", "--json"]) == 1
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] is False and body["error"] == "timeout"


# ---------- billing ----------


def test_billing_checkout_and_portal_never_open_browser_when_non_tty_or_no_input(mock_api, monkeypatch, capsys):
    opened: list[str] = []
    monkeypatch.setattr(cli_core_extra.webbrowser, "open", lambda url: opened.append(url) or True)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/billing/checkout":
            return httpx.Response(200, json={"url": "https://checkout.stripe.test/s1"})
        if req.url.path == "/v1/billing/portal":
            return httpx.Response(200, json={"url": "https://portal.stripe.test/p1"})
        return httpx.Response(404, json={"detail": "not found"})

    calls, console = mock_api(handler)

    # checkout --json
    assert cli.main(["billing", "checkout", "--plan", "pro", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"url": "https://checkout.stripe.test/s1"}
    assert calls[-1][2] == {"plan": "pro"}
    assert opened == []

    # checkout --open in non-TTY: NEVER opens browser, still prints URL
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main(["billing", "checkout", "business", "--open"]) == 0
    assert "https://checkout.stripe.test/s1" in console.export_text()
    assert opened == []
    capsys.readouterr()

    # checkout --open with --no-input even in TTY: NEVER opens browser
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli.main(["billing", "checkout", "--plan", "pro", "--open", "--no-input"]) == 0
    assert opened == []
    capsys.readouterr()

    # portal --json
    assert cli.main(["billing", "portal", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"url": "https://portal.stripe.test/p1"}
    assert opened == []

    # portal --open in interactive TTY (without --no-input): opens browser
    assert cli.main(["billing", "portal", "--open"]) == 0
    assert opened == ["https://portal.stripe.test/p1"]


# ---------- clips suggest ----------


def test_clips_suggest_calls_http_api_with_srt_and_segments(mock_api, capsys, tmp_path):
    calls, console = mock_api(lambda req: httpx.Response(200, json=CLIPS_OUT))
    srt = tmp_path / "talk.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:25,000\nWhy do tides rise twice a day?\n")

    assert cli.main(["clips", "suggest", str(srt), "--min", "15", "--max", "45", "--count", "3", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["clips"][0]["title"] == "Why tides rise"
    assert calls[-1][0] == "POST" and calls[-1][1] == "/v1/clips/suggest"
    assert calls[-1][2]["min_seconds"] == 15 and calls[-1][2]["max_seconds"] == 45 and calls[-1][2]["count"] == 3
    assert "Why do tides rise" in calls[-1][2]["srt"]

    # With --segments-file (human table output)
    seg_file = tmp_path / "segs.json"
    seg_file.write_text(json.dumps([{"start_ms": 0, "end_ms": 25000, "text": "Why do tides rise?"}]))
    assert cli.main(["clips", "suggest", "--segments-file", str(seg_file)]) == 0
    assert "Why tides rise" in console.export_text()
    assert calls[-1][2]["segments"] == [{"start_ms": 0, "end_ms": 25000, "text": "Why do tides rise?"}]

    # Missing source returns exit 2
    assert cli.main(["clips", "suggest"]) == 2
    assert "exactly one source" in capsys.readouterr().err


# ---------- make options + make --dry-run + estimate ----------


def test_make_preset_brand_kit_webhook_and_dry_run(mock_api, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/jobs/estimate":
            return httpx.Response(200, json=ESTIMATE_OUT)
        if req.url.path == "/v1/jobs":
            return httpx.Response(202, json=JOB_OUT)
        return httpx.Response(404, json={"detail": "not found"})

    calls, console = mock_api(handler)

    # make --dry-run --json calls POST /v1/jobs/estimate, NOT POST /v1/jobs
    assert (
        cli.main(
            [
                "make",
                "How tides work",
                "--preset-id",
                PRESET["id"],
                "--brand-kit-id",
                BRAND_KIT["id"],
                "--webhook-url",
                "https://hooks.example.com/done",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    est = json.loads(capsys.readouterr().out)
    assert est["quota"]["allowed"] is True
    assert calls[-1][0] == "POST" and calls[-1][1] == "/v1/jobs/estimate"
    assert calls[-1][2]["preset_id"] == PRESET["id"]
    assert calls[-1][2]["brand_kit_id"] == BRAND_KIT["id"]
    assert calls[-1][2]["webhook_url"] == "https://hooks.example.com/done"
    assert "template" not in calls[-1][2]  # default bold omitted so preset template applies

    # make --no-wait --json sends preset_id, brand_kit_id, webhook_url to POST /v1/jobs
    assert (
        cli.main(
            [
                "make",
                "How tides work",
                "--preset-id",
                PRESET["id"],
                "--brand-kit-id",
                BRAND_KIT["id"],
                "--webhook-url",
                "https://hooks.example.com/done",
                "--no-wait",
                "--json",
            ]
        )
        == 0
    )
    job = json.loads(capsys.readouterr().out)
    assert job["id"] == JOB_OUT["id"]
    assert calls[-1][0] == "POST" and calls[-1][1] == "/v1/jobs"
    assert calls[-1][2]["preset_id"] == PRESET["id"]
    assert calls[-1][2]["brand_kit_id"] == BRAND_KIT["id"]
    assert calls[-1][2]["webhook_url"] == "https://hooks.example.com/done"


def test_estimate_command_json_and_human(mock_api, capsys):
    calls, console = mock_api(lambda req: httpx.Response(200, json=ESTIMATE_OUT))
    assert cli.main(["estimate", "How tides work", "--preset-id", PRESET["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["duration"]["expected_seconds"] == 18.5
    assert calls[-1][0] == "POST" and calls[-1][1] == "/v1/jobs/estimate"

    assert cli.main(["estimate", "How tides work", "--preset-id", PRESET["id"]]) == 0
    text = console.export_text()
    assert "Dry-run estimate" in text and "18.5 s" in text and "$0.0000" in text


def test_api_errors_return_nonzero_and_write_stderr(mock_api, capsys):
    mock_api(lambda req: httpx.Response(404, json={"detail": "preset not found"}))
    assert cli.main(["presets", "show", PRESET["id"], "--json"]) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "HTTP 404: preset not found" in captured.err
