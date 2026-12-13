"""Tests for the Replicate providers, fully offline via httpx.MockTransport and an injected clock."""

import io
import json
from typing import Any

import httpx
import pytest
from PIL import Image

from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.providers.replicate import (
    ReplicateClient,
    ReplicateImageProvider,
    ReplicateVideoProvider,
    aspect_ratio,
    output_urls,
)

API = "https://api.replicate.com/v1"
IMAGE_MODEL = "black-forest-labs/flux-schnell"
VIDEO_MODEL = "wan-video/wan-2.2-i2v-fast"
CREATE_IMAGE = f"{API}/models/{IMAGE_MODEL}/predictions"
CREATE_VIDEO = f"{API}/models/{VIDEO_MODEL}/predictions"
IMAGE_URL = "https://replicate.delivery/xezq/abc/out-0.jpg"
VIDEO_URL = "https://replicate.delivery/xezq/def/output.mp4"


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.wall = 1_000_000.0

    def clock(self) -> float:
        return self.now

    def wall_clock(self) -> float:
        return self.wall

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.wall += seconds


def jpeg_bytes(width: int = 9, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (40, 90, 160)).save(buf, "JPEG")
    return buf.getvalue()


def prediction(pid: str, status: str, output: Any = None, error: str | None = None) -> dict[str, Any]:
    return {
        "id": pid,
        "status": status,
        "output": output,
        "error": error,
        "urls": {"get": f"{API}/predictions/{pid}", "cancel": f"{API}/predictions/{pid}/cancel"},
    }


