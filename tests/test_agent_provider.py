"""Conversational agent provider (docs/AGENT.md): the Anthropic route and the OpenRouter route (Haiku 5.5 through
OpenRouter's Anthropic-compatible Messages endpoint). The SDK runs against a scripted HTTP transport; nothing reaches
the network or spends money."""

import json
import os
import uuid

import anthropic
import httpx2 as httpx
import pytest

from video_studio.agent import runner
from video_studio.config import Settings

HAIKU_OR = "anthropic/claude-haiku-5.5"
HAIKU_ANTHROPIC = "claude-haiku-5-5"
OR_KEY = "sk-or-test-key-only-for-openrouter"
ANT_KEY = "sk-ant-test-key-only-for-anthropic"


@pytest.fixture(autouse=True)
def no_vs_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("VS_"):
            monkeypatch.delenv(name, raising=False)


def fresh(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


@pytest.mark.parametrize(
    ("keys", "provider"),
    [
        ({"openrouter_api_key": OR_KEY}, "openrouter"),
        ({"anthropic_api_key": ANT_KEY}, "anthropic"),
        ({"openrouter_api_key": OR_KEY, "anthropic_api_key": ANT_KEY}, "anthropic"),
        ({}, "anthropic"),
    ],
)
def test_provider_is_openrouter_only_when_it_is_the_only_key(keys, provider):
    assert fresh(**keys).agent_provider == provider


def test_an_explicit_provider_wins_over_the_keys():
    assert fresh(openrouter_api_key=OR_KEY, agent_provider="anthropic").agent_provider == "anthropic"
    assert (
        fresh(openrouter_api_key=OR_KEY, anthropic_api_key=ANT_KEY, agent_provider="openrouter").agent_provider
        == "openrouter"
    )


def test_env_selects_the_provider(monkeypatch):
    monkeypatch.setenv("VS_OPENROUTER_API_KEY", OR_KEY)
    assert Settings(_env_file=None).agent_provider == "openrouter"
    monkeypatch.setenv("VS_AGENT_PROVIDER", "anthropic")
    assert Settings(_env_file=None).agent_provider == "anthropic"


def test_openrouter_route_names_haiku_5_5_and_has_the_haiku_prices():
    s = fresh(agent_enabled=True, openrouter_api_key=OR_KEY, agent_provider="openrouter")
    assert s.agent_model_id == HAIKU_OR and s.agent_priced_id == HAIKU_OR
    assert (s.agent_input_usd_per_mtok, s.agent_output_usd_per_mtok) == (0.10, 0.50)
    assert runner.unavailable_reason(s) is None


def test_anthropic_route_is_unchanged():
    s = fresh(agent_enabled=True, anthropic_api_key=ANT_KEY)
    assert s.agent_model_id == HAIKU_ANTHROPIC and s.agent_priced_id == HAIKU_ANTHROPIC
    assert runner.unavailable_reason(s) is None


def test_openrouter_route_without_its_key_says_so():
    s = fresh(agent_enabled=True, anthropic_api_key=ANT_KEY, agent_provider="openrouter")
    assert "no API key" in runner.unavailable_reason(s)


def test_a_changed_openrouter_model_without_prices_turns_the_agent_off():
    s = fresh(
        agent_enabled=True,
        openrouter_api_key=OR_KEY,
        agent_provider="openrouter",
        agent_openrouter_model="anthropic/claude-opus-5.5",
    )
    assert "no prices" in runner.unavailable_reason(s)


def test_openrouter_client_points_at_openrouter_with_its_own_key():
    s = fresh(agent_enabled=True, openrouter_api_key=OR_KEY, agent_provider="openrouter")
    client = runner.build_client(s)
    assert str(client.base_url).rstrip("/") == "https://openrouter.ai/api"
    assert client.api_key == OR_KEY


class Recorder:
    """Records every request the SDK sends and answers with a minimal Messages reply."""

    def __init__(self, model: str) -> None:
        self.model, self.requests = model, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = {
            "id": f"msg_{uuid.uuid4().hex[:12]}",
            "type": "message",
            "role": "assistant",
            "model": self.model,
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 2},
        }
        return httpx.Response(200, json=body)


@pytest.fixture
def wire(monkeypatch):
    """Route the real SDK's HTTP through a scripted transport. The returned recorder holds every request."""
    real = anthropic.Anthropic
    holder: dict[str, Recorder] = {}

    def make(**kw):
        kw["http_client"] = httpx.Client(transport=httpx.MockTransport(holder["rec"]))
        return real(**kw)

    def install(model: str) -> Recorder:
        holder["rec"] = Recorder(model)
        monkeypatch.setattr(anthropic, "Anthropic", make)
        return holder["rec"]

    return install


def test_openrouter_route_sends_haiku_5_5_to_openrouter_through_the_agent_call(wire):
    rec = wire(HAIKU_OR)
    s = fresh(agent_enabled=True, openrouter_api_key=OR_KEY, agent_provider="openrouter")
    response = runner._call(s, runner.build_client(s), uuid.uuid4(), "", [], [{"role": "user", "content": "hi"}], 10.0)
    assert response is not None and response.model == HAIKU_OR
    (request,) = rec.requests
    assert str(request.url) == "https://openrouter.ai/api/v1/messages"
    assert json.loads(request.content)["model"] == HAIKU_OR
    assert request.headers["authorization"] == f"Bearer {OR_KEY}"
    assert "x-api-key" not in request.headers


def test_anthropic_route_still_calls_anthropic_with_its_model(wire):
    rec = wire(HAIKU_ANTHROPIC)
    s = fresh(agent_enabled=True, anthropic_api_key=ANT_KEY)
    runner._call(s, runner.build_client(s), uuid.uuid4(), "", [], [{"role": "user", "content": "hi"}], 10.0)
    (request,) = rec.requests
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert json.loads(request.content)["model"] == HAIKU_ANTHROPIC
    assert request.headers["authorization"] == f"Bearer {ANT_KEY}"
