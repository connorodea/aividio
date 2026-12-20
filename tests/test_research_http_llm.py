"""CachedHttp (cache, retries, rate limit, deadline) and the OpenRouter research client (budget, usage, retries)."""

import json
import time

import httpx
import pytest
from pydantic import BaseModel

from video_studio.providers.base import ProviderError
from video_studio.research.http import USER_AGENT, CachedHttp
from video_studio.research.llm import Budget, OpenRouterChat


def _http(handler, tmp_path=None, **kw):
    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"User-Agent": USER_AGENT})
    return CachedHttp(tmp_path, client=client, sleep=sleeps.append, **kw), sleeps


def test_cache_hit_skips_network(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["User-Agent"] == USER_AGENT
        return httpx.Response(200, text="ok")

    http, _ = _http(handler, tmp_path)
    assert http.get("https://api.fda.gov/x", {"a": 1}) == (200, "ok")
    assert http.get("https://api.fda.gov/x", {"a": 1}) == (200, "ok")
    assert len(calls) == 1 and http.requests == 1


def test_cache_expires(tmp_path):
    calls = []
    http, _ = _http(lambda r: calls.append(r) or httpx.Response(200, text="ok"), tmp_path, ttl_s=0)
    http.get("https://api.fda.gov/x", {})
    time.sleep(0.01)
    http.get("https://api.fda.gov/x", {})
    assert len(calls) == 2


def test_retries_then_succeeds(tmp_path):
    responses = iter([httpx.Response(503), httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200)])
    http, sleeps = _http(lambda r: next(responses), tmp_path)
    assert http.get("https://eutils.ncbi.nlm.nih.gov/x", {})[0] == 200
    assert 2 in sleeps and http.requests == 3


def test_network_errors_exhaust_as_retryable():
    def handler(request):
        raise httpx.ConnectError("down")

    http, _ = _http(handler, retries=2)
    with pytest.raises(ProviderError) as exc:
        http.get("https://clinicaltrials.gov/x", {})
    assert exc.value.retryable and http.requests == 3


def test_client_error_is_not_retried():
    http, _ = _http(lambda r: httpx.Response(400))
    with pytest.raises(ProviderError) as exc:
        http.get("https://api.fda.gov/x", {})
    assert not exc.value.retryable and http.requests == 1


def test_404_allowed_when_requested():
    http, _ = _http(lambda r: httpx.Response(404, text="none"))
    assert http.get("https://api.fda.gov/x", {}, frozenset({200, 404})) == (404, "none")


def test_rate_limit_spaces_requests_per_host():
    http, sleeps = _http(lambda r: httpx.Response(200))
    http.get("https://eutils.ncbi.nlm.nih.gov/a", {})
    http.get("https://eutils.ncbi.nlm.nih.gov/b", {})
    assert sleeps and 0 < sleeps[-1] <= 0.4


def test_deadline_stops_fetching():
    http, _ = _http(lambda r: httpx.Response(200), deadline=lambda: 0)
    with pytest.raises(ProviderError) as exc:
        http.get("https://api.fda.gov/x", {})
    assert "time limit" in str(exc.value) and not exc.value.retryable


class Out(BaseModel):
    answer: str


def _chat(responses: list):
    seen: list[dict] = []
    it = iter(responses)

    def handler(request):
        seen.append(json.loads(request.content))
        assert request.headers["Authorization"] == "Bearer k"
        r = next(it)
        return r if isinstance(r, httpx.Response) else httpx.Response(200, json=r)

    return OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None), seen


def _completion(content: str, cost: float = 0.001) -> dict:
    return {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
    }


def test_structured_records_usage_and_settings():
    chat, seen = _chat(
        [
            _completion('{"answer": "x"}', 0.002),
            {**_completion('{"answer": "y"}', 0.003), "id": "or-req-1"},
        ]
    )
    budget = Budget(1.0, 60)
    assert chat.structured("verify", "m", "sys", "user", Out, budget, temperature=0.0).answer == "x"
    assert seen[0]["temperature"] == 0.0 and seen[0]["usage"] == {"include": True} and "max_tokens" not in seen[0]
    assert budget.report()[0] | {"seconds": 0} == {
        "step": "verify",
        "model": "m",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "cost_usd": 0.002,
        "seconds": 0,
        "provider_request_id": None,
    }
    assert chat.structured("verify2", "m", "sys", "user", Out, budget, temperature=0.0).answer == "y"
    assert budget.report()[1]["provider_request_id"] == "or-req-1"


def test_empty_completion_and_5xx_are_retried():
    chat, _ = _chat([httpx.Response(502), _completion(""), _completion('```json\n{"answer": "y"}\n```')])
    assert chat.structured("s", "m", "sys", "u", Out, Budget(1.0, 60)).answer == "y"


def test_invalid_json_gets_one_corrective_retry():
    chat, seen = _chat([_completion("not json"), _completion('{"answer": "z"}')])
    assert chat.structured("s", "m", "sys", "u", Out, Budget(1.0, 60)).answer == "z"
    assert len(seen[1]["messages"]) == 4


def test_invalid_twice_raises():
    chat, _ = _chat([_completion("{}"), _completion("{}")])
    with pytest.raises(ProviderError):
        chat.structured("s", "m", "sys", "u", Out, Budget(1.0, 60))


def test_cost_cap_blocks_next_call():
    chat, seen = _chat([_completion('{"answer": "x"}', 0.6), _completion('{"answer": "x"}')])
    budget = Budget(0.5, 60)
    chat.structured("a", "m", "s", "u", Out, budget)
    with pytest.raises(ProviderError) as exc:
        chat.structured("b", "m", "s", "u", Out, budget)
    assert "cost cap" in str(exc.value) and not exc.value.retryable and len(seen) == 1


def test_http_401_is_not_retried():
    chat, seen = _chat([httpx.Response(401)])
    with pytest.raises(ProviderError) as exc:
        chat.structured("a", "m", "s", "u", Out, Budget(1, 60))
    assert not exc.value.retryable and len(seen) == 1
