"""Offline tests for generative media tools (`bg-extend`, `object-remove`, `object-remove-video`, `talking-photo`)."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from PIL import Image

from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.providers.fal import FalClient
from video_studio.providers.replicate import ReplicateClient
from video_studio.tools import TOOLS, get_tool
from video_studio.tools.base import ToolInputError
from video_studio.tools.generative import (
    DEFAULT_BG_EXTEND_FAL_MODEL,
    DEFAULT_BG_EXTEND_REPLICATE_MODEL,
    DEFAULT_OBJECT_REMOVE_FAL_MODEL,
    DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL,
    DEFAULT_TALKING_PHOTO_FAL_MODEL,
    DEFAULT_TALKING_PHOTO_REPLICATE_MODEL,
    DEFAULT_VIDEO_REMOVE_FAL_MODEL,
    DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL,
    BgExtendTool,
    ObjectRemoveTool,
    ObjectRemoveVideoTool,
    TalkingPhotoTool,
    _ffprobe_json,
)

FAL_STATUS_URL = "https://queue.fal.run/requests/r1/status"
FAL_RESULT_URL = "https://queue.fal.run/requests/r1"
FAL_OUT_IMAGE_URL = "https://media.fal.run/out.png"
FAL_OUT_VIDEO_URL = "https://media.fal.run/out.mp4"

REP_API = "https://api.replicate.com/v1"
REP_OUT_IMAGE_URL = "https://replicate.delivery/xezq/out.png"
REP_OUT_VIDEO_URL = "https://replicate.delivery/xezq/out.mp4"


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


def valid_rights() -> dict[str, Any]:
    return {
        "rights_attested": True,
        "attested_by": "tenant:demo-user",
        "attested_at": "2026-12-12T12:00:00Z",
        "license_basis": "customer-owned",
    }


def valid_consent() -> dict[str, Any]:
    return {
        "who": "Jane Doe (actor release #2026-42)",
        "when": "2026-12-12T12:00:00Z",
        "scope": "Product demo narration video for commercial distribution",
        "attested_by": "tenant:demo-user",
    }


def png_bytes(width: int = 128, height: int = 72, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(scope="module")
def media_fixtures(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Generate tiny local image, audio, and video fixtures with PIL and ffmpeg lavfi."""
    root = tmp_path_factory.mktemp("gen-fixtures")
    img_path = root / "sample.png"
    Image.new("RGB", (64, 64), (30, 80, 160)).save(img_path, format="PNG")

    mask_path = root / "mask.png"
    mask = Image.new("L", (64, 64), 0)
    for y in range(16, 32):
        for x in range(16, 32):
            mask.putpixel((x, y), 255)
    mask.save(mask_path, format="PNG")

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for media fixture generation"

    video_path = root / "sample.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=96x64:rate=10",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            str(video_path),
        ],
        check=True,
        capture_output=True,
    )

    audio_path = root / "tone.wav"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(audio_path),
        ],
        check=True,
        capture_output=True,
    )

    av_mp4_path = root / "talking_stub.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=96x64:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(av_mp4_path),
        ],
        check=True,
        capture_output=True,
    )

    return {
        "image": img_path,
        "mask": mask_path,
        "video": video_path,
        "audio": audio_path,
        "av_mp4": av_mp4_path,
    }


def make_fal_client(model_id: str, output_payload: dict[str, Any], download_url: str, download_bytes: bytes):
    clock = FakeClock()
    requests_log: list[httpx.Request] = []
    states = iter(["IN_QUEUE", "COMPLETED"])

    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        url = str(request.url)
        if url == f"https://queue.fal.run/{model_id}" and request.method == "POST":
            return httpx.Response(
                200,
                json={"request_id": "r1", "status_url": FAL_STATUS_URL, "response_url": FAL_RESULT_URL},
            )
        if url == FAL_STATUS_URL:
            return httpx.Response(200, json={"status": next(states)})
        if url == FAL_RESULT_URL:
            return httpx.Response(200, json=output_payload)
        if url == download_url:
            return httpx.Response(200, content=download_bytes)
        raise AssertionError(f"unexpected fal request: {request.method} {url}")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = FalClient("fal-test-key", client=http, poll_interval_s=0.01, sleep=clock.sleep, clock=clock.clock)
    return client, requests_log


