"""Unit and route tests for Fish Audio Voice Agent & WhatsApp integration (`fish_agent.py` / `fish_agent_api.py`)."""

from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from video_studio.api import app, current_tenant, get_session
from video_studio.cli import main as cli_main
from video_studio.config import Settings, get_settings
from video_studio.fish_agent import (
    DEFAULT_AGENT_NAME,
    DEFAULT_VOICE_ID,
    FishAgentClient,
    FishAgentError,
    FishWebhookSignatureError,
    build_agent_config,
    build_tool_specs,
    clear_seen_events,
    normalize_agent_tts_model,
    resolve_studio_base_url,
    run_voice_research,
    sign_fish_webhook,
    verify_fish_webhook,
)


class _DummySession:
    def rollback(self) -> None:
        pass


@pytest.fixture
def api_client(monkeypatch, database):
    """FastAPI TestClient with tenant & session overrides. Webhook dedupe is a database ledger, so the schema migrates.

    The LLM budget is a database ledger (tests/test_llm_budget.py covers it against Postgres), so it is a no-op here."""
    tenant_id = uuid.uuid4()
    app.dependency_overrides[current_tenant] = lambda: tenant_id
    app.dependency_overrides[get_session] = lambda: _DummySession()
    monkeypatch.setattr("video_studio.fish_agent_api.spend_llm_call", lambda *args, **kwargs: None)
    clear_seen_events()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        clear_seen_events()


def test_verify_fish_webhook_valid_and_rotation():
    secret = "whsec_test_secret_123"
    payload = b'{"event_type":"call.ended","event_id":"evt_1","session_id":"sess_1"}'
    ts = 1_760_000_000
    sig = sign_fish_webhook(secret, ts, payload)
    parsed = verify_fish_webhook(payload, sig, secret, now=ts + 10)
    assert parsed["event_type"] == "call.ended"
    assert parsed["event_id"] == "evt_1"

    # Rotation window: header has an older v1 signature plus the active v1 signature
    rotated_header = f"t={ts},v1=0000000000000000000000000000000000000000000000000000000000000000,{sig.split(',')[1]}"
    parsed_rot = verify_fish_webhook(payload, rotated_header, secret, now=ts + 5)
    assert parsed_rot["session_id"] == "sess_1"


@pytest.mark.parametrize(
    ("header", "secret", "now_offset", "body", "match"),
    [
        (None, "sec", 0, b"{}", "missing X-Fish-Webhook-Signature"),
        ("t=100,v1=abc", "", 0, b"{}", "webhook secret is not configured"),
        ("invalid-header", "sec", 0, b"{}", "malformed X-Fish-Webhook-Signature"),
        ("t=notanint,v1=abc", "sec", 0, b"{}", "invalid webhook timestamp"),
        ("t=1000,v1=abc", "sec", 301, b"{}", "outside replay tolerance"),
        ("t=1000,v1=abc", "sec", -301, b"{}", "outside replay tolerance"),
        ("t=1000,v1=deadbeef", "sec", 0, b"{}", "signature mismatch"),
    ],
)
def test_verify_fish_webhook_rejections(header, secret, now_offset, body, match):
    with pytest.raises(FishWebhookSignatureError, match=match):
        verify_fish_webhook(body, header, secret, now=1000 + now_offset)


def test_resolve_studio_base_url_validation():
    default_settings = Settings(public_base_url="http://localhost:8080")
    assert resolve_studio_base_url(None, default_settings) == "https://studio.medicalrxlab.com"
    assert resolve_studio_base_url("https://studio.example.com/", default_settings) == "https://studio.example.com"

    with pytest.raises(FishAgentError, match="must use https://"):
        resolve_studio_base_url("http://studio.example.com", default_settings)
    with pytest.raises(FishAgentError, match="public host"):
        resolve_studio_base_url("https://localhost:8443", default_settings)
    with pytest.raises(FishAgentError, match="credentials"):
        resolve_studio_base_url("https://user:pass@studio.example.com", default_settings)


def test_normalize_agent_tts_model():
    assert normalize_agent_tts_model("drama-3") == "drama-3"
    assert normalize_agent_tts_model("s2.1-pro") == "s2.1-pro"
    assert normalize_agent_tts_model("s2.1-pro-free") == "s2.1-pro"
    assert normalize_agent_tts_model("") == "drama-3"