class Router:
    """Maps "METHOD url" to a responder; records every request."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.log: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.log.append(request)
        key = f"{request.method} {request.url}"
        if key not in self.routes:
            raise AssertionError(f"unexpected request {key}")
        result = self.routes[key](request)
        return result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)

    def calls(self, prefix: str = "") -> list[str]:
        return [f"{r.method} {r.url}" for r in self.log if f"{r.method} {r.url}".startswith(prefix)]


def make_client(router: Router, clock: FakeClock, tmp_path=None, timeout_s: float = 10.0) -> ReplicateClient:
    return ReplicateClient(
        "r8_test_token",
        client=httpx.Client(transport=httpx.MockTransport(router)),
        poll_interval_s=0.5,
        timeout_s=timeout_s,
        sleep=clock.sleep,
        clock=clock.clock,
        wall_clock=clock.wall_clock,
        status_file=(tmp_path / "replicate-status.json") if tmp_path is not None else None,
    )


def polled_image_routes(n_images: int = 1) -> dict[str, Any]:
    states = iter(["processing", "succeeded"])
    urls = [IMAGE_URL.replace("out-0", f"out-{i}") for i in range(n_images)]
    routes: dict[str, Any] = {
        f"POST {CREATE_IMAGE}": lambda r: httpx.Response(201, json=prediction("p1", "starting")),
        f"GET {API}/predictions/p1": lambda r: prediction("p1", s := next(states), urls if s == "succeeded" else None),
    }
    for url in urls:
        routes[f"GET {url}"] = lambda r: httpx.Response(200, content=jpeg_bytes())
    return routes


# --- helpers ---------------------------------------------------------------------------------------------------


def test_aspect_ratio_picks_closest_supported():
    assert aspect_ratio(1080, 1920) == "9:16"
    assert aspect_ratio(1920, 1080) == "16:9"
    assert aspect_ratio(1080, 1350) == "4:5"
    assert aspect_ratio(500, 500) == "1:1"


def test_output_urls_accepts_string_list_and_dict():
    assert output_urls("https://a/x.mp4") == ["https://a/x.mp4"]
    assert output_urls(["https://a/1.jpg", None, "https://a/2.jpg"]) == ["https://a/1.jpg", "https://a/2.jpg"]
    assert output_urls({"video": "https://a/v.mp4"}) == ["https://a/v.mp4"]
    assert output_urls(None) == []


# --- client ----------------------------------------------------------------------------------------------------


def test_image_happy_path_polls_and_sends_token_only_to_api(tmp_path):
    router, clock = Router(polled_image_routes()), FakeClock()
    budget = CostBudget(0.25)
    provider = ReplicateImageProvider(make_client(router, clock), budget, IMAGE_MODEL, 0.003)
    result = provider.fetch("a red fox in snow", 3, tmp_path, 1080, 1920)

    assert result.kind == "image" and result.path.name == "replicate_image_03.jpg" and result.path.exists()
    assert result.provenance.source == f"replicate:{IMAGE_MODEL}"
    assert "Apache-2.0" in result.provenance.license
    assert budget.spent_usd == pytest.approx(0.003)
    create, poll, _done, download = router.log  # starting -> processing -> succeeded
    body = json.loads(create.content)
    assert body["input"]["aspect_ratio"] == "9:16" and body["input"]["num_outputs"] == 1
    assert "a red fox in snow" in body["input"]["prompt"]
    assert create.headers["Authorization"] == "Bearer r8_test_token"
    assert create.headers["Prefer"] == "wait=10"
    assert poll.headers["Authorization"] == "Bearer r8_test_token"
    assert "Authorization" not in download.headers  # output files live on replicate.delivery


def test_prediction_finished_in_create_call_is_not_polled(tmp_path):
    router = Router(
        {
            f"POST {CREATE_IMAGE}": lambda r: httpx.Response(201, json=prediction("p2", "succeeded", [IMAGE_URL])),
            f"GET {IMAGE_URL}": lambda r: httpx.Response(200, content=jpeg_bytes()),
        }
    )
    provider = ReplicateImageProvider(make_client(router, FakeClock()), CostBudget(1.0))
    provider.fetch("tide pools", 0, tmp_path, 1080, 1920)
    assert router.calls() == [f"POST {CREATE_IMAGE}", f"GET {IMAGE_URL}"]


def test_versioned_model_uses_generic_predictions_endpoint():
    router = Router({f"POST {API}/predictions": lambda r: httpx.Response(201, json=prediction("p3", "succeeded", "x"))})
    client = make_client(router, FakeClock())
    assert client.run("owner/model:abc123", {"prompt": "p"}) == "x"
    assert json.loads(router.log[0].content) == {"version": "abc123", "input": {"prompt": "p"}}


def test_failed_prediction_is_non_retryable():
    router = Router(
        {f"POST {CREATE_IMAGE}": lambda r: httpx.Response(201, json=prediction("p4", "failed", error="NSFW"))}
    )
    with pytest.raises(ProviderError) as info:
        make_client(router, FakeClock()).run(IMAGE_MODEL, {"prompt": "p"})
    assert not info.value.retryable and "NSFW" in str(info.value)


def test_429_is_retried_honouring_retry_after():
    clock = FakeClock()
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "3"}, json={"detail": "slow down"}),
            httpx.Response(201, json=prediction("p5", "succeeded", "ok")),
        ]
    )
    router = Router({f"POST {CREATE_IMAGE}": lambda r: next(responses)})
    assert make_client(router, clock).run(IMAGE_MODEL, {"prompt": "p"}) == "ok"
    assert clock.now == pytest.approx(103.0)
    assert len(router.log) == 2


def test_insufficient_credit_marks_replicate_unavailable_for_an_hour(tmp_path):
    clock = FakeClock()
    router = Router(
        {
            f"POST {CREATE_IMAGE}": lambda r: httpx.Response(
                402, json={"title": "Insufficient credit", "detail": "You have insufficient credit to run this model."}
            )
        }
    )
    client = make_client(router, clock, tmp_path)
    assert client.available()
    with pytest.raises(ProviderError) as info:
        client.run(IMAGE_MODEL, {"prompt": "p"})
    assert not info.value.retryable and "HTTP 402" in str(info.value) and "insufficient credit" in str(info.value)
    assert not client.available()
    status = json.loads((tmp_path / "replicate-status.json").read_text())
    assert status["unavailable_until"] == pytest.approx(clock.wall + 3600)
    assert "r8_test_token" not in json.dumps(status)

    # During the cooldown a request fails at once, without any HTTP call; a new client sharing the file agrees.
    with pytest.raises(ProviderError, match="cooldown"):
        client.run(IMAGE_MODEL, {"prompt": "p"})
    assert len(router.log) == 1
    assert not make_client(router, clock, tmp_path).available()
    clock.wall += 3601
    assert client.available()


def test_invalid_input_does_not_start_a_cooldown(tmp_path):
    router = Router({f"POST {CREATE_IMAGE}": lambda r: httpx.Response(422, json={"detail": "input.foo: bad"})})
    client = make_client(router, FakeClock(), tmp_path)
    with pytest.raises(ProviderError) as info:
        client.run(IMAGE_MODEL, {"foo": 1})
    assert not info.value.retryable and "422" in str(info.value)
    assert client.available()


def test_poll_deadline_is_retryable_and_cancels_the_prediction():
    router = Router(
        {
            f"POST {CREATE_VIDEO}": lambda r: httpx.Response(201, json=prediction("p6", "starting")),
            f"GET {API}/predictions/p6": lambda r: prediction("p6", "processing"),
            f"POST {API}/predictions/p6/cancel": lambda r: prediction("p6", "canceled"),
        }
    )
    with pytest.raises(ProviderError) as info:
        make_client(router, FakeClock(), timeout_s=3.0).run(VIDEO_MODEL, {"prompt": "p"})
    assert info.value.retryable and "did not finish" in str(info.value)
    assert router.calls()[-1] == f"POST {API}/predictions/p6/cancel"


def test_status_url_off_the_api_host_is_refused():
    bad = prediction("p7", "starting")
    bad["urls"]["get"] = "https://evil.example/predictions/p7"
    router = Router({f"POST {CREATE_IMAGE}": lambda r: httpx.Response(201, json=bad)})
    with pytest.raises(ProviderError, match="no usable status URL"):
        make_client(router, FakeClock()).run(IMAGE_MODEL, {"prompt": "p"})


def test_oversize_download_is_rejected(tmp_path):
    router = Router(
        {f"GET {IMAGE_URL}": lambda r: httpx.Response(200, headers={"Content-Length": "999"}, content=b"x" * 999)}
    )
    with pytest.raises(ProviderError, match="exceeds"):
        make_client(router, FakeClock()).download(IMAGE_URL, tmp_path / "a.jpg", 100)
    assert not (tmp_path / "a.jpg").exists() and not (tmp_path / "a.jpg.part").exists()


def test_budget_refusal_happens_before_any_http_call(tmp_path):
    router = Router({})
    provider = ReplicateImageProvider(make_client(router, FakeClock()), CostBudget(0.001), price_per_image=0.003)
    with pytest.raises(ProviderError, match="budget"):
        provider.fetch("x", 0, tmp_path, 1080, 1920)
    assert router.log == []


# --- video -----------------------------------------------------------------------------------------------------


def video_routes() -> dict[str, Any]:
    return {
        f"POST {CREATE_IMAGE}": lambda r: httpx.Response(201, json=prediction("i1", "succeeded", [IMAGE_URL])),
        f"GET {IMAGE_URL}": lambda r: httpx.Response(200, content=jpeg_bytes()),
        f"POST {CREATE_VIDEO}": lambda r: httpx.Response(201, json=prediction("v1", "starting")),
        f"GET {API}/predictions/v1": lambda r: prediction("v1", "succeeded", VIDEO_URL),
        f"GET {VIDEO_URL}": lambda r: httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42"),
    }


class Fallback:
    name = "fallback"

    def __init__(self) -> None:
        self.calls: list[int] = []

    def fetch(self, query, index, out_dir, width, height):
        self.calls.append(index)
        return "fallback-result"


def video_provider(router, budget, fallback, mode="image", scenes=1):
    client = make_client(router, FakeClock())
    images = ReplicateImageProvider(client, budget, IMAGE_MODEL, 0.003)
    return ReplicateVideoProvider(client, budget, images, fallback, scenes, VIDEO_MODEL, 0.05, mode)


def test_video_animates_a_flux_still(tmp_path):
    router, budget, fallback = Router(video_routes()), CostBudget(0.25), Fallback()
    result = video_provider(router, budget, fallback).fetch("waves on rocks", 0, tmp_path, 1080, 1920)
    assert result.kind == "video" and result.path.name == "replicate_video_00.mp4" and result.path.exists()
    assert result.provenance.source == f"replicate:{VIDEO_MODEL}" and "Wan 2.2" in result.provenance.license
    assert budget.spent_usd == pytest.approx(0.053)
    video_create = next(r for r in router.log if str(r.url) == CREATE_VIDEO)
    assert json.loads(video_create.content)["input"]["image"] == IMAGE_URL
    assert fallback.calls == []


def test_video_text_mode_sends_prompt_only(tmp_path):
    routes = {k: v for k, v in video_routes().items() if "flux" not in k and IMAGE_URL not in k}
    router, budget = Router(routes), CostBudget(0.25)
    video_provider(router, budget, Fallback(), mode="text").fetch("waves", 0, tmp_path, 1080, 1920)
    assert set(json.loads(router.log[0].content)["input"]) == {"prompt"}
    assert budget.spent_usd == pytest.approx(0.05)


def test_video_beyond_video_scenes_delegates_to_fallback(tmp_path):
    router, fallback = Router({}), Fallback()
    assert video_provider(router, CostBudget(1.0), fallback).fetch("x", 1, tmp_path, 1080, 1920) == "fallback-result"
    assert fallback.calls == [1] and router.log == []


def test_video_that_does_not_fit_the_budget_pays_for_nothing(tmp_path):
    router, budget = Router({}), CostBudget(0.04)
    with pytest.raises(ProviderError, match="budget"):
        video_provider(router, budget, Fallback()).fetch("x", 0, tmp_path, 1080, 1920)
    assert router.log == [] and budget.spent_usd == 0


def test_video_still_plus_clip_boundary_releases_video_reservation_without_http(tmp_path):
    router, budget = Router({}), CostBudget(0.052)  # fits $0.05 clip alone, not $0.05 + $0.003 still
    with pytest.raises(ProviderError, match="budget"):
        video_provider(router, budget, Fallback()).fetch("x", 0, tmp_path, 1080, 1920)
    assert router.log == [] and budget.spent_usd == 0


# --- wiring ----------------------------------------------------------------------------------------------------


def _settings(tmp_path, **kw):
    from video_studio.config import Settings

    base = {"data_dir": tmp_path, "pexels_api_key": "", "fal_api_key": "", "replicate_api_token": ""}
    return Settings(**{**base, **kw})


def test_build_providers_puts_replicate_first(tmp_path):
    from video_studio.pipeline import build_providers

    s = _settings(tmp_path, media_provider="replicate", replicate_api_token="r")
    assert build_providers(s).media.name == "replicate_video+replicate_image+procedural"
    s = _settings(tmp_path, media_provider="replicate", replicate_api_token="r", replicate_video_scenes=0)
    assert build_providers(s).media.name == "replicate_image+procedural"
    # An existing VS_MEDIA_PROVIDER=fal deployment switches to Replicate once the token is set; fal stays as backup.
    s = _settings(tmp_path, media_provider="fal", replicate_api_token="r", fal_api_key="f")
    assert build_providers(s).media.name == "replicate_video+fal_video+replicate_image+fal_image+procedural"
    with pytest.raises(ProviderError, match="VS_REPLICATE_API_TOKEN"):
        build_providers(_settings(tmp_path, media_provider="replicate"))


def test_out_of_credit_replicate_degrades_to_free_media(tmp_path):
    """End to end through the wiring: Replicate says 402, the job still gets a (procedural) image for every scene,
    and only the first request reaches Replicate."""
    from video_studio import pipeline

    router = Router({f"POST {CREATE_IMAGE}": lambda r: httpx.Response(402, json={"detail": "insufficient credit"})})
    clock = FakeClock()
    original = pipeline._replicate_client
    pipeline._replicate_client = lambda s: make_client(router, clock, tmp_path)
    try:
        s = _settings(tmp_path, media_provider="replicate", replicate_api_token="r", replicate_video_scenes=0)
        media = pipeline.build_providers(s).media
        results = [media.fetch("forest", i, tmp_path / "m", 1080, 1920) for i in range(3)]
    finally:
        pipeline._replicate_client = original
    assert [r.provenance.source.split(":")[0] for r in results] == ["procedural"] * 3
    assert len(router.log) == 1


# --- director --------------------------------------------------------------------------------------------------


def test_director_images_batch_up_to_four_and_report_cost(tmp_path):
    from video_studio.director.media import ReplicateImages

    urls = [IMAGE_URL.replace("out-0", f"out-{i}") for i in range(4)]
    seen: list[dict] = []

    def create(request):
        seen.append(json.loads(request.content)["input"])
        return httpx.Response(201, json=prediction("d1", "succeeded", urls))

    routes: dict[str, Any] = {f"POST {CREATE_IMAGE}": create}
    for u in urls:
        routes[f"GET {u}"] = lambda r: httpx.Response(200, content=jpeg_bytes(90, 160))
    images = ReplicateImages(make_client(Router(routes), FakeClock(), tmp_path), IMAGE_MODEL, 0.003)
    found, cost = images.generate("an octopus opening a jar", 6, tmp_path, "s1-p1")
    assert seen[0]["num_outputs"] == 4 and seen[0]["aspect_ratio"] == "9:16"
    assert cost == pytest.approx(0.012)
    assert [c.id for c in found] == [f"replicate-s1-p1-{i}" for i in range(4)]
    assert all(c.source == "replicate" and c.width == 90 and c.height == 160 for c in found)
    assert all((tmp_path / "thumbs" / f"replicate-s1-p1-{i}.jpg").exists() for i in range(4))


def test_director_images_unavailable_after_refusal(tmp_path):
    from video_studio.director.media import ReplicateImages

    router = Router({f"POST {CREATE_IMAGE}": lambda r: httpx.Response(401, json={"detail": "Unauthenticated"})})
    images = ReplicateImages(make_client(router, FakeClock(), tmp_path))
    assert images.available()
    with pytest.raises(ProviderError):
        images.generate("x", 2, tmp_path, "s1")
    assert not images.available()


def test_build_director_orders_replicate_then_fal_then_openrouter(tmp_path):
    from video_studio.pipeline import build_director

    base = {"openrouter_api_key": "o", "pipeline": "director"}
    deps = build_director(
        _settings(tmp_path, media_provider="replicate", replicate_api_token="r", fal_api_key="f", **base), None
    )
    assert (deps.images.name, deps.images_backup.name, deps.images_fallback.name) == (
        "replicate",
        "fal",
        "openrouter_image",
    )
    deps = build_director(_settings(tmp_path, media_provider="fal", fal_api_key="f", **base), None)
    assert deps.images.name == "fal" and deps.images_backup is None
    deps = build_director(_settings(tmp_path, media_provider="pexels", replicate_api_token="r", **base), None)
    assert deps.images is None  # stock-only mode never pays for AI images from Replicate
