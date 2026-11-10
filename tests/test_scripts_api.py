"""POST /v1/scripts (VS-11-006): the narration for the dashboard's "Voicebox on this computer" mode."""

from unittest import mock

import pytest

from video_studio.config import get_settings
from video_studio.providers.base import ProviderError, Script

SCRIPT = "[ocean at dusk] The moon pulls on the ocean. <break 1s> As Earth turns, coasts pass through the bulge."


@pytest.fixture
def research_auto(monkeypatch):
    monkeypatch.setenv("VS_RESEARCH", "auto")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_requires_an_api_key(client):
    assert client.post("/v1/scripts", json={"topic": "How tides work"}).status_code == 401
    bad = {"Authorization": "Bearer vs_not_a_real_key"}
    assert client.post("/v1/scripts", json={"topic": "How tides work"}, headers=bad).status_code == 401


def test_topic_is_written_by_the_configured_provider(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/scripts", json={"topic": "  How   tides work "}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "deterministic"
    assert body["sentences"] and all(s == s.strip() for s in body["sentences"])
    assert body["text"] == " ".join(body["sentences"])
    assert "How tides work" in body["title"]


def test_own_script_returns_spoken_words_without_markup(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/scripts", json={"topic": "Tides", "script": SCRIPT}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "custom"
    assert body["text"] == "The moon pulls on the ocean. As Earth turns, coasts pass through the bulge."
    assert "[" not in body["text"] and "<break" not in body["text"]


def test_nothing_is_stored_and_tenants_cannot_see_each_other(client, make_tenant):
    """The endpoint has no resource of its own: it creates no job and no upload for either tenant."""
    _, a = make_tenant("a")
    _, b = make_tenant("b")
    assert client.post("/v1/scripts", json={"topic": "How tides work"}, headers=a).status_code == 200
    assert client.get("/v1/jobs", headers=a).json() == []
    assert client.get("/v1/jobs", headers=b).json() == []


@pytest.mark.parametrize(
    "body, field",
    [
        ({"topic": "ab"}, "topic"),
        ({"topic": "   a   "}, "topic"),
        ({"topic": "x" * 501}, "topic"),
        ({"topic": "Tides", "script": "x" * 5001}, "script"),
        ({"topic": "Tides", "script": "[only a note]"}, "script"),
        ({}, "topic"),
    ],
)
def test_validation(client, make_tenant, body, field):
    _, h = make_tenant()
    r = client.post("/v1/scripts", json=body, headers=h)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"][-1] == field


def test_medical_topic_is_refused_before_any_writing(client, make_tenant, research_auto):
    _, h = make_tenant()
    with mock.patch("video_studio.pipeline.build_script_provider", side_effect=AssertionError("no LLM call")):
        r = client.post("/v1/scripts", json={"topic": "BPC-157 for tendon healing"}, headers=h)
    assert r.status_code == 422
    msg = r.json()["detail"][0]["msg"]
    assert "medical" in msg and "built-in voice" in msg


def test_medical_own_script_is_refused(client, make_tenant, research_auto):
    _, h = make_tenant()
    script = "BPC-157 heals tendons fast. Inject 250 mcg daily for best results."
    r = client.post("/v1/scripts", json={"topic": "Tendon tips", "script": script}, headers=h)
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][-1] == "script"


def test_written_script_that_turns_medical_is_refused(client, make_tenant, research_auto):
    _, h = make_tenant()
    fake = mock.Mock(name="writer")
    fake.name = "openrouter"
    fake.generate.return_value = Script(title="Recovery", sentences=["Inject 250 mcg of BPC-157 daily."])
    with mock.patch("video_studio.pipeline.build_script_provider", return_value=fake):
        r = client.post("/v1/scripts", json={"topic": "Fast recovery"}, headers=h)
    assert r.status_code == 422
    assert "medical" in r.json()["detail"][0]["msg"]


def test_research_off_lets_the_operator_allow_it(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_RESEARCH", "off")
    get_settings.cache_clear()
    try:
        _, h = make_tenant()
        script = "BPC-157 heals tendons fast. Inject 250 mcg daily for best results."
        r = client.post("/v1/scripts", json={"topic": "Tendon tips", "script": script}, headers=h)
        assert r.status_code == 200, r.text
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("retryable", [True, False])
def test_writer_failures_hide_server_settings(client, make_tenant, retryable):
    _, h = make_tenant()
    with mock.patch(
        "video_studio.pipeline.build_script_provider",
        side_effect=ProviderError("VS_OPENROUTER_API_KEY is not set", retryable=retryable),
    ):
        r = client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h)
    assert r.status_code == 503
    assert "OPENROUTER" not in r.text and "try again" in r.json()["detail"]


def test_rate_limited_as_a_paid_llm_call(client, make_tenant, monkeypatch):
    from video_studio import api, ratelimit

    monkeypatch.setattr(api, "_LIMITER", ratelimit.MemoryRateLimiter())
    monkeypatch.setitem(ratelimit.LIMITS, "llm", ratelimit.Limit(2, 0.001))
    _, h = make_tenant()
    codes = [client.post("/v1/scripts", json={"topic": "How tides work"}, headers=h).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