def test_build_tool_specs_and_agent_config():
    tools = build_tool_specs("https://studio.medicalrxlab.com", studio_api_key="vs_live_token_123")
    names = [t["name"] for t in tools]
    assert names == [
        "research_topic",
        "create_video",
        "create_draft",
        "render_draft",
        "write_script",
        "list_videos",
        "get_video_status",
        "list_templates",
        "studio_action",
    ]
    for tool in tools:
        assert tool["headers"] == [
            {"name": "Authorization", "value": "Bearer vs_live_token_123", "kind": "authorization_bearer"}
        ]
        assert tool["url"].startswith("https://studio.medicalrxlab.com/v1/")

    cfg = build_agent_config(
        tool_ids=["t1", "t2"],
        studio_base_url="https://studio.medicalrxlab.com",
        voice_id=DEFAULT_VOICE_ID,
        tts_model="drama-3",
        webhook_secret="whsec_xyz",
    )
    assert cfg["voice"]["voice_id"] == DEFAULT_VOICE_ID
    assert cfg["voice"]["tts_model"] == "drama-3"
    assert cfg["tools"]["tool_ids"] == ["t1", "t2"]
    assert cfg["webhooks"]["conversation_init"]["secret"] == "whsec_xyz"
    assert cfg["webhooks"]["post_call"][0]["secret"] == "whsec_xyz"


def test_run_voice_research_general_and_medical(monkeypatch):
    cfg = Settings(script_provider="deterministic", openrouter_api_key="")
    res = run_voice_research("How honeybees build hexagonal combs", mode="general", settings=cfg)
    assert res["mode_used"] == "general"
    assert res["medical"] is False
    assert len(res["key_points"]) >= 1
    assert len(res["suggested_angles"]) == 3

    # Explicit medical mode without VS_OPENROUTER_API_KEY raises 503
    with pytest.raises(FishAgentError) as exc_info:
        run_voice_research("BPC-157 tendon healing", mode="medical", settings=cfg)
    assert exc_info.value.status_code == 503

    # Auto mode on medical subject without OpenRouter key falls back cleanly with educational disclaimer
    auto_med = run_voice_research("BPC-157 tendon healing", mode="auto", settings=cfg)
    assert auto_med["medical"] is True
    assert auto_med["mode_used"] == "general"
    assert "not medical advice" in (auto_med["disclaimer"] or "").lower()

    # Medical mode with _build_medical_fact_sheet mocked returns verified clinical claims and sources
    fake_sheet = SimpleNamespace(
        subjects=[SimpleNamespace(name="Semaglutide", kind="drug")],
        regulatory=[
            SimpleNamespace(subject="Semaglutide", fda_status="approved", brands=["Ozempic", "Wegovy"]),
        ],
        claims=[
            SimpleNamespace(evidence_level="human_rct", text="Reduces HbA1c and body weight in randomized trials."),
        ],
        sources={
            "PMID:33567185": SimpleNamespace(
                id="PMID:33567185",
                kind="pubmed",
                title="Once-Weekly Semaglutide in Adults with Overweight or Obesity",
                year=2021,
                url="https://pubmed.ncbi.nlm.nih.gov/33567185/",
            )
        },
    )
    import video_studio.fish_agent as fa_mod

    monkeypatch.setattr(fa_mod, "_build_medical_fact_sheet", lambda topic, cfg: fake_sheet)
    med_cfg = Settings(script_provider="deterministic", openrouter_api_key="or-test-key")
    med_res = run_voice_research("Semaglutide clinical trials", mode="medical", settings=med_cfg)
    assert med_res["mode_used"] == "medical"
    assert med_res["medical"] is True
    assert med_res["sources"][0]["id"] == "PMID:33567185"
    assert "[human_rct]" in med_res["key_points"][0]


