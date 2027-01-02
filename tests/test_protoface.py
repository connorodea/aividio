"""Exercise the HappyWan tools against the documented HTTP contract without a paid account."""

from __future__ import annotations

import base64
import json
import subprocess
import wave
from decimal import Decimal

import httpx
import pytest
from PIL import Image

from video_studio.config import get_settings
from video_studio.providers import netguard, protoface
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.tools.base import ToolInputError
from video_studio.tools.registry import get_tool

PRICING = {
    "currency": "credits",
    "dynamic": False,
    "qualities": {
        "480p": {"credits_per_second": 4.25, "minimum_seconds": 2, "minimum_credits": 9},
        "720p": {"credits_per_second": 8.5, "minimum_seconds": 2, "minimum_credits": 17},
        "4k": {"credits_per_second": 30, "minimum_seconds": 2, "minimum_credits": 60},
    },
    "operations": {
        "video.edit": {
            "price_grid": {"entries": [{"resolution": "720p", "fixed_price_usd": 0.0, "unit_price_usd": 0.2}]}
        }
    },
    "add_ons": [{"id": "reference_video", "by_quality": {"720p": {"credits_per_second": 10}}}],
}


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp("happywan-media")
    image = root / "first.png"
    Image.new("RGB", (360, 640), "royalblue").save(image)
    audio = root / "reference.wav"
    with wave.open(str(audio), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        out.writeframes(b"\0" * 64000)
    captions = root / "caption.srt"
    captions.write_text("1\n00:00:00,100 --> 00:00:01,900\nAividio integration test\n")
    video = root / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=royalblue:s=720x1280:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=350:duration=2",
            "-i",
            str(captions),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "2:s",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-c:s",
            "mov_text",
            "-t",
            "2",
            str(video),
        ],
        check=True,
    )
    return {"image": image, "audio": audio, "video": video}


@pytest.fixture
def service(monkeypatch, media):
    monkeypatch.setenv("VS_PROTOFACE_API_KEY", "fixture-credential")
    get_settings.cache_clear()
    state = {"posts": [], "polls": 0, "status": "completed", "charged": 17}

    def respond(_transport, request):
        path = request.url.path
        if request.headers.get("host") == "outputs.example":
            assert request.method == "GET" and "authorization" not in request.headers
            return httpx.Response(200, content=state.get("output", media["video"].read_bytes()))
        assert request.url.host == "api.protoface.com"
        assert request.headers["authorization"] == "Bearer fixture-credential"
        if path == "/v1/models/alibaba/happywan":
            return httpx.Response(200, json={"id": protoface.MODEL, "available": True, "pricing": PRICING})
        if path == "/v1/run/alibaba/happywan":
            assert request.method == "POST"
            state["posts"].append((request.headers["idempotency-key"], json.loads(request.read())))
            return httpx.Response(
                state.get("submit_status", 202),
                json={"id": state.get("run_id", "run_fixture"), "status_url": "https://untrusted.example/status"},
            )
        if path == "/v1/runs/run_fixture/status":
            state["polls"] += 1
            if state.get("poll_error"):
                return httpx.Response(503)
            return httpx.Response(200, json={"status": state["status"]})
        assert path == "/v1/runs/run_fixture" and request.method == "GET"
        return httpx.Response(
            200,
            json={
                "id": "run_fixture",
                "status": state["status"],
                "credits": {"charged": state["charged"]},
                "video": {"url": "https://outputs.example/out.mp4?token=private"},
            },
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(netguard, "public_addresses", lambda host, port: ["93.184.215.14"])
    yield state
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("mode", "slots", "options"),
    [
        ("generate", {}, {"prompt": "A blue card turns", "duration": 2, "aspect_ratio": "9:16"}),
        ("animate", {"last_image": "image"}, {"duration": 2, "generate_audio": False}),
        (
            "edit",
            {"video": "video", "reference_image_1": "image", "reference_audio_1": "audio"},
            {"prompt": "Use a softer light", "generate_audio": False},
        ),
        (
            "reference",
            {
                "reference_video_1": "video",
                "reference_image_2": "image",
                "reference_audio_1": "audio",
                "reference_image_1": "image",
            },
            {"prompt": "Follow @Video1", "duration": 2},
        ),
    ],
)
def test_registered_modes_round_trip(mode, slots, options, media, service, tmp_path):
    inputs = {slot: media[kind] for slot, kind in slots.items()}
    result = get_tool(f"happywan-{mode}").run(inputs, options, tmp_path)
    assert len(service["posts"]) == 1
    key, payload = service["posts"][0]
    assert key and payload["operation"] == f"video.{mode}"
    assert all(payload[k] == v for k, v in options.items())
    if mode == "edit":
        assert "duration" not in payload and "aspect_ratio" not in payload
    for slot, path in inputs.items():
        if slot.startswith("reference_"):
            _, kind, index = slot.split("_")
            uri = payload[f"reference_{kind}s"][int(index) - 1]
        else:
            uri = payload[slot]
        assert base64.b64decode(uri.split(",", 1)[1]) == path.read_bytes()
    assert result.files[0].read_bytes() == media["video"].read_bytes()
    assert result.data["run_id"] == "run_fixture" and result.data["charged_usd"] == 0.17
    assert result.data["ai_generated"]


