"""Tests for src/video_studio/cli_misc_api.py and the appended Client methods.

Covers every route in:
- fish_agent_api.py (9 routes)
- catalog_api.py (4 routes)
- clips_api.py (1 route)
- graphql_api.py (1 route)

Mocks HTTP at the httpx.MockTransport boundary so both CLI argument parsing/output
and Client HTTP serialization/deserialization are verified offline.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig


def _make_client(handler) -> tuple[Client, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def _dispatch(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.Client(
        base_url="http://api.test",
        headers={"Authorization": "Bearer vs_test_key"},
        transport=httpx.MockTransport(_dispatch),
    )
    return Client(ClientConfig("http://api.test", "vs_test_key"), http=http), seen


@pytest.fixture
def console(monkeypatch):
    c = Console(width=300, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: c)
    return c


@pytest.fixture
def mock_http(monkeypatch):
    def _install(handler):
        client, seen = _make_client(handler)
        monkeypatch.setattr(cli, "_client", lambda: client)
        return client, seen

    return _install


# ---------- fish_agent_api.py (9 routes) ----------


def test_fish_agent_api_status_human_and_json(console, mock_http, capsys):
    payload = {
        "configured": True,
        "agent_id": "fa_123",
        "voice_id": "voice_abc",
        "tts_model": "drama-3",
        "webhook_secret_configured": True,
        "studio_base_url": "https://studio.example.com",
        "inbound_webhook_url": "https://studio.example.com/v1/fish-agent/webhooks/inbound",
        "events_webhook_url": "https://studio.example.com/v1/fish-agent/webhooks/events",
        "action_webhook_url": "https://studio.example.com/v1/fish-agent/action",
        "whatsapp_webhook_callback_url": "https://api.fish.audio/webhooks/whatsapp",
        "actions": [
            {
                "name": "research_topic",
                "description": "Research a topic",
                "paid": False,
                "needs_confirmation": False,
            },
            {
                "name": "create_job",
                "description": "Start a render job",
                "paid": True,
                "needs_confirmation": True,
            },
        ],
    }
    _, seen = mock_http(lambda req: httpx.Response(200, json=payload))

    assert cli.main(["fish-agent", "api-status"]) == 0
    assert seen[-1].method == "GET"
    assert seen[-1].url.path == "/v1/fish-agent/status"
    out = console.export_text()
    assert "fa_123" in out and "research_topic" in out and "create_job" in out

    capsys.readouterr()
    assert cli.main(["fish-agent", "api-status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload


def test_fish_agent_session_human_and_json(console, mock_http, capsys):
    resp = {"session_id": "sess_1", "token": "lk_tok", "url": "wss://lk.example.com"}
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))

    assert cli.main(["fish-agent", "session", "--agent-id", "fa_9", "--timezone", "UTC"]) == 0
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/v1/fish-agent/session"
    assert json.loads(seen[-1].content) == {"client_timezone": "UTC", "agent_id": "fa_9"}
    assert "sess_1" in console.export_text()

    capsys.readouterr()
    assert cli.main(["fish-agent", "session", "--json"]) == 0
    assert json.loads(seen[-1].content) == {}
    assert json.loads(capsys.readouterr().out) == resp


def test_fish_agent_session_redacts_token_unless_show_token(console, mock_http, capsys):
    token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.supersecretpayload.sig9876"
    resp = {"session_id": "sess_red", "token": token, "url": "wss://lk.example.com"}
    mock_http(lambda req: httpx.Response(200, json=resp))

    # Default human output masks the bearer token (last 4 chars only)
    assert cli.main(["fish-agent", "session"]) == 0
    out_redacted = console.export_text()
    assert "sess_red" in out_redacted
    assert token not in out_redacted
    assert "supersecretpayload" not in out_redacted
    assert "****9876" in out_redacted

    # --show-token reveals the full token in terminal output
    assert cli.main(["fish-agent", "session", "--show-token"]) == 0
    out_shown = console.export_text()
    assert token in out_shown

    # Short token (<= 8 chars) is fully masked as ****
    mock_http(lambda req: httpx.Response(200, json={"session_id": "sess_short", "token": "lk_tok"}))
    assert cli.main(["fish-agent", "session"]) == 0
    out_short = console.export_text()
    assert "lk_tok" not in out_short
    assert "****" in out_short

    # preview-session also redacts by default and reveals with --show-token
    mock_http(lambda req: httpx.Response(200, json={"session_id": "ps_red", "token": token}))
    assert cli.main(["fish-agent", "preview-session"]) == 0
    out_prev = console.export_text()
    assert token not in out_prev
    assert "****9876" in out_prev
    assert cli.main(["fish-agent", "preview-session", "--show-token"]) == 0
    assert token in console.export_text()


def test_fish_agent_webhook_secret_from_stdin_env_and_argv_warning(console, mock_http, capsys, monkeypatch):
    import io

    resp = {"dynamic_variables": {"channel": "whatsapp"}}
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))
    monkeypatch.delenv("VS_FISH_WEBHOOK_SECRET", raising=False)

    # 1) --webhook-secret in argv still works, warns on stderr, keeps --json stdout pure JSON
    secret_argv = "whsec_argv_secret"
    assert (
        cli.main(["fish-agent", "webhook-inbound", "--channel", "whatsapp", "--webhook-secret", secret_argv, "--json"])
        == 0
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out) == resp
    assert "warning:" in captured.err
    assert "--webhook-secret" in captured.err
    sig = seen[-1].headers["x-fish-webhook-signature"]
    ts, v1 = sig.split(",")
    expected = hmac.new(
        secret_argv.encode(), f"{ts.removeprefix('t=')}.".encode() + seen[-1].content, hashlib.sha256
    ).hexdigest()
    assert v1 == f"v1={expected}"

    # 2) --secret-stdin reads secret cleanly without warning
    secret_stdin = "whsec_stdin_secret"
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{secret_stdin}\n"))
    assert cli.main(["fish-agent", "webhook-inbound", "--channel", "whatsapp", "--secret-stdin", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == resp
    assert "warning:" not in captured.err
    sig = seen[-1].headers["x-fish-webhook-signature"]
    ts, v1 = sig.split(",")
    expected = hmac.new(
        secret_stdin.encode(), f"{ts.removeprefix('t=')}.".encode() + seen[-1].content, hashlib.sha256
    ).hexdigest()
    assert v1 == f"v1={expected}"

    # 3) --webhook-secret-env reads secret from named env var without warning
    secret_env = "whsec_custom_env_secret"
    monkeypatch.setenv("MY_CUSTOM_FISH_SECRET", secret_env)
    assert (
        cli.main(
            [
                "fish-agent",
                "webhook-events",
                "--event-type",
                "call.ended",
                "--webhook-secret-env",
                "MY_CUSTOM_FISH_SECRET",
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out) == resp
    assert "warning:" not in captured.err
    sig = seen[-1].headers["x-fish-webhook-signature"]
    ts, v1 = sig.split(",")
    expected = hmac.new(
        secret_env.encode(), f"{ts.removeprefix('t=')}.".encode() + seen[-1].content, hashlib.sha256
    ).hexdigest()
    assert v1 == f"v1={expected}"

    # 4) Default VS_FISH_WEBHOOK_SECRET env var fallback works without warning
    secret_default = "whsec_vs_env_secret"
    monkeypatch.setenv("VS_FISH_WEBHOOK_SECRET", secret_default)
    assert cli.main(["fish-agent", "webhook-inbound", "--channel", "whatsapp", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == resp
    assert "warning:" not in captured.err
    sig = seen[-1].headers["x-fish-webhook-signature"]
    ts, v1 = sig.split(",")
    expected = hmac.new(
        secret_default.encode(), f"{ts.removeprefix('t=')}.".encode() + seen[-1].content, hashlib.sha256
    ).hexdigest()
    assert v1 == f"v1={expected}"

    # 5) Error cases: empty --secret-stdin, unset env var, or combining --secret-stdin with --payload-file -
    monkeypatch.setattr("sys.stdin", io.StringIO("   \n"))
    assert cli.main(["fish-agent", "webhook-inbound", "--secret-stdin"]) == 2
    assert "empty secret" in capsys.readouterr().err

    assert cli.main(["fish-agent", "webhook-inbound", "--payload-file", "-", "--secret-stdin"]) == 2
    assert "cannot combine" in capsys.readouterr().err

    monkeypatch.delenv("UNSET_SECRET_VAR", raising=False)
    assert cli.main(["fish-agent", "webhook-events", "--webhook-secret-env", "UNSET_SECRET_VAR"]) == 2
    assert "not set or empty" in capsys.readouterr().err


def test_fish_agent_action_inline_and_file_and_confirm(console, mock_http, capsys, tmp_path):
    resp = {"ok": True, "action": "list_jobs", "result": {"jobs": []}}
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))

    assert cli.main(["fish-agent", "action", "list_jobs", "--args", '{"limit": 5}', "--confirm", "--json"]) == 0
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/v1/fish-agent/action"
    assert json.loads(seen[-1].content) == {"action": "list_jobs", "arguments": {"limit": 5}, "confirm": True}
    assert json.loads(capsys.readouterr().out) == resp

    args_file = tmp_path / "args.json"
    args_file.write_text('{"topic": "tides"}', encoding="utf-8")
    assert cli.main(["fish-agent", "action", "research_topic", "--args-file", str(args_file), "--yes"]) == 0
    assert json.loads(seen[-1].content) == {
        "action": "research_topic",
        "arguments": {"topic": "tides"},
        "confirm": True,
    }
    assert "list_jobs" in console.export_text() or "jobs" in console.export_text()


def test_fish_agent_action_invalid_args_exits_2(mock_http, capsys):
    mock_http(lambda req: httpx.Response(200, json={}))
    assert cli.main(["fish-agent", "action", "list_jobs", "--args", "[1,2]"]) == 2
    assert "must be an object" in capsys.readouterr().err


def test_research_human_and_json(console, mock_http, capsys):
    resp = {
        "topic": "How tides work",
        "mode_used": "general",
        "medical": False,
        "title": "How Ocean Tides Work",
        "summary": "Gravity from the moon and sun drives tidal bulges.",
        "key_points": ["Lunar pull dominates", "Spring tides align sun and moon"],
        "suggested_angles": ["3-second myth buster"],
        "script_preview": "Every six hours the sea moves.",
        "sources": [{"id": "s1", "kind": "article", "year": 2025, "title": "NOAA Tides", "url": "https://noaa.gov"}],
        "disclaimer": None,
    }
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))

    assert cli.main(["research", "How tides work", "--mode", "general"]) == 0
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/v1/research"
    assert json.loads(seen[-1].content) == {"topic": "How tides work", "mode": "general"}
    out = console.export_text()
    assert "How Ocean Tides Work" in out and "NOAA Tides" in out

    capsys.readouterr()
    assert cli.main(["research", "How tides work", "--json"]) == 0
    assert json.loads(seen[-1].content) == {"topic": "How tides work", "mode": "auto"}
    assert json.loads(capsys.readouterr().out) == resp


def test_fish_agent_webhook_inbound_signs_and_posts(console, mock_http, capsys):
    resp = {
        "dynamic_variables": {
            "caller_number": "+14155550100",
            "called_number": "+14155550199",
            "channel": "whatsapp",
            "studio_name": "FilmFusion Video Studio",
        }
    }
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))

    secret = "whsec_inbound_test"
    assert (
        cli.main(
            [
                "fish-agent",
                "webhook-inbound",
                "--from-number",
                "+14155550100",
                "--to-number",
                "+14155550199",
                "--channel",
                "whatsapp",
                "--session-id",
                "s1",
                "--webhook-secret",
                secret,
                "--json",
            ]
        )
        == 0
    )
    req = seen[-1]
    assert req.method == "POST"
    assert req.url.path == "/v1/fish-agent/webhooks/inbound"
    sig = req.headers["x-fish-webhook-signature"]
    ts_part, v1_part = sig.split(",")
    ts = ts_part.removeprefix("t=")
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + req.content, hashlib.sha256).hexdigest()
    assert v1_part == f"v1={expected}"
    assert json.loads(capsys.readouterr().out) == resp

    assert cli.main(["fish-agent", "webhook-inbound", "--from-number", "+14155550100"]) == 0
    assert "+14155550100" in console.export_text()


def test_fish_agent_webhook_events_posts_and_explicit_signature(console, mock_http, capsys):
    resp = {"received": True, "duplicate": False, "event_type": "call.ended", "session_id": "sess_7"}
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))

    assert (
        cli.main(
            [
                "fish-agent",
                "webhook-events",
                "--event-id",
                "evt_1",
                "--event-type",
                "call.ended",
                "--session-id",
                "sess_7",
                "--signature",
                "t=100,v1=abc",
                "--json",
            ]
        )
        == 0
    )
    req = seen[-1]
    assert req.method == "POST"
    assert req.url.path == "/v1/fish-agent/webhooks/events"
    assert req.headers["x-fish-webhook-signature"] == "t=100,v1=abc"
    assert json.loads(req.content) == {"event_id": "evt_1", "event_type": "call.ended", "session_id": "sess_7"}
    assert json.loads(capsys.readouterr().out) == resp

    assert cli.main(["fish-agent", "webhook-events", "--event-type", "call.ended"]) == 0
    assert "call.ended" in console.export_text()


def test_fish_agent_preview_page_html_save_and_json(console, mock_http, capsys, tmp_path):
    html = '<!doctype html><body data-auto-connected="true" data-preview-csrf="tok123">Preview</body>'
    _, seen = mock_http(
        lambda req: httpx.Response(
            200,
            text=html,
            headers={"content-type": "text/html; charset=utf-8", "set-cookie": "vs_preview_session=tok123.sig"},
        )
    )
    out_file = tmp_path / "preview.html"
    assert cli.main(["fish-agent", "preview-page", "--out", str(out_file), "--json"]) == 0
    assert seen[-1].method == "GET"
    assert seen[-1].url.path == "/fish-agent/preview"
    assert out_file.read_text(encoding="utf-8") == html
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["auto_connected"] is True
    assert parsed["csrf_token"] == "tok123"
    assert parsed["saved_to"] == str(out_file)

    assert cli.main(["fish-agent", "preview-page"]) == 0
    assert "auto_connected" in console.export_text()


def test_fish_agent_preview_session_and_feed(console, mock_http, capsys):
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/fish-agent/preview/session":
            return httpx.Response(200, json={"session_id": "ps_1", "token": "t1"})
        if req.url.path == "/fish-agent/preview/feed":
            return httpx.Response(
                200,
                json={
                    "mode": "override",
                    "jobs": [
                        {
                            "id": "11111111-aaaa",
                            "status": "succeeded",
                            "template": "bold",
                            "topic": "Ocean tides",
                            "output_url": "http://api.test/v1/media/tok",
                        }
                    ],
                    "drafts": [{"id": "22222222-bbbb", "title": "Honeybees", "job_id": None}],
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    _, seen = mock_http(_handler)

    assert (
        cli.main(
            [
                "fish-agent",
                "preview-session",
                "--timezone",
                "America/Denver",
                "--csrf",
                "csrf1",
                "--cookie",
                "vs_preview_session=c1",
                "--json",
            ]
        )
        == 0
    )
    req = seen[-1]
    assert req.method == "POST"
    assert req.url.path == "/fish-agent/preview/session"
    assert req.headers["x-preview-csrf"] == "csrf1"
    assert req.headers["cookie"] == "vs_preview_session=c1"
    assert json.loads(req.content) == {"client_timezone": "America/Denver"}
    assert json.loads(capsys.readouterr().out)["session_id"] == "ps_1"

    assert cli.main(["fish-agent", "preview-feed", "--csrf", "csrf1", "--cookie", "vs_preview_session=c1"]) == 0
    req = seen[-1]
    assert req.method == "GET"
    assert req.url.path == "/fish-agent/preview/feed"
    out = console.export_text()
    assert "Ocean tides" in out and "Honeybees" in out

    capsys.readouterr()
    assert cli.main(["fish-agent", "preview-feed", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "override"


# ---------- catalog_api.py (4 routes) ----------


def test_catalog_models_types_show_make_like(console, mock_http, capsys):
    models = [
        {
            "id": "fal-ai/ltx-video",
            "name": "LTX-Video",
            "vendor": "fal",
            "kind": "ai-video",
            "wired": True,
            "strengths": "Fast clips",
        },
        {"id": "sora", "name": "Sora", "vendor": "OpenAI", "kind": "ai-video", "wired": False, "strengths": "Planned"},
    ]
    types = [
        {
            "id": "shorts",
            "name": "Short clip",
            "description": "Fast vertical short",
            "templates": ["karaoke"],
            "default_template": "karaoke",
        }
    ]
    detail = {
        "id": "shorts",
        "name": "Short clip",
        "description": "Fast vertical short",
        "default_template": "karaoke",
        "templates": [{"id": "karaoke", "name": "Karaoke"}],
        "references": [
            {
                "id": "ref1",
                "model": "fal-ai/ltx-video",
                "cost_usd": 0.12,
                "prompt": "a bee",
                "url": "https://example.com/1.mp4",
            }
        ],
        "more_like_this": [],
    }
    made = {"type": "shorts", "template": "karaoke", "prompt": "Make a video in the Short clip style about honey."}

    def _handler(req: httpx.Request) -> httpx.Response:
        routes: dict[tuple[str, str], Any] = {
            ("GET", "/v1/catalog/models"): models,
            ("GET", "/v1/catalog/types"): types,
            ("GET", "/v1/catalog/types/shorts"): detail,
            ("POST", "/v1/catalog/types/shorts/make-like"): made,
        }
        key = (req.method, req.url.path)
        if key in routes:
            return httpx.Response(200, json=routes[key])
        return httpx.Response(404, json={"detail": "No style called 'nope'"})

    _, seen = mock_http(_handler)

    assert cli.main(["catalog", "models"]) == 0
    assert "LTX-Video" in console.export_text()

    capsys.readouterr()
    assert cli.main(["catalog", "models", "--wired-only", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [models[0]]

    assert cli.main(["catalog", "types", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == types

    assert cli.main(["catalog", "types"]) == 0
    assert "Short clip" in console.export_text()

    assert cli.main(["catalog", "show", "shorts"]) == 0
    out = console.export_text()
    assert "Karaoke (default)" in out and "ref1" in out

    capsys.readouterr()
    assert cli.main(["catalog", "show", "shorts", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == detail

    assert cli.main(["catalog", "make-like", "shorts", "--topic", "honey", "--json"]) == 0
    assert json.loads(seen[-1].content) == {"topic": "honey"}
    assert json.loads(capsys.readouterr().out) == made

    assert cli.main(["catalog", "make-like", "shorts"]) == 0
    assert json.loads(seen[-1].content) == {}

    assert cli.main(["catalog", "show", "nope"]) == 1
    assert "HTTP 404" in capsys.readouterr().err


# ---------- clips_api.py (1 route) ----------


def test_clip_suggest_srt_and_segments(console, mock_http, capsys, tmp_path):
    resp = {
        "clips": [
            {
                "start_ms": 0,
                "end_ms": 25000,
                "title": "Why bees dance",
                "text": "Bees use a waggle dance to share distance.",
                "score": 0.91,
                "reasons": ["strong hook", "clear payoff"],
                "virality": {
                    "total": 84,
                    "shareability": 80,
                    "hook_strength": 90,
                    "story_quality": 82,
                    "emotional_impact": 84,
                },
            }
        ]
    }
    _, seen = mock_http(lambda req: httpx.Response(200, json=resp))

    srt_file = tmp_path / "talk.srt"
    srt_text = "1\n00:00:00,000 --> 00:00:25,000\nBees use a waggle dance.\n"
    srt_file.write_text(srt_text, encoding="utf-8")

    assert (
        cli.main(["clip-suggest", "--srt", str(srt_file), "--min-seconds", "15", "--max-seconds", "45", "--count", "3"])
        == 0
    )
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/v1/clips/suggest"
    assert json.loads(seen[-1].content) == {
        "srt": srt_text,
        "min_seconds": 15,
        "max_seconds": 45,
        "count": 3,
    }
    out = console.export_text()
    assert "Why bees dance" in out and "84" in out

    capsys.readouterr()
    segs = [{"start_ms": 0, "end_ms": 25000, "text": "Hello world"}]
    assert cli.main(["clip-suggest", "--segments", json.dumps(segs), "--json"]) == 0
    assert json.loads(seen[-1].content)["segments"] == segs
    assert json.loads(capsys.readouterr().out) == resp


def test_clip_suggest_rejects_bad_bounds_and_bad_json(mock_http, capsys):
    mock_http(lambda req: httpx.Response(200, json={"clips": []}))
    assert cli.main(["clip-suggest", "--srt-text", "hi", "--min-seconds", "60", "--max-seconds", "20"]) == 2
    assert "--min-seconds cannot exceed --max-seconds" in capsys.readouterr().err

    assert cli.main(["clip-suggest", "--segments", '{"not": "a list"}']) == 2
    assert "array of objects" in capsys.readouterr().err


# ---------- graphql_api.py (1 route) ----------


def test_graphql_query_variables_and_errors(console, mock_http, capsys, tmp_path):
    _, seen = mock_http(lambda req: httpx.Response(200, json={"data": {"account": {"plan": "pro"}}}))

    assert (
        cli.main(
            [
                "graphql",
                "query GetAccount($id: ID) { account { plan } }",
                "--variables",
                '{"id": "1"}',
                "--operation-name",
                "GetAccount",
                "--json",
            ]
        )
        == 0
    )
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/v1/graphql"
    assert json.loads(seen[-1].content) == {
        "query": "query GetAccount($id: ID) { account { plan } }",
        "variables": {"id": "1"},
        "operationName": "GetAccount",
    }
    assert json.loads(capsys.readouterr().out) == {"data": {"account": {"plan": "pro"}}}

    qfile = tmp_path / "q.graphql"
    qfile.write_text("{ account { plan } }", encoding="utf-8")
    assert cli.main(["graphql", "--query-file", str(qfile)]) == 0
    assert "pro" in console.export_text()

    # GraphQL application-level error returns non-zero while still emitting JSON on stdout in --json mode
    mock_http(lambda req: httpx.Response(200, json={"data": None, "errors": [{"message": "forbidden"}]}))
    capsys.readouterr()
    assert cli.main(["graphql", "--query", "{ secret }", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["message"] == "forbidden"

    assert cli.main(["graphql", "--query", "{ secret }"]) == 1
    assert "forbidden" in capsys.readouterr().err


def test_graphql_requires_exactly_one_query_source(mock_http, capsys):
    mock_http(lambda req: httpx.Response(200, json={"data": {}}))
    assert cli.main(["graphql"]) == 2
    assert "exactly one" in capsys.readouterr().err


# ---------- HTTP error propagation ----------


@pytest.mark.parametrize(
    "argv",
    [
        ["fish-agent", "api-status"],
        ["fish-agent", "session"],
        ["fish-agent", "action", "list_jobs"],
        ["research", "How tides work"],
        ["fish-agent", "webhook-inbound"],
        ["fish-agent", "webhook-events"],
        ["fish-agent", "preview-page"],
        ["fish-agent", "preview-session"],
        ["fish-agent", "preview-feed"],
        ["catalog", "models"],
        ["catalog", "types"],
        ["catalog", "show", "shorts"],
        ["catalog", "make-like", "shorts"],
        ["clip-suggest", "--srt-text", "1\n00:00:00,000 --> 00:00:25,000\nHi\n"],
        ["graphql", "{ account { plan } }"],
    ],
)
def test_every_misc_command_returns_nonzero_on_http_error(argv, mock_http, capsys):
    mock_http(lambda req: httpx.Response(503, json={"detail": "service unavailable"}))
    assert cli.main(argv) == 1
    assert "HTTP 503: service unavailable" in capsys.readouterr().err