def make_replicate_client(model_id: str, output_url: str, download_bytes: bytes):
    clock = FakeClock()
    requests_log: list[httpx.Request] = []
    states = iter(["processing", "succeeded"])

    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        url = str(request.url)
        if url == f"{REP_API}/models/{model_id}/predictions" and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "id": "p1",
                    "status": "starting",
                    "urls": {"get": f"{REP_API}/predictions/p1", "cancel": f"{REP_API}/predictions/p1/cancel"},
                },
            )
        if url == f"{REP_API}/predictions/p1":
            st = next(states)
            return httpx.Response(
                200,
                json={
                    "id": "p1",
                    "status": st,
                    "output": [output_url] if st == "succeeded" else None,
                    "urls": {"get": f"{REP_API}/predictions/p1", "cancel": f"{REP_API}/predictions/p1/cancel"},
                },
            )
        if url == output_url:
            return httpx.Response(200, content=download_bytes)
        raise AssertionError(f"unexpected replicate request: {request.method} {url}")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ReplicateClient(
        "r8-test-token",
        client=http,
        poll_interval_s=0.01,
        sleep=clock.sleep,
        clock=clock.clock,
        wall_clock=clock.wall_clock,
    )
    return client, requests_log


# --- Registry, schemas, and contract checks -------------------------------------------------------------------


def test_registry_and_schemas_valid():
    expected = ("bg-extend", "object-remove", "object-remove-video", "talking-photo")
    for name in expected:
        assert name in TOOLS
        tool = get_tool(name)
        assert tool.name == name
        jsonschema.Draft202012Validator.check_schema(tool.params_schema)

    with pytest.raises(KeyError):
        get_tool("does-not-exist")

    assert BgExtendTool.needs_rights is False and BgExtendTool.needs_consent is False
    assert ObjectRemoveTool.needs_rights is True and ObjectRemoveTool.needs_consent is False
    assert ObjectRemoveVideoTool.needs_rights is True and ObjectRemoveVideoTool.needs_consent is False
    assert TalkingPhotoTool.needs_consent is True and TalkingPhotoTool.needs_rights is False


def test_object_remove_not_marketed_as_watermark_remover():
    docs_text = Path("docs/TOOLS.md").read_text(encoding="utf-8").lower()
    for tool_cls in (ObjectRemoveTool, ObjectRemoveVideoTool):
        assert "watermark" not in tool_cls.summary.lower()
        assert "watermark" not in tool_cls.name.lower()
    assert "watermark remover" not in docs_text
    for name in ("bg-extend", "object-remove", "object-remove-video", "talking-photo"):
        assert f"`{name}`" in docs_text


# --- 1. bg-extend ---------------------------------------------------------------------------------------------


def test_bg_extend_availability_and_validation(media_fixtures, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_FAL_API_KEY", "")
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "")
    get_settings.cache_clear()
    tool = BgExtendTool()
    ok, reason = tool.available()
    assert not ok
    assert "VS_FAL_API_KEY" in reason

    monkeypatch.setenv("VS_FAL_API_KEY", "test-fal-key")
    get_settings.cache_clear()
    assert tool.available() == (True, "")

    with pytest.raises(ToolInputError) as exc:
        tool.validate({"image": media_fixtures["image"]}, {})
    assert any(e["path"] == "params.aspect_ratio" for e in exc.value.errors)

    with pytest.raises(ToolInputError):
        tool.validate({"image": media_fixtures["image"]}, {"aspect_ratio": "wide"})

    with pytest.raises(ToolInputError):
        tool.validate({"image": media_fixtures["image"]}, {"width": 32, "height": 32})

    with pytest.raises(ToolInputError) as noncomm:
        tool.validate({"image": media_fixtures["image"]}, {"aspect_ratio": "16:9", "model": "flux-fill-dev"})
    assert "commercial" in str(noncomm.value).lower()


