"""Tests for OpenRouterScriptProvider using httpx.MockTransport (no network)."""

import contextlib
import json
from collections.abc import Callable, Iterator

import httpx
import pytest

from video_studio.providers.base import ProviderError
from video_studio.providers.openrouter_script import OpenRouterScriptProvider

Handler = Callable[[httpx.Request], httpx.Response]

VALID_SCRIPT = {
    "title": "  Coffee: From Cherry to Cup  ",
    "sentences": [
        "  Every cup starts as a cherry on a hillside tree. ",
        "Farmers pick each one by hand at peak ripeness.",
        "Roasting coaxes out over a thousand aroma compounds.",
        "Grind size alone can make or break the brew.",
        "Water pulls the flavor out in under four minutes.",
        " Your morning ritual is chemistry you can taste. ",
    ],
    "search_terms": [
        "  coffee cherries on tree ",
        "barista pouring latte art",
        "coffee roasting drum",
        " espresso extraction closeup ",
    ],
}

EXPECTED_TITLE = "Coffee: From Cherry to Cup"


def _reply(content: str) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": content}}]}
    )


@contextlib.contextmanager
def _provider(handler: Handler) -> Iterator[OpenRouterScriptProvider]:
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        yield OpenRouterScriptProvider(api_key="test-key", model="test-model", client=client)


def test_success_returns_stripped_script_and_wellformed_request() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _reply(json.dumps(VALID_SCRIPT))

    with _provider(handler) as provider:
        script = provider.generate("the journey of coffee")

    assert provider.name == "openrouter"
    assert script.title == EXPECTED_TITLE
    assert script.sentences == [
        "Every cup starts as a cherry on a hillside tree.",
        "Farmers pick each one by hand at peak ripeness.",
        "Roasting coaxes out over a thousand aroma compounds.",
        "Grind size alone can make or break the brew.",
        "Water pulls the flavor out in under four minutes.",
        "Your morning ritual is chemistry you can taste.",
    ]
    assert script.search_terms == [
        "coffee cherries on tree",
        "barista pouring latte art",
        "coffee roasting drum",
        "espresso extraction closeup",
    ]

    assert len(requests) == 1
    sent = requests[0]
    assert sent.method == "POST"
    assert str(sent.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert sent.headers["Authorization"] == "Bearer test-key"
    assert sent.headers["X-Title"] == "Video Studio"
    body = json.loads(sent.content)
    assert body["model"] == "test-model"
    assert body["response_format"] == {"type": "json_object"}
    assert [message["role"] for message in body["messages"]] == ["system", "user"]
    assert body["messages"][1]["content"] == "the journey of coffee"
    assert "45-75" in body["messages"][0]["content"]
    assert "vertical" in body["messages"][0]["content"]


def test_fenced_json_is_tolerated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _reply(f"```json\n{json.dumps(VALID_SCRIPT)}\n```")

    with _provider(handler) as provider:
        script = provider.generate("coffee")

    assert script.title == EXPECTED_TITLE
    assert len(script.sentences) == 6
    assert len(script.search_terms) == 4


def test_rate_limit_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is True


def test_unauthorized_is_not_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid key"}})

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is False


def test_invalid_json_twice_is_not_retryable() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _reply("certainly not JSON")

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is False
    assert len(requests) == 2


def test_invalid_then_valid_succeeds_via_reask() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _reply("nope, not JSON")
        return _reply(json.dumps(VALID_SCRIPT))

    with _provider(handler) as provider:
        script = provider.generate("coffee")

    assert script.title == EXPECTED_TITLE
    assert len(requests) == 2
    messages = json.loads(requests[1].content)["messages"]
    assert [message["role"] for message in messages] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert messages[2]["content"] == "nope, not JSON"
    assert "invalid JSON" in messages[3]["content"]


def test_schema_failure_then_valid_succeeds_via_reask() -> None:
    invalid = {"title": "Bad", "sentences": ["only", "two"], "search_terms": []}
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _reply(json.dumps(invalid))
        return _reply(json.dumps(VALID_SCRIPT))

    with _provider(handler) as provider:
        script = provider.generate("coffee")

    assert script.title == EXPECTED_TITLE
    assert len(requests) == 2
    messages = json.loads(requests[1].content)["messages"]
    assert "schema validation failed" in messages[3]["content"]


def test_server_error_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "overloaded"}})

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is True


def test_transport_error_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is True


def test_timeout_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is True


def test_empty_content_is_retryable_without_reask() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _reply("   ")

    with _provider(handler) as provider:
        with pytest.raises(ProviderError) as exc_info:
            provider.generate("coffee")

    assert exc_info.value.retryable is True
    assert len(requests) == 1


def test_missing_search_terms_defaults_to_empty() -> None:
    payload = {
        "title": "Tea Time",
        "sentences": [
            "Tea began as medicine in ancient China.",
            "Monks drank it to stay alert through meditation.",
            "Today it is the second most consumed drink on Earth.",
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return _reply(json.dumps(payload))

    with _provider(handler) as provider:
        script = provider.generate("tea")

    assert script.title == "Tea Time"
    assert script.search_terms == []