def test_catalog_rates_and_rounding(media):
    src = protoface.MediaInput(media["video"], "video/mp4", Decimal("2.01"))
    payload = {
        "operation": "video.reference",
        "resolution": "720p",
        "duration": 5,
        "economy_mode": True,
        "reference_videos": [src, src],
    }
    assert protoface.estimate_usd(PRICING, payload) == Decimal("1.03")
    with pytest.raises(ProviderError, match="no usable"):
        protoface.estimate_usd(PRICING, {**payload, "resolution": "4k"})
    long_source = protoface.MediaInput(media["video"], "video/mp4", Decimal("48.1"))
    assert protoface.estimate_usd(PRICING, {"operation": "video.edit", "resolution": "720p", "video": long_source}) == 9


@pytest.mark.parametrize(
    ("mode", "keys", "params"),
    [
        ("generate", {}, {"prompt": " ", "duration": 2}),
        ("animate", {}, {}),
        ("generate", {}, {"duration": 46, "prompt": "x"}),
        ("generate", {"image": None}, {"prompt": "x"}),
        ("reference", {"reference_audio_11": None}, {}),
        ("edit", {"video": None}, {"prompt": "x", "duration": 2}),
        ("edit", {"reference_image_1": None}, {"prompt": "x"}),
        ("animate", {"image": None}, {"generate_audio": None}),
    ],
)
def test_invalid_requests_are_refused_before_dispatch(mode, keys, params, service):
    with pytest.raises(ToolInputError):
        get_tool(f"happywan-{mode}").validate(keys, params)
    assert service["posts"] == []


def test_caps_and_missing_credentials(service, monkeypatch, tmp_path):
    tool = get_tool("happywan-generate")
    with pytest.raises(ProviderError, match="budget"):
        tool.run({}, {"prompt": "test", "duration": 45, "max_cost_usd": 200}, tmp_path)
    with pytest.raises(ProviderError, match="budget"):
        tool.run({}, {"prompt": "test", "duration": 2, "max_cost_usd": 0.01}, tmp_path)
    monkeypatch.setenv("VS_PROTOFACE_API_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(ProviderError, match="VS_PROTOFACE_API_KEY"):
        get_tool("happywan-generate").run({}, {"prompt": "test"}, tmp_path)
    assert not service["posts"]


def test_accepted_job_resumes_poll_and_retries_download_once_charged(service, tmp_path):
    budget = CostBudget(1.0)
    payload = {"operation": "video.generate", "prompt": "Blue", "resolution": "720p", "duration": 2}
    with httpx.Client() as http:
        client = protoface.ProtofaceClient("fixture-credential", http)

        def run():
            return client.generate(payload, budget, "unique-per-job", tmp_path / "out.mp4")

        service["poll_error"] = True
        with pytest.raises(ProviderError, match="503"):
            run()
        service.update(poll_error=False, output=b"bad video")
        with pytest.raises(ProviderError, match="playable"):
            run()
        assert not (tmp_path / "out.mp4").exists()
        del service["output"]
        assert run()["charged_usd"] == 0.17
    assert len(service["posts"]) == 1
    assert budget.spent_usd == pytest.approx(0.17)


@pytest.mark.parametrize(("state", "charge"), [("failed", 0), ("canceled", 17)])
def test_terminal_failure_accounts_for_charge(service, state, charge, tmp_path):
    service.update(status=state, charged=charge)
    budget = CostBudget(1)
    with httpx.Client() as http, pytest.raises(ProviderError, match=state):
        protoface.ProtofaceClient("fixture-credential", http).generate(
            {"operation": "video.generate", "prompt": "Blue", "resolution": "720p", "duration": 2},
            budget,
            "once",
            tmp_path / "out.mp4",
        )
    assert budget.spent_usd == charge / 100
    assert not (tmp_path / "out.mp4").exists()


@pytest.mark.db
def test_api_worker_persists_scoped_video_and_replays_job(client, make_tenant, service, media):
    _, mine = make_tenant("happywan-owner")
    _, other = make_tenant("happywan-other")
    route = "/v1/tools/happywan-generate/runs"
    req = {"params": {"duration": 2, "aspect_ratio": "9:16", "prompt": "Test card"}}
    headers = {**mine, "Idempotency-Key": "happywan-e2e"}
    queue = client.post(route, headers=headers, json=req)
    assert queue.status_code == 202, queue.text
    job_id = queue.json()["id"]
    assert client.post(route, headers=headers, json=req).json()["id"] == job_id
    job = client.get(f"/v1/jobs/{job_id}", headers=mine).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["ai_generated"] and job["result"]["assets"][0]["id"]
    path = f"/v1/tools/runs/{job_id}/files/happywan.mp4"
    assert client.get(path, headers=mine).content == media["video"].read_bytes()
    assert client.get(path, headers=other).status_code == 404
    foreign = client.post(
        "/v1/tools/happywan-edit/runs",
        headers=other,
        json={"inputs": {"video": job["result"]["assets"][0]["id"]}, "params": {"prompt": "Test"}},
    )
    assert foreign.status_code == 404
    assert len(service["posts"]) == 1