def test_api_research_and_webhooks(api_client, monkeypatch):
    # 1. POST /v1/research
    r = api_client.post("/v1/research", json={"topic": "Why octopuses have three hearts", "mode": "general"})
    assert r.status_code == 200
    body = r.json()
    assert body["topic"] == "Why octopuses have three hearts"
    assert body["mode_used"] == "general"
    assert len(body["suggested_angles"]) == 3

    # Invalid short topic -> 422
    r_bad = api_client.post("/v1/research", json={"topic": "ab"})
    assert r_bad.status_code == 422

    # 1b. GET /v1/fish-agent/status & POST /v1/fish-agent/action (unified entrance point)
    r_status = api_client.get("/v1/fish-agent/status")
    assert r_status.status_code == 200
    assert len(r_status.json()["actions"]) >= 30

    r_act = api_client.post("/v1/fish-agent/action", json={"action": "list_templates", "arguments": "{}"})
    assert r_act.status_code == 200
    assert r_act.json()["ok"] is True
    assert isinstance(r_act.json()["result"], list)

    r_act_res = api_client.post(
        "/v1/fish-agent/action",
        json={"action": "research_topic", "arguments": '{"topic": "Deep sea bioluminescence", "mode": "general"}'},
    )
    assert r_act_res.status_code == 200
    assert r_act_res.json()["result"]["topic"] == "Deep sea bioluminescence"

    # Destructive / grant-gated action without confirm=true -> 409
    r_unconfirmed = api_client.post(
        "/v1/fish-agent/action",
        json={"action": "cancel_job", "arguments": {"job_id": str(uuid.uuid4())}, "confirm": False},
    )
    assert r_unconfirmed.status_code == 409

    # 1c. GET /fish-agent/preview HTML console & POST /v1/fish-agent/session
    r_prev = api_client.get("/fish-agent/preview")
    assert r_prev.status_code == 200
    assert "<fish-agent" in r_prev.text

    import video_studio.fish_agent_api as fa_api_mod

    class _SessionClient:
        def __init__(self, key: str) -> None:
            self.key = key

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def create_session(self, agent_id: str, **kwargs):
            return {
                "session_id": "sess_preview_1",
                "expires_at": "2026-12-01T00:00:00Z",
                "max_duration_seconds": 1800,
                "transport": "livekit",
                "livekit_url": "wss://fish-agent.livekit.cloud",
                "token": "lk_jwt_test",
            }

    monkeypatch.setattr(get_settings(), "fish_api_key", "fk_live_test")
    monkeypatch.setattr(get_settings(), "fish_agent_id", "ag_live_1")
    monkeypatch.setattr(fa_api_mod, "FishAgentClient", _SessionClient)
    r_sess = api_client.post("/v1/fish-agent/session", json={"client_timezone": "America/Denver"})
    assert r_sess.status_code == 200
    assert r_sess.json()["session_id"] == "sess_preview_1"
    assert r_sess.json()["transport"] == "livekit"

    # 2. Inbound & post-call webhooks with HMAC secret enabled
    secret = "whsec_live_fish_test"
    monkeypatch.setattr(get_settings(), "fish_webhook_secret", secret)

    inbound_payload = json.dumps(
        {
            "event_type": "call.inbound",
            "session_id": "sess_whatsapp_1",
            "from_number": "+14155550123",
            "to_number": "+14155550199",
            "channel": "whatsapp",
        }
    ).encode("utf-8")
    import time

    now_ts = int(time.time())
    sig = sign_fish_webhook(secret, now_ts, inbound_payload)

    # Missing signature -> 401
    r_unauth = api_client.post("/v1/fish-agent/webhooks/inbound", content=inbound_payload)
    assert r_unauth.status_code == 401

    # Valid signature -> 200 with dynamic_variables
    r_in = api_client.post(
        "/v1/fish-agent/webhooks/inbound",
        content=inbound_payload,
        headers={"X-Fish-Webhook-Signature": sig, "Content-Type": "application/json"},
    )
    assert r_in.status_code == 200
    assert r_in.json()["dynamic_variables"]["caller_number"] == "+14155550123"
    assert r_in.json()["dynamic_variables"]["channel"] == "whatsapp"

    # Post-call event + duplicate detection
    ended_payload = json.dumps(
        {
            "event_type": "call.ended",
            "event_id": "evt_unique_99",
            "session_id": "sess_whatsapp_1",
            "channel": "whatsapp",
        }
    ).encode("utf-8")
    sig_end = sign_fish_webhook(secret, now_ts, ended_payload)

    r_ev1 = api_client.post(
        "/v1/fish-agent/webhooks/events",
        content=ended_payload,
        headers={"X-Fish-Webhook-Signature": sig_end, "Content-Type": "application/json"},
    )
    assert r_ev1.status_code == 200
    assert r_ev1.json() == {
        "received": True,
        "duplicate": False,
        "event_type": "call.ended",
        "session_id": "sess_whatsapp_1",
    }

    r_ev2 = api_client.post(
        "/v1/fish-agent/webhooks/events",
        content=ended_payload,
        headers={"X-Fish-Webhook-Signature": sig_end, "Content-Type": "application/json"},
    )
    assert r_ev2.status_code == 200
    assert r_ev2.json()["duplicate"] is True