def test_bg_extend_run_fal_and_replicate_and_cost_guard(media_fixtures, tmp_path):
    fal_client, fal_log = make_fal_client(
        DEFAULT_BG_EXTEND_FAL_MODEL,
        {"images": [{"url": FAL_OUT_IMAGE_URL, "content_type": "image/png"}]},
        FAL_OUT_IMAGE_URL,
        png_bytes(128, 72),
    )
    tool = BgExtendTool(fal_client=fal_client)
    est = tool.estimate_cost({"image": media_fixtures["image"]}, {"aspect_ratio": "16:9", "provider": "fal"})
    assert est.estimated_usd is not None and est.estimated_usd > 0
    assert est.unit == "megapixel"

    out = tool.run({"image": media_fixtures["image"]}, {"aspect_ratio": "16:9", "provider": "fal"}, tmp_path / "fal")
    assert len(out.files) == 1 and out.files[0].is_file()
    assert out.data["provider"] == "fal"
    assert out.data["target_size"]["width"] > out.data["source_size"]["width"]
    assert out.data["cost_estimate"]["estimated_usd"] == est.estimated_usd
    submit_body = json.loads(fal_log[0].content.decode())
    assert submit_body["image_url"].startswith("data:image/png;base64,")
    assert submit_body["mask_url"].startswith("data:image/png;base64,")

    # Cost cap stops before sending HTTP.
    fal_log.clear()
    with pytest.raises(ProviderError, match="exceeds max_cost_usd"):
        tool.run(
            {"image": media_fixtures["image"]},
            {"aspect_ratio": "16:9", "provider": "fal", "max_cost_usd": 0.00001},
            tmp_path / "cap",
        )
    assert fal_log == []

    # Unknown custom model reports null cost with explicit reason from providers.budget.
    unknown_est = tool.estimate_cost(
        {"image": media_fixtures["image"]},
        {"aspect_ratio": "16:9", "provider": "fal", "model": "fal-ai/custom-outpaint-v9"},
    )
    assert unknown_est.estimated_usd is None
    assert unknown_est.reason and "MODEL_PRICING" in unknown_est.reason
    assert out.data["generation_request"]["status"] == "settled"
    assert out.data["generation_request"]["request_id"].startswith("gen_")
    ledger_path = tmp_path / "fal" / "budget_ledger.json"
    assert ledger_path.is_file()
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["spent_usd"] == pytest.approx(est.estimated_usd, abs=1e-6)
    assert ledger["reserved_usd"] == 0.0

    # Replicate path.
    rep_client, rep_log = make_replicate_client(
        DEFAULT_BG_EXTEND_REPLICATE_MODEL, REP_OUT_IMAGE_URL, png_bytes(128, 72)
    )
    rep_tool = BgExtendTool(replicate_client=rep_client)
    rep_out = rep_tool.run(
        {"image": media_fixtures["image"]},
        {"aspect_ratio": "16:9", "provider": "replicate"},
        tmp_path / "rep",
    )
    assert rep_out.files[0].is_file()
    assert rep_out.data["provider"] == "replicate"
    assert len(rep_log) >= 3


# --- 2. object-remove -----------------------------------------------------------------------------------------


def test_object_remove_enforces_rights_and_refuses_third_party_marks(media_fixtures):
    tool = ObjectRemoveTool()
    box = {"x": 8, "y": 8, "width": 16, "height": 16}

    # Missing rights attestation -> refused.
    with pytest.raises(ToolInputError) as missing:
        tool.validate({"image": media_fixtures["image"]}, {"box": box})
    assert any("rights_attestation" in e["path"] for e in missing.value.errors)

    # Naive datetime in rights attestation -> refused.
    bad_rights = {**valid_rights(), "attested_at": "2026-12-12T12:00:00"}
    with pytest.raises(ToolInputError):
        tool.validate({"image": media_fixtures["image"]}, {"rights_attestation": bad_rights, "box": box})

    # Third-party mark refusals across fields.
    refused_cases = [
        {"third_party_mark": True},
        {"subject_owner": "third_party"},
        {"subject_owner": "stock"},
        {"prompt": "remove Getty watermark from the corner"},
        {"reason": "this watermark belongs to another photographer"},
        {"target": "someone else's logo"},
    ]
    for extra in refused_cases:
        with pytest.raises(ToolInputError, match="third-party|third party"):
            tool.validate(
                {"image": media_fixtures["image"]},
                {"rights_attestation": valid_rights(), "box": box, **extra},
            )

    # Legitimate customer-owned edit passes validation.
    tool.validate(
        {"image": media_fixtures["image"]},
        {
            "rights_attestation": valid_rights(),
            "box": box,
            "target": "boom microphone",
            "subject_owner": "customer",
        },
    )


