"""Tests for the fal.ai providers, fully offline via httpx.MockTransport and an injected clock."""

import json
import logging
from typing import Any

import httpx
import pytest

from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.fal import (
    CostBudget,
    FalClient,
    FalImageProvider,
    FallbackMediaProvider,
    FalVideoProvider,
    _fit_size,
)
from video_studio.timeline import Provenance

SUBMIT_IMAGE_URL = "https://queue.fal.run/fal-ai/flux/schnell"
SUBMIT_VIDEO_URL = "https://queue.fal.run/fal-ai/ltx-video"
STATUS_URL = "https://queue.fal.run/requests/r1/status"
RESULT_URL = "https://queue.fal.run/requests/r1"
IMAGE_URL = "https://media.fal.run/img.png"
VIDEO_URL = "https://media.fal.run/clip.mp4"

SUBMIT_RESPONSE = {"request_id": "r1", "status_url": STATUS_URL, "response_url": RESULT_URL}


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def make_client(handler, clock, timeout_s=10.0, poll_interval_s=0.01):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = FalClient(
        "test-key",
        client=http,
        poll_interval_s=poll_interval_s,
        timeout_s=timeout_s,
        sleep=clock.sleep,
        clock=clock.clock,
    )
    return client, http


class RecordingHandler:
    def __init__(self, routes: dict[str, Any], requests_log: list) -> None:
        self._routes = routes
        self._log = requests_log

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self._log.append(request)
        url = str(request.url)
        for prefix, responder in self._routes.items():
            if url == prefix:
                result = responder(request)
                return result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)
        raise AssertionError(f"unexpected request to {url}")


def image_routes(states=("IN_QUEUE", "IN_PROGRESS")):
    polls = iter([*states, "COMPLETED"])
    return {
        SUBMIT_IMAGE_URL: lambda request: SUBMIT_RESPONSE,
        STATUS_URL: lambda request: {"status": next(polls)},
        RESULT_URL: lambda request: {"images": [{"url": IMAGE_URL, "content_type": "image/png"}]},
        IMAGE_URL: lambda request: httpx.Response(200, content=b"\x89PNG-fake"),
    }


def video_routes(states=("IN_QUEUE",)):
    polls = iter([*states, "COMPLETED"])
    return {
        SUBMIT_VIDEO_URL: lambda request: SUBMIT_RESPONSE,
        STATUS_URL: lambda request: {"status": next(polls)},
        RESULT_URL: lambda request: {"video": {"url": VIDEO_URL}},
        VIDEO_URL: lambda request: httpx.Response(200, content=b"\x00\x00mp4clip"),
    }


class FakeProvider:
    def __init__(self, name: str = "fake", fail: bool = False) -> None:
        self.name = name
        self._fail = fail
        self.calls: list[tuple[str, int, int, int]] = []

    def fetch(self, query, index, out_dir, width, height) -> MediaResult:
        self.calls.append((query, index, width, height))
        if self._fail:
            raise ProviderError(f"{self.name} is down", retryable=False)
        return MediaResult(
            path=out_dir / f"{self.name}_{index:02d}.bin",
            kind="video",
            provenance=Provenance(source=self.name, license="test"),
        )


def test_fit_size_caps_long_side_and_snaps_to_16():
    assert _fit_size(1080, 1920) == (816, 1440)
    assert _fit_size(720, 1280) == (720, 1280)
    assert _fit_size(640, 360) == (640, 352)
    assert all(side % 16 == 0 for side in _fit_size(1001, 2003))