WEBHOOK_PATHS = ("/v1/fish-agent/webhooks/inbound", "/v1/fish-agent/webhooks/events")


def _webhook_body(event_id: str = "evt_guard_1") -> bytes:
    return json.dumps(
        {"event_type": "call.ended", "event_id": event_id, "session_id": "sess_guard", "channel": "whatsapp"}
    ).encode("utf-8")


def test_webhooks_fail_closed_when_the_secret_is_unset(api_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "fish_webhook_secret", "")
    body = _webhook_body()
    signed = sign_fish_webhook("whsec_anything", int(time.time()), body)
    for path in WEBHOOK_PATHS:
        unsigned = api_client.post(path, content=body)
        assert unsigned.status_code == 503, path
        assert api_client.post(path, content=body, headers={"X-Fish-Webhook-Signature": signed}).status_code == 503


def test_webhooks_reject_missing_invalid_and_stale_signatures(api_client, monkeypatch):
    secret = "whsec_guard_secret"
    monkeypatch.setattr(get_settings(), "fish_webhook_secret", secret)
    body = _webhook_body("evt_guard_reject")
    now_ts = int(time.time())
    good = sign_fish_webhook(secret, now_ts, body)
    wrong_secret = sign_fish_webhook("whsec_wrong", now_ts, body)
    stale = sign_fish_webhook(secret, now_ts - 3600, body)
    tampered = sign_fish_webhook(secret, now_ts, body.replace(b"evt_guard_reject", b"evt_forged"))
    for path in WEBHOOK_PATHS:
        assert api_client.post(path, content=body).status_code == 401, path
        for bad in (wrong_secret, stale, tampered, "t=abc,v1=00"):
            r = api_client.post(path, content=body, headers={"X-Fish-Webhook-Signature": bad})
            assert r.status_code == 401, (path, bad)
        ok = api_client.post(path, content=body, headers={"X-Fish-Webhook-Signature": good})
        assert ok.status_code == 200, path


def test_duplicate_event_id_is_rejected_across_a_restart(api_client, monkeypatch, database):
    from video_studio import db as db_mod
    from video_studio.fish_agent import mark_event_seen

    secret = "whsec_restart_secret"
    monkeypatch.setattr(get_settings(), "fish_webhook_secret", secret)
    body = _webhook_body("evt_restart_99")
    sig = sign_fish_webhook(secret, int(time.time()), body)
    headers = {"X-Fish-Webhook-Signature": sig}

    assert mark_event_seen(None) is False
    assert mark_event_seen(None) is False
    assert api_client.post(WEBHOOK_PATHS[1], content=body, headers=headers).json()["duplicate"] is False

    # Simulate a worker restart: drop every engine and pool so the next call starts from a fresh connection.
    db_mod.get_engine().dispose()
    db_mod.get_engine.cache_clear()
    db_mod._sessionmaker.cache_clear()

    assert mark_event_seen("evt_restart_99") is True
    r = api_client.post(WEBHOOK_PATHS[1], content=body, headers=headers)
    assert r.status_code == 200
    assert r.json()["duplicate"] is True
    assert mark_event_seen("evt_restart_100") is False