def test_object_remove_local_and_hosted_runs(media_fixtures, tmp_path):
    # Local Apache-2.0 LaMa backend with injectable runner.
    called: list[tuple[tuple[int, int], tuple[int, int]]] = []

    def fake_lama(img: Image.Image, mask: Image.Image) -> Image.Image:
        called.append((img.size, mask.size))
        return Image.new("RGB", img.size, (90, 90, 90))

    local_tool = ObjectRemoveTool(local_inpainter=fake_lama)
    assert local_tool.available("local") == (True, "")
    local_out = local_tool.run(
        {"image": media_fixtures["image"]},
        {"rights_attestation": valid_rights(), "box": [10, 10, 20, 20], "backend": "local"},
        tmp_path / "local",
    )
    assert called == [((64, 64), (64, 64))]
    assert local_out.files[0].is_file()
    assert local_out.data["backend"] == "local"
    assert local_out.data["cost_estimate"]["estimated_usd"] == 0.0
    assert "Apache-2.0" in local_out.data["model_license"]

    # Hosted Replicate LaMa path.
    rep_client, rep_log = make_replicate_client(
        DEFAULT_OBJECT_REMOVE_REPLICATE_MODEL, REP_OUT_IMAGE_URL, png_bytes(64, 64)
    )
    rep_tool = ObjectRemoveTool(replicate_client=rep_client)
    rep_out = rep_tool.run(
        {"image": media_fixtures["image"], "mask": media_fixtures["mask"]},
        {"rights_attestation": valid_rights(), "backend": "hosted", "provider": "replicate"},
        tmp_path / "rep",
    )
    assert rep_out.files[0].is_file()
    assert rep_out.data["provider"] == "replicate"
    assert rep_out.data["cost_estimate"]["estimated_usd"] == 0.002
    assert rep_out.data["rights_attestation"]["license_basis"] == "customer-owned"
    assert len(rep_log) >= 3

    # Hosted fal path.
    fal_client, _fal_log = make_fal_client(
        DEFAULT_OBJECT_REMOVE_FAL_MODEL,
        {"images": [{"url": FAL_OUT_IMAGE_URL, "content_type": "image/png"}]},
        FAL_OUT_IMAGE_URL,
        png_bytes(64, 64),
    )
    fal_tool = ObjectRemoveTool(fal_client=fal_client)
    fal_out = fal_tool.run(
        {"image": media_fixtures["image"]},
        {"rights_attestation": valid_rights(), "box": {"x": 8, "y": 8, "width": 16, "height": 16}, "provider": "fal"},
        tmp_path / "fal",
    )
    assert fal_out.files[0].is_file()
    assert fal_out.data["provider"] == "fal"
    assert fal_out.data["cost_estimate"]["estimated_usd"] is not None


# --- 3. object-remove-video -----------------------------------------------------------------------------------