def test_image_happy_path_polls_through_queue(tmp_path):
    clock = FakeClock()
    log: list[httpx.Request] = []
    handler = RecordingHandler(image_routes(), log)
    client, http = make_client(handler, clock)
    with client:
        budget = CostBudget(max_usd=1.0)
        provider = FalImageProvider(client, budget)
        result = provider.fetch("sunset over mountains", 3, tmp_path, 1080, 1920)
    http.close()

    assert result.kind == "image"
    assert result.path == tmp_path / "fal_image_03.png"
    assert result.path.read_bytes() == b"\x89PNG-fake"
    assert result.provenance.source == "fal:fal-ai/flux/schnell"
    assert result.provenance.license == "AI-generated; FLUX.1 [schnell] Apache-2.0"
    assert result.provenance.url is None
    assert result.provenance.author is None
    assert budget.spent_usd == pytest.approx(0.003 * 816 * 1440 / 1e6)

    submit = log[0]
    assert submit.headers["Authorization"] == "Key test-key"
    body = json.loads(submit.content)
    assert body["image_size"] == {"width": 816, "height": 1440}
    assert body["num_images"] == 1
    assert body["enable_safety_checker"] is True
    assert body["prompt"] == (
        "sunset over mountains, vertical 9:16 photograph, natural light, high detail, no text, no watermark"
    )
    assert sum(1 for r in log if str(r.url) == STATUS_URL) == 3


def test_video_happy_path(tmp_path):
    clock = FakeClock()
    log: list[httpx.Request] = []
    handler = RecordingHandler(video_routes(), log)
    client, http = make_client(handler, clock)
    with client:
        budget = CostBudget(max_usd=1.0)
        provider = FalVideoProvider(client, budget, fallback=FakeProvider("unused"))
        result = provider.fetch("city lights at night", 0, tmp_path, 1080, 1920)
    http.close()

    assert result.kind == "video"
    assert result.path == tmp_path / "fal_video_00.mp4"
    assert result.path.read_bytes() == b"\x00\x00mp4clip"
    assert result.provenance.license == "AI-generated; LTX-Video (OpenRAIL-M)"
    assert budget.spent_usd == pytest.approx(0.02)

    body = json.loads(log[0].content)
    assert body["prompt"].startswith("city lights at night, vertical 9:16 video")
    assert body["negative_prompt"] == "text, watermark, low quality, distorted"


def test_completed_with_model_error_is_non_retryable(tmp_path):
    clock = FakeClock()

    def status(request):
        return {"status": "COMPLETED", "error": "model exploded"}

    handler = RecordingHandler(
        {SUBMIT_IMAGE_URL: lambda request: SUBMIT_RESPONSE, STATUS_URL: status, RESULT_URL: lambda request: {}},
        [],
    )
    client, http = make_client(handler, clock)
    with client:
        provider = FalImageProvider(client, CostBudget(max_usd=1.0))
        with pytest.raises(ProviderError) as excinfo:
            provider.fetch("anything", 0, tmp_path, 1080, 1920)
    http.close()
    assert excinfo.value.retryable is False
    assert "model exploded" in str(excinfo.value)


def test_429_is_retried(tmp_path):
    clock = FakeClock()
    attempts = {"n": 0}

    def submit(request):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        return SUBMIT_RESPONSE

    log: list[httpx.Request] = []
    handler = RecordingHandler(image_routes(), log)
    handler._routes[SUBMIT_IMAGE_URL] = submit
    client, http = make_client(handler, clock, timeout_s=5.0, poll_interval_s=0.01)
    with client:
        result = FalClient.run(client, "fal-ai/flux/schnell", {"prompt": "x"})
    http.close()
    assert result["images"][0]["url"] == IMAGE_URL
    assert attempts["n"] == 2
    assert sum(1 for r in log if str(r.url) == SUBMIT_IMAGE_URL) == 2


def test_400_is_non_retryable_and_not_retried():
    clock = FakeClock()

    def submit(request):
        return httpx.Response(400, json={"error": "bad request"})

    handler = RecordingHandler(
        {SUBMIT_IMAGE_URL: submit, STATUS_URL: lambda request: {}, RESULT_URL: lambda request: {}},
        [],
    )
    client, http = make_client(handler, clock)
    with client:
        with pytest.raises(ProviderError) as excinfo:
            client.run("fal-ai/flux/schnell", {"prompt": "x"})
    http.close()
    assert excinfo.value.retryable is False
    assert sum(1 for r in handler._log if str(r.url) == SUBMIT_IMAGE_URL) == 1