def test_fish_agent_client_provisioning_and_whatsapp_binding():
    """Verify full idempotent tool sync, agent creation/update, publish, and WhatsApp binding via MockTransport."""
    state: dict[str, Any] = {
        "tools": [
            {
                "tool_id": "tool_existing_1",
                "name": "research_topic",
                "method": "POST",
                "url": "https://studio.medicalrxlab.com/v1/research",
            }
        ],
        "agents": [],
        "phones": [
            {
                "phone_number_id": "ph_whatsapp_1",
                "provider": "whatsapp",
                "phone_number": "+14155550100",
                "agent_id": None,
            }
        ],
        "published": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if method == "GET" and path == "/v1/agent/tools":
            return httpx.Response(200, json={"tools": state["tools"], "has_more": False})
        if method == "PATCH" and path.startswith("/v1/agent/tools/"):
            tid = path.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode())
            updated = {"tool_id": tid, **body}
            return httpx.Response(200, json=updated)
        if method == "POST" and path == "/v1/agent/tools":
            body = json.loads(request.content.decode())
            tid = f"tool_{len(state['tools']) + 1}"
            created = {"tool_id": tid, **body}
            state["tools"].append(created)
            return httpx.Response(201, json=created)
        if method == "GET" and path == "/v1/agent/agents":
            return httpx.Response(200, json={"agents": state["agents"], "has_more": False})
        if method == "POST" and path == "/v1/agent/agents":
            body = json.loads(request.content.decode())
            agent = {
                "agent_id": "ag_new_123",
                "name": body["name"],
                "status": "active",
                "publication_state": "draft",
            }
            state["agents"].append(agent)
            return httpx.Response(201, json=agent)
        if method == "GET" and path == "/v1/agent/agents/ag_new_123":
            return httpx.Response(200, json=state["agents"][0])
        if method == "PATCH" and path == "/v1/agent/agents/ag_new_123/config":
            return httpx.Response(200, json={"ok": True})
        if method == "POST" and path == "/v1/agent/agents/ag_new_123/publish":
            state["published"] += 1
            state["agents"][0]["publication_state"] = "live"
            return httpx.Response(201, json={"version_number": state["published"]})
        if method == "GET" and path == "/v1/agent/phone-numbers":
            return httpx.Response(200, json={"phone_numbers": state["phones"], "has_more": False})
        if method == "PATCH" and path == "/v1/agent/phone-numbers/ph_whatsapp_1":
            body = json.loads(request.content.decode())
            state["phones"][0]["agent_id"] = body["agent_id"]
            return httpx.Response(200, json=state["phones"][0])
        return httpx.Response(404, json={"detail": f"unhandled {method} {path}"})

    transport = httpx.MockTransport(handler)
    http = httpx.Client(base_url="https://api.fish.audio", transport=transport)
    with FishAgentClient("fish_test_key", http=http) as client:
        out = client.provision_studio_agent(
            studio_base_url="https://studio.medicalrxlab.com",
            studio_api_key="vs_key_abc",
            webhook_secret="whsec_123",
            settings=Settings(fish_api_key="fish_test_key"),
        )
        assert out["agent_id"] == "ag_new_123"
        assert out["created"] is True
        assert out["publication_state"] == "live"
        assert out["published_version_number"] == 1
        assert len(out["tools"]) == 9
        assert out["bound_phone_number"]["phone_number_id"] == "ph_whatsapp_1"
        assert out["bound_phone_number"]["agent_id"] == "ag_new_123"

        # Second run updates existing agent idempotently
        out2 = client.provision_studio_agent(
            studio_base_url="https://studio.medicalrxlab.com",
            studio_api_key="vs_key_abc",
            settings=Settings(fish_api_key="fish_test_key"),
        )
        assert out2["created"] is False
        assert out2["published_version_number"] == 2
    http.close()


def test_cli_fish_agent_commands(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, key: str) -> None:
            self.key = key

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def list_agents(self):
            return [{"agent_id": "ag_1", "name": DEFAULT_AGENT_NAME, "status": "active", "publication_state": "live"}]

        def list_tools(self):
            return [
                {
                    "tool_id": "t_1",
                    "name": "research_topic",
                    "method": "POST",
                    "url": "https://studio.medicalrxlab.com/v1/research",
                    "used_by": 1,
                }
            ]

        def list_phone_numbers(self):
            return []

        def bind_phone_number(self, phone_id: str, agent_id: str):
            return {"phone_number_id": phone_id, "agent_id": agent_id}

    import video_studio.fish_agent as fa_mod

    monkeypatch.setattr(get_settings(), "fish_agent_id", "")
    monkeypatch.setattr(fa_mod, "FishAgentClient", FakeClient)
    rc = cli_main(["fish-agent", "status", "--fish-api-key", "fk_test"])
    assert rc == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["agents"][0]["id"] == "ag_1"

    rc_bind = cli_main(["fish-agent", "bind-whatsapp", "ph_99", "--fish-api-key", "fk_test"])
    assert rc_bind == 0
    bind_out = json.loads(capsys.readouterr().out)
    assert bind_out == {"phone_number_id": "ph_99", "agent_id": "ag_1"}