def test_object_remove_video_validation_cost_and_runs(media_fixtures, tmp_path):
    tool = ObjectRemoveVideoTool()
    box = {"x": 10, "y": 10, "width": 20, "height": 20}

    # Refuses non-commercial ProPainter / DiffuEraser overrides.
    for bad_model in ("sczhou/propainter", "alibaba/diffueraser"):
        with pytest.raises(ToolInputError, match="commercial"):
            tool.validate(
                {"video": media_fixtures["video"]},
                {"rights_attestation": valid_rights(), "box": box, "model": bad_model},
            )

    # Refuses third-party mark removal.
    with pytest.raises(ToolInputError, match="third-party|third party"):
        tool.validate(
            {"video": media_fixtures["video"]},
            {"rights_attestation": valid_rights(), "box": box, "reason": "remove Shutterstock watermark"},
        )

    # fal.ai Wan 2.1 VACE run with real tiny MP4 fixture.
    mp4_bytes = media_fixtures["video"].read_bytes()
    fal_client, fal_log = make_fal_client(
        DEFAULT_VIDEO_REMOVE_FAL_MODEL,
        {"video": {"url": FAL_OUT_VIDEO_URL}},
        FAL_OUT_VIDEO_URL,
        mp4_bytes,
    )
    fal_tool = ObjectRemoveVideoTool(fal_client=fal_client)
    est = fal_tool.estimate_cost(
        {"video": media_fixtures["video"]},
        {"rights_attestation": valid_rights(), "box": box, "provider": "fal"},
    )
    assert est.estimated_usd is not None and est.estimated_usd == pytest.approx(0.08, abs=0.01)

    out = fal_tool.run(
        {"video": media_fixtures["video"]},
        {"rights_attestation": valid_rights(), "box": box, "provider": "fal"},
        tmp_path / "vid-fal",
    )
    assert out.files[0].is_file()
    info = _ffprobe_json(out.files[0])
    assert any(s.get("codec_type") == "video" for s in info.get("streams", []))
    assert out.data["cost_estimate"]["estimated_usd"] == est.estimated_usd
    assert "Apache-2.0" in out.data["model_license"]
    assert len(fal_log) >= 3

    # Replicate Wan VACE path + unknown pricing override check.
    rep_client, _rep_log = make_replicate_client(DEFAULT_VIDEO_REMOVE_REPLICATE_MODEL, REP_OUT_VIDEO_URL, mp4_bytes)
    rep_tool = ObjectRemoveVideoTool(replicate_client=rep_client)
    rep_out = rep_tool.run(
        {"video": media_fixtures["video"]},
        {"rights_attestation": valid_rights(), "box": box, "provider": "replicate"},
        tmp_path / "vid-rep",
    )
    assert rep_out.files[0].is_file()
    assert rep_out.data["provider"] == "replicate"

    unknown_est = rep_tool.estimate_cost(
        {"video": media_fixtures["video"]},
        {"rights_attestation": valid_rights(), "box": box, "provider": "replicate", "model": "vendor/custom-vace"},
    )
    assert unknown_est.estimated_usd is None
    assert unknown_est.reason is not None


# --- 4. talking-photo -----------------------------------------------------------------------------------------


class FakeTTS:
    name = "fake_tts"

    def __init__(self, wav_fixture: Path) -> None:
        self._wav = wav_fixture
        self.texts: list[str] = []

    def synthesize(self, text: str, out_path: Path) -> Path:
        self.texts.append(text)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._wav, out_path)
        return out_path


