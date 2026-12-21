import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from video_studio.agent import budget, runner
from video_studio.config import Settings


def configured(**fields):
    return Settings(
        _env_file=None, agent_enabled=True, agent_provider="ollama", agent_ollama_model="qwen2.5:3b", **fields
    )


@pytest.fixture
def ollama(monkeypatch):
    calls = []
    manifest = {"model_info": {"general.architecture": "qwen2"}, "capabilities": ["completion", "tools"]}

    class Local(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, dict(self.headers), request))
            doc = (
                manifest
                if self.path == "/api/show"
                else {
                    "id": "msg_local",
                    "model": request["model"],
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Done."}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                }
            )
            body = json.dumps(doc).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield configured(agent_ollama_origin=f"http://127.0.0.1:{server.server_port}"), manifest, calls
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_local_sdk_uses_only_its_installed_tool_model(ollama, monkeypatch):
    settings, _, calls = ollama
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "hosted-test-authorization")
    monkeypatch.setenv(
        "ANTHROPIC_CUSTOM_HEADERS", "X-Cloud-Key: hosted-test-token\nAuthorization: Bearer hosted-test-auth"
    )
    with runner.build_client(settings) as client:
        response = client.messages.create(
            model=settings.agent_model_id, max_tokens=16, messages=[{"role": "user", "content": "Hi"}]
        )
    assert response.model == settings.agent_priced_id
    assert [request[0] for request in calls] == ["/api/show", "/v1/messages"]
    assert all("hosted-test" not in str(headers) for _, headers, _ in calls)
    assert calls[0][2] == {"model": "qwen2.5:3b"}


@pytest.mark.parametrize(
    "change",
    [
        {"remote_host": "https://example.com"},
        {"remote_model": "nonlocal"},
        {"capabilities": ["completion"]},
        {"model_info": {}},
    ],
)
def test_remote_or_incompatible_manifest_stops_before_sending_text(ollama, change):
    settings, manifest, calls = ollama
    manifest.update(change)
    with pytest.raises(ValueError, match="installed model"):
        runner.build_client(settings)
    assert [request[0] for request in calls] == ["/api/show"]


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.org",
        "http://8.8.8.8",
        "http://localhost:11434/v1",
        "http://test@127.0.0.1",
        "http://127.0.0.1:0",
    ],
)
def test_local_origin_rejects_other_routes(origin):
    with pytest.raises(ValidationError):
        configured(agent_ollama_origin=origin)


def test_local_costs_and_catalog_do_not_consume_cloud_budget(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_AGENT_PROVIDER", "ollama")
    monkeypatch.setenv("VS_AGENT_ENABLED", "true")
    monkeypatch.setenv("VS_AGENT_OLLAMA_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("VS_AGENT_MONTHLY_BUDGET_USD", "0")
    from video_studio.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    _, key = make_tenant("local model budget")
    assert runner.unavailable_reason(settings) is None
    assert settings.agent_rate_card == "ollama-local"
    assert budget.reservation_micros(settings, 10000) == 0
    assert budget.cost_micros(settings, budget.Usage(5000, 200, 50, 100)) == 0
    reply = client.get("/v1/descript/agent/models", headers=key)
    assert reply.status_code == 200
    assert reply.json()["availableModels"] == [{"id": "auto", "cost": "low"}, {"id": "qwen2.5:3b", "cost": "low"}]
    get_settings.cache_clear()