def test_preview_auto_loopback_session_feed_and_tunnel_isolation(api_client, monkeypatch, tmp_path):
    """Verify local-preview auto-auth cookie+CSRF flow and ensure tunnel/cross-origin requests are rejected."""
    import re

    import video_studio.fish_agent_api as fa_api_mod

    secret_key = "vs_local_preview_secret_do_not_expose_999"
    key_file = tmp_path / "api-key"
    key_file.write_text(secret_key + "\n", encoding="utf-8")
    monkeypatch.setenv("VS_LOCAL_PREVIEW_KEY_FILE", str(key_file))
    monkeypatch.setattr(get_settings(), "fish_api_key", "fk_live_test")
    monkeypatch.setattr(get_settings(), "fish_agent_id", "ag_live_1")

    class _SessionClient:
        def __init__(self, key: str) -> None:
            self.key = key

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def create_session(self, agent_id: str, **kwargs):
            return {
                "session_id": "sess_auto_loopback_1",
                "expires_at": "2026-12-01T00:00:00Z",
                "max_duration_seconds": 1800,
                "transport": "livekit",
                "livekit_url": "wss://fish-agent.livekit.cloud",
                "token": "lk_jwt_auto",
            }

    monkeypatch.setattr(fa_api_mod, "FishAgentClient", _SessionClient)
    monkeypatch.setattr(fa_api_mod, "list_jobs", lambda **_: [])
    monkeypatch.setattr(fa_api_mod, "list_drafts", lambda **_: [])

    # 1. Direct loopback GET /fish-agent/preview mints HttpOnly cookie + CSRF nonce without exposing the vs_... key
    r_prev = api_client.get("/fish-agent/preview")
    assert r_prev.status_code == 200
    assert 'data-auto-connected="true"' in r_prev.text
    assert secret_key not in r_prev.text
    m = re.search(r'data-preview-csrf="([^"]+)"', r_prev.text)
    assert m is not None and m.group(1)
    csrf_nonce = m.group(1)
    assert "vs_preview_session" in r_prev.cookies

    # 2. Missing CSRF header -> 401
    r_no_csrf = api_client.post("/fish-agent/preview/session", json={"client_timezone": "UTC"})
    assert r_no_csrf.status_code == 401

    # 3. Cross-origin Origin header -> 403
    r_cross = api_client.post(
        "/fish-agent/preview/session",
        json={"client_timezone": "UTC"},
        headers={"X-Preview-CSRF": csrf_nonce, "Origin": "https://evil.example"},
    )
    assert r_cross.status_code == 403

    # 4. Tunneled / reverse-proxied requests never auto-connect or issue preview cookies; unauth helpers return 404
    for bad_headers in (
        {"Cf-Ray": "8a000000-DEN"},
        {"X-Forwarded-For": "203.0.113.10"},
        {"Host": "fish-preview.medicalrxlab.com"},
    ):
        r_tun = api_client.get("/fish-agent/preview", headers=bad_headers)
        assert r_tun.status_code == 200
        assert 'data-auto-connected="false"' in r_tun.text
        assert "vs_preview_session" not in r_tun.cookies
        assert (
            api_client.post(
                "/fish-agent/preview/session",
                json={"client_timezone": "UTC"},
                headers={**bad_headers, "X-Preview-CSRF": csrf_nonce},
            ).status_code
            == 404
        )

    # 5. Valid same-origin loopback session & feed succeed with zero manual API key entry
    r_sess = api_client.post(
        "/fish-agent/preview/session",
        json={"client_timezone": "America/Denver"},
        headers={"X-Preview-CSRF": csrf_nonce, "Origin": "http://testserver"},
    )
    assert r_sess.status_code == 200
    assert r_sess.json()["session_id"] == "sess_auto_loopback_1"

    r_feed = api_client.get(
        "/fish-agent/preview/feed",
        headers={"X-Preview-CSRF": csrf_nonce},
    )
    assert r_feed.status_code == 200
    assert r_feed.json() == {"mode": "auto", "jobs": [], "drafts": []}