def test_poll_timeout_is_retryable():
    clock = FakeClock()
    handler = RecordingHandler(
        {
            SUBMIT_IMAGE_URL: lambda request: SUBMIT_RESPONSE,
            STATUS_URL: lambda request: {"status": "IN_PROGRESS"},
            RESULT_URL: lambda request: {},
        },
        [],
    )
    client, http = make_client(handler, clock, timeout_s=0.2, poll_interval_s=0.05)
    with client:
        with pytest.raises(ProviderError) as excinfo:
            client.run("fal-ai/flux/schnell", {"prompt": "x"})
    http.close()
    assert excinfo.value.retryable is True


def test_budget_refusal_happens_before_any_http_call(tmp_path):
    clock = FakeClock()
    log: list[httpx.Request] = []
    handler = RecordingHandler(image_routes(), log)
    client, http = make_client(handler, clock)
    with client:
        budget = CostBudget(max_usd=0.0)
        provider = FalImageProvider(client, budget)
        with pytest.raises(ProviderError) as excinfo:
            provider.fetch("expensive query", 0, tmp_path, 1080, 1920)
    http.close()
    assert excinfo.value.retryable is False
    assert log == []
    assert budget.spent_usd == 0.0


def test_oversize_download_is_rejected(tmp_path):
    clock = FakeClock()
    big = b"x" * 256
    handler = RecordingHandler(
        {IMAGE_URL: lambda request: httpx.Response(200, content=big)},
        [],
    )
    client, http = make_client(handler, clock)
    dest = tmp_path / "out.png"
    with client:
        with pytest.raises(ProviderError) as excinfo:
            client.download(IMAGE_URL, dest, max_bytes=64)
    http.close()
    assert excinfo.value.retryable is False
    assert not dest.exists()
    assert not (tmp_path / "out.png.part").exists()


def test_video_provider_delegates_beyond_video_scenes(tmp_path):
    clock = FakeClock()
    log: list[httpx.Request] = []
    handler = RecordingHandler(video_routes(), log)
    client, http = make_client(handler, clock)
    fallback = FakeProvider("stock")
    with client:
        budget = CostBudget(max_usd=1.0)
        provider = FalVideoProvider(client, budget, fallback=fallback, video_scenes=1)
        result = provider.fetch("quiet forest", 1, tmp_path, 1080, 1920)
    http.close()
    assert result.path.name == "stock_01.bin"
    assert fallback.calls == [("quiet forest", 1, 1080, 1920)]
    assert log == []
    assert budget.spent_usd == 0.0


def test_fallback_media_provider_on_primary_failure(tmp_path, caplog):
    primary = FakeProvider("primary", fail=True)
    secondary = FakeProvider("secondary")
    provider = FallbackMediaProvider(primary, secondary)
    assert provider.name == "primary+secondary"
    with caplog.at_level(logging.WARNING, logger="video_studio.providers.budget"):
        result = provider.fetch("storm clouds", 2, tmp_path, 1080, 1920)
    assert result.path.name == "secondary_02.bin"
    assert primary.calls == [("storm clouds", 2, 1080, 1920)]
    assert secondary.calls == [("storm clouds", 2, 1080, 1920)]
    assert any("primary provider primary failed" in record.message for record in caplog.records)


def test_build_providers_wires_fal_with_free_fallback(monkeypatch):
    from video_studio.config import Settings
    from video_studio.pipeline import build_providers
    from video_studio.providers.base import ProviderError as PE

    media = build_providers(
        Settings(media_provider="fal", fal_api_key="k", replicate_api_token="", pexels_api_key="")
    ).media
    assert media.name == "fal_video+fal_image+procedural"
    images_only = build_providers(
        Settings(media_provider="fal", fal_api_key="k", replicate_api_token="", fal_video_scenes=0)
    ).media
    assert images_only.name == "fal_image+procedural"
    with pytest.raises(PE):
        build_providers(Settings(media_provider="fal", fal_api_key="", replicate_api_token=""))