def test_talking_photo_consent_and_insightface_guardrails(media_fixtures):
    tool = TalkingPhotoTool()

    # Missing consent -> refused.
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"image": media_fixtures["image"], "audio": media_fixtures["audio"]}, {})
    assert any("consent_attestation" in e["path"] for e in exc.value.errors)

    # Naive timestamp or confirmed=False -> refused.
    with pytest.raises(ToolInputError):
        tool.validate(
            {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
            {"consent_attestation": {**valid_consent(), "when": "2026-12-12T12:00:00"}},
        )
    with pytest.raises(ToolInputError):
        tool.validate(
            {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
            {"consent_attestation": {**valid_consent(), "confirmed": False}},
        )

    # Must supply exactly one of audio or text.
    with pytest.raises(ToolInputError):
        tool.validate({"image": media_fixtures["image"]}, {"consent_attestation": valid_consent()})
    with pytest.raises(ToolInputError):
        tool.validate(
            {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
            {"consent_attestation": valid_consent(), "text": "Hello world"},
        )

    # InsightFace-dependent models are blocked.
    for blocked in ("liveportrait-v1", "fudan/hallo", "tmely/musetalk", "vinthony/sadtalker", "insightface-lip"):
        with pytest.raises(ToolInputError, match="commercial"):
            tool.validate(
                {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
                {"consent_attestation": valid_consent(), "model": blocked},
            )


def test_talking_photo_audio_and_text_runs_embed_ai_disclosure_metadata(media_fixtures, tmp_path):
    av_bytes = media_fixtures["av_mp4"].read_bytes()

    # 1. Photo + audio via Replicate (Wan 2.2 S2V 14B, Apache-2.0).
    rep_client, rep_log = make_replicate_client(DEFAULT_TALKING_PHOTO_REPLICATE_MODEL, REP_OUT_VIDEO_URL, av_bytes)
    rep_tool = TalkingPhotoTool(replicate_client=rep_client)
    est_rep = rep_tool.estimate_cost(
        {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
        {"consent_attestation": valid_consent(), "provider": "replicate"},
    )
    assert est_rep.estimated_usd == pytest.approx(0.10, abs=0.01)

    out_rep = rep_tool.run(
        {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
        {"consent_attestation": valid_consent(), "provider": "replicate"},
        tmp_path / "tp-rep",
    )
    mp4_path = out_rep.files[0]
    assert mp4_path.is_file()
    assert out_rep.data["audio_source"] == "upload"
    assert out_rep.data["consent_attestation"]["who"] == valid_consent()["who"]
    assert out_rep.data["ai_disclosure"]["ai_generated"] is True
    assert out_rep.data["ai_disclosure"]["embedded_in_container"] is True
    assert out_rep.data["cost_estimate"]["estimated_usd"] == est_rep.estimated_usd
    assert len(rep_log) >= 3

    # Verify container-level AI disclosure tags with real ffprobe!
    probed = _ffprobe_json(mp4_path)
    tags = {k.lower(): v for k, v in (probed.get("format", {}).get("tags") or {}).items()}
    assert tags.get("ai_generated") == "true"
    assert "ai-generated" in tags.get("comment", "").lower()
    assert "video-studio:talking-photo" in tags.get("ai_generator", "")
    assert tags.get("ai_model") == DEFAULT_TALKING_PHOTO_REPLICATE_MODEL

    # 2. Photo + text (synthesized via wrapped TTS) via fal.ai (VEED Fabric 1.0, 720p tier).
    fal_client, fal_log = make_fal_client(
        DEFAULT_TALKING_PHOTO_FAL_MODEL,
        {"video": {"url": FAL_OUT_VIDEO_URL}},
        FAL_OUT_VIDEO_URL,
        av_bytes,
    )
    fake_tts = FakeTTS(media_fixtures["audio"])
    fal_tool = TalkingPhotoTool(fal_client=fal_client, tts_provider=fake_tts)
    est_480 = fal_tool.estimate_cost(
        {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
        {"consent_attestation": valid_consent(), "provider": "fal", "resolution": "480p"},
    )
    est_720 = fal_tool.estimate_cost(
        {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
        {"consent_attestation": valid_consent(), "provider": "fal", "resolution": "720p"},
    )
    assert est_480.estimated_usd == pytest.approx(0.08, abs=0.01)
    assert est_720.estimated_usd == pytest.approx(0.15, abs=0.01)

    out_fal = fal_tool.run(
        {"image": media_fixtures["image"]},
        {
            "consent_attestation": valid_consent(),
            "text": "Hello from Video Studio.",
            "provider": "fal",
            "resolution": "720p",
        },
        tmp_path / "tp-fal",
    )
    assert fake_tts.texts == ["Hello from Video Studio."]
    assert out_fal.data["audio_source"] == "tts"
    assert out_fal.data["resolution"] == "720p"
    assert out_fal.data["cost_estimate"]["estimated_usd"] == pytest.approx(0.15, abs=0.01)
    assert out_fal.files[0].is_file()
    assert len(fal_log) >= 3

    # Unknown custom model pricing returns None + reason.
    unknown = fal_tool.estimate_cost(
        {"image": media_fixtures["image"], "audio": media_fixtures["audio"]},
        {"consent_attestation": valid_consent(), "provider": "fal", "model": "fal-ai/custom-avatar-v9"},
    )
    assert unknown.estimated_usd is None
    assert unknown.reason is not None


def test_budget_reservations_reconciliation_and_no_duplicate_pricing(media_fixtures, tmp_path):
    # Confirm duplicate pricing table and VS_TOOLS_PRICING_JSON were eliminated.
    from video_studio.tools import generative as gen_mod

    assert not hasattr(gen_mod, "DEFAULT_MODEL_PRICING")
    assert "VS_TOOLS_PRICING_JSON" not in Path(gen_mod.__file__).read_text(encoding="utf-8")

    # Explicit null override marks pricing unknown and require_known_cost blocks HTTP.
    fal_client, fal_log = make_fal_client(
        DEFAULT_BG_EXTEND_FAL_MODEL,
        {"images": [{"url": FAL_OUT_IMAGE_URL, "content_type": "image/png"}]},
        FAL_OUT_IMAGE_URL,
        png_bytes(128, 72),
    )
    bg_tool = BgExtendTool(
        fal_client=fal_client,
        pricing_overrides={
            f"fal:{DEFAULT_BG_EXTEND_FAL_MODEL}": None,
            "fal:fal-ai/custom-outpaint": {"unit": "megapixel", "unit_price_usd": 0.25},
        },
    )
    unknown = bg_tool.estimate_cost({"image": media_fixtures["image"]}, {"aspect_ratio": "16:9", "provider": "fal"})
    assert unknown.estimated_usd is None
    assert unknown.reason is not None

    with pytest.raises(ProviderError, match="unknown cost"):
        bg_tool.run(
            {"image": media_fixtures["image"]},
            {"aspect_ratio": "16:9", "provider": "fal", "require_known_cost": True},
            tmp_path / "req-cost",
        )
    assert fal_log == []

    custom = bg_tool.estimate_cost(
        {"image": media_fixtures["image"]},
        {"aspect_ratio": "16:9", "provider": "fal", "model": "fal-ai/custom-outpaint"},
    )
    assert custom.estimated_usd is not None and custom.unit_price_usd == 0.25

    # Persisted CostBudget reservation, settlement, release, uncertain hold, and reload-from-disk durability.
    ledger_path = tmp_path / "shared_ledger.json"
    budget = CostBudget(0.10, ledger_path=ledger_path)
    r1 = budget.reserve(0.06, what="op-1", provider="fal", model="m1")
    assert budget.reserved_usd == pytest.approx(0.06)
    assert budget.committed_usd == pytest.approx(0.06)
    assert not budget.can_afford(0.05)

    # Reload from disk sees persisted reservation and enforces the cap.
    reloaded = CostBudget(0.10, ledger_path=ledger_path)
    assert reloaded.reserved_usd == pytest.approx(0.06)
    with pytest.raises(ProviderError, match="cost budget exceeded"):
        reloaded.reserve(0.05, what="op-2", provider="fal", model="m1")

    # Settle r1 to actual spend 0.04 -> frees 0.02 back to the cap.
    reloaded.settle(r1.request_id, actual_usd=0.04, provider_request_id="prov-1")
    assert reloaded.spent_usd == pytest.approx(0.04)
    assert reloaded.reserved_usd == 0.0
    assert reloaded.can_afford(0.06)

    # Release frees reserved funds; mark_uncertain holds funds until reconciled.
    r2 = reloaded.reserve(0.05, what="op-3", provider="fal", model="m1")
    reloaded.release(r2.request_id, reason="400 bad request")
    assert reloaded.committed_usd == pytest.approx(0.04)

    r3 = reloaded.reserve(0.05, what="op-4", provider="fal", model="m1")
    reloaded.mark_uncertain(r3.request_id, reason="504 gateway timeout")
    assert reloaded.reserved_usd == pytest.approx(0.05)
    assert reloaded.committed_usd == pytest.approx(0.09)
    assert not reloaded.can_afford(0.02)

    # Empty all-black mask is refused cleanly before any provider call.
    blank_mask = tmp_path / "blank_mask.png"
    Image.new("L", (64, 64), 0).save(blank_mask, format="PNG")
    obj_tool = ObjectRemoveTool(fal_client=fal_client)
    with pytest.raises(ToolInputError, match="no selected pixels"):
        obj_tool.run(
            {"image": media_fixtures["image"], "mask": blank_mask},
            {"rights_attestation": valid_rights(), "provider": "fal"},
            tmp_path / "blank",
        )
