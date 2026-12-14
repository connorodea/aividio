"""Regression tests for Findings #8 (voices/channels API), #9 (TTS auto & director default voice),
#10 (Replicate pinned community models & provider rejection), #16 (Replicate Whisper auto/budget/options),
and #22 (provider_license separation on TTS & Transcribe tools)."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

import httpx
import pytest

from video_studio import voices
from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.pipeline import _tts_factory
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.providers.hosted_tts import FalTTS, ReplicateTTS
from video_studio.providers.replicate import ReplicateClient
from video_studio.tools.audio_ai import TranscribeTool, TTSTool
from video_studio.tools.base import ToolInputError


def _make_wav(path: Path, *, duration_s: float = 1.0, rate: int = 24000) -> Path:
    n = int(rate * duration_s)
    samples = [int(8000 * math.sin(2.0 * math.pi * 440.0 * i / rate)) for i in range(n)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return path


# ---------------------------------------------------------------------------
# Finding #10: Pinned Replicate community versions & incompatible provider rejection
# ---------------------------------------------------------------------------


def test_f10_replicate_kokoro_and_parler_use_pinned_predictions_endpoint(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    wav_bytes = _make_wav(tmp_path / "fixture.wav").read_bytes()
    requests_seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        requests_seen.append((request.method, request.url.path, body))
        if request.url.host == "api.replicate.com":
            return httpx.Response(
                200,
                json={"id": "pred_pin", "status": "succeeded", "output": "https://replicate.delivery/pin.wav"},
            )
        if str(request.url) == "https://replicate.delivery/pin.wav":
            return httpx.Response(200, content=wav_bytes)
        raise AssertionError(f"Unexpected {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        rep = ReplicateClient("rep-tok", client=http, poll_interval_s=0.0)
        kokoro = ReplicateTTS("rep-tok", model="kokoro", voice="af_heart", speed=1.1, client=rep)
        kokoro.synthesize("Hello pinned kokoro", tmp_path / "kokoro.wav")

        parler = ReplicateTTS("rep-tok", model="parler-tts", voice="calm narrator", client=rep)
        parler.synthesize("Hello pinned parler", tmp_path / "parler.wav")

    post_calls = [(path, body) for method, path, body in requests_seen if method == "POST"]
    assert len(post_calls) == 2

    # Both community models must POST to /v1/predictions with explicit version hashes, never /v1/models/.../predictions.
    assert post_calls[0][0] == "/v1/predictions"
    assert post_calls[0][1]["version"] == "f559560eb822dc509045f3921a1921234918b91739db4bf3daab2169b71c7a13"
    assert post_calls[0][1]["input"] == {"text": "Hello pinned kokoro", "speed": 1.1, "voice": "af_heart"}

    assert post_calls[1][0] == "/v1/predictions"
    assert post_calls[1][1]["version"] == "bf38249a8cc143b97b5108570d1c81b8321881dd91fe7837877e7dfa3a0fad27"
    assert post_calls[1][1]["input"] == {"prompt": "Hello pinned parler", "description": "calm narrator"}


def test_f10_fal_rejects_replicate_only_parler_model():
    with pytest.raises(ProviderError, match="not supported on provider 'fal'"):
        FalTTS("fal-key", model="parler-tts")


# ---------------------------------------------------------------------------
# Finding #8: Channel/Job voice refs, provider-specific validation, /v1/voices
# ---------------------------------------------------------------------------


def test_f8_channel_config_and_provider_voice_validation():
    assert ChannelConfig(voice="fish:sample_123").voice == "fish:sample_123"
    assert ChannelConfig(voice="openai:nova").voice == "openai:nova"
    assert ChannelConfig(voice="elevenlabs:el_voice_1").voice == "elevenlabs:el_voice_1"
    assert ChannelConfig(voice="fal:kokoro").voice == "fal:kokoro"

    fish_cfg = Settings(_env_file=None, tts_provider="fish_audio")
    assert voices.check_choice(fish_cfg, "fish:sample_123") is None
    assert voices.check_choice(fish_cfg, "openai:nova") is not None

    oa_cfg = Settings(_env_file=None, tts_provider="openai")
    assert voices.check_choice(oa_cfg, "openai:nova") is None
    assert voices.check_choice(oa_cfg, "nova") is None
    assert voices.check_choice(oa_cfg, "fish:sample_123") is not None

    el_cfg = Settings(_env_file=None, tts_provider="elevenlabs", elevenlabs_voice_id="el_default_1")
    assert voices.check_choice(el_cfg, "elevenlabs:el_default_1") is None
    assert voices.check_choice(el_cfg, "elevenlabs:other_tenant_clone") is not None
    assert voices.check_choice(el_cfg, "openai:nova") is not None

    el_no_default = Settings(_env_file=None, tts_provider="elevenlabs")
    assert voices.check_choice(el_no_default, "elevenlabs:abc123") is not None


def test_f8_api_voices_list_and_job_voice_inheritance(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    _, owner = make_tenant()
    _, other = make_tenant()

    # 1. Server configured for OpenAI exposes voices with preview_available=False and validates job/channel voice.
    oa_settings = Settings(_env_file=None, tts_provider="openai", openai_api_key="oa-key")
    monkeypatch.setattr("video_studio.api.get_settings", lambda: oa_settings)

    res = client.get("/v1/voices", headers=owner)
    assert res.status_code == 200
    by_id = {v["id"]: v for v in res.json()}
    assert "openai:nova" in by_id and "openai:alloy" in by_id
    assert by_id["openai:nova"]["preview_available"] is False
    assert by_id["openai:nova"]["preview_url"] is None
    # Previewing a listed remote provider voice returns explicit 422 (not misleading 404); unknown returns 404.
    assert client.get("/v1/voices/openai:nova/preview", headers=owner).status_code == 422
    assert client.get("/v1/voices/openai:nonexistent/preview", headers=owner).status_code == 404

    # Explicit job with valid OpenAI voice succeeds; wrong-provider voice fails 422.
    ok_job = client.post("/v1/jobs", json={"topic": "How tides work", "voice": "openai:nova"}, headers=owner)
    assert ok_job.status_code == 202, ok_job.text
    bad_job = client.post("/v1/jobs", json={"topic": "How tides work", "voice": "fish:abc123"}, headers=owner)
    assert bad_job.status_code == 422

    # Server fallback when no voice is supplied succeeds.
    fallback_job = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=owner)
    assert fallback_job.status_code == 202, fallback_job.text

    # 2. Server configured for Fish Audio accepts channel inheritance with fish: voice without listing account voices.
    fish_settings = Settings(_env_file=None, tts_provider="fish_audio", fish_api_key="fish-key")
    monkeypatch.setattr("video_studio.api.get_settings", lambda: fish_settings)
    fish_voices = client.get("/v1/voices", headers=owner)
    assert fish_voices.status_code == 200
    assert not any(v.get("provider") == "fish_audio" for v in fish_voices.json())

    chan = client.post(
        "/v1/channels",
        json={"name": "Fish Channel", "slug": "fish-chan", "config": {"voice": "fish:sample_fish"}},
        headers=owner,
    )
    assert chan.status_code == 201, chan.text
    chan_id = chan.json()["id"]
    inherited = client.post("/v1/jobs", json={"topic": "Ocean waves", "channel_id": chan_id}, headers=owner)
    assert inherited.status_code == 202, inherited.text

    # Cross-tenant isolation: other tenant cannot see owner's private custom voices on /v1/voices.
    designed = client.post(
        "/v1/voice-studio/voices/design",
        json={"name": "Private Narrator", "description": "Warm calm narrator voice"},
        headers=owner,
    )
    assert designed.status_code == 201, designed.text
    custom_vid = f"custom:{designed.json()['id']}"
    assert any(v["id"] == custom_vid for v in client.get("/v1/voices", headers=owner).json())
    assert not any(v["id"] == custom_vid for v in client.get("/v1/voices", headers=other).json())


# ---------------------------------------------------------------------------
# Finding #9: TTSTool auto selects configured provider & director resolves default voice
# ---------------------------------------------------------------------------


def test_f9_tts_tool_auto_and_director_default_voice(tmp_path: Path):
    for name, extra in [
        ("openai", {"openai_api_key": "fixture"}),
        ("elevenlabs", {"elevenlabs_api_key": "fixture", "elevenlabs_voice_id": "el_1"}),
        ("replicate", {"replicate_api_token": "fixture"}),
        ("fal", {"fal_api_key": "fixture"}),
    ]:
        settings = Settings(_env_file=None, tts_provider=name, **extra)
        tool = TTSTool(settings=settings)
        chosen_name, _prov = tool._build_provider("auto", voice=None, model=None, speed=1.0, settings=settings)
        assert chosen_name == name

    # Finding #17: ElevenLabs key alone without VS_ELEVENLABS_VOICE_ID is NOT ready for auto selection;
    # explicit espeak voice and speed must be preserved.
    el_no_voice = Settings(
        _env_file=None, tts_provider="elevenlabs", elevenlabs_api_key="fixture", elevenlabs_voice_id=""
    )
    el_tool = TTSTool(settings=el_no_voice)
    auto_name, _auto_prov = el_tool._build_provider("auto", voice=None, model=None, speed=1.0, settings=el_no_voice)
    assert auto_name != "elevenlabs"

    espeak_name, espeak_prov = el_tool._build_provider(
        "espeak", voice="en-gb", model=None, speed=1.2, settings=el_no_voice
    )
    assert espeak_name == "espeak"
    assert espeak_prov.voice == "en-gb"
    assert espeak_prov.wpm == round(172 * 1.2)

    # Finding #15: Every advertised Fish Audio model has a verified rate in MODEL_PRICING / RenderSpec.
    from video_studio.provider_materialize import ProviderRef, estimate_provider_cost_usd
    from video_studio.providers.fish_audio_tts import MODELS as FISH_MODELS

    fish_cfg = Settings(_env_file=None, fish_api_key="fish-key")
    for fish_model in sorted(FISH_MODELS):
        est = estimate_provider_cost_usd(
            "tts",
            ProviderRef(kind="tts", name="fish_audio", model=fish_model, prompt="Project speech."),
            fish_cfg,
        )
        assert est is not None, f"Fish Audio model {fish_model!r} missing pricing"
        if fish_model.endswith("-free"):
            assert est == 0.0
        else:
            assert est > 0.0

    # Director path with OpenAI must resolve "nova", never Kokoro's "af_heart".
    oa_settings = Settings(_env_file=None, tts_provider="openai", openai_api_key="fixture")
    resolved_voice = voices.template_voice(oa_settings, None)
    assert resolved_voice == "nova"
    tts = _tts_factory(oa_settings)(resolved_voice, 1.0)
    tts._check_request("Narration line")  # must not raise

    # TTSTool.run reports provider_license separately from tool license (Finding #22).
    wav_bytes = _make_wav(tmp_path / "oa.wav").read_bytes()

    def oa_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=wav_bytes)

    with httpx.Client(transport=httpx.MockTransport(oa_handler)) as http:
        tool = TTSTool(settings=oa_settings, http_client=http)
        out = tool.run({}, {"text": "Hello OpenAI", "provider": "auto"}, tmp_path / "tts_out")
    assert out.data["provider"] == "openai"
    assert out.data["license"] == tool.license
    assert "OpenAI" in out.data["provider_license"]


# ---------------------------------------------------------------------------
# Finding #16: Replicate Whisper auto refusal, budget cap, and unsupported options
# ---------------------------------------------------------------------------


def test_f16_transcribe_replicate_auto_refusal_options_and_budget(tmp_path: Path, monkeypatch):
    wav = _make_wav(tmp_path / "speech.wav", duration_s=2.0)
    monkeypatch.setattr("video_studio.tools.audio_ai.asr_available", lambda: False)

    rep_only = Settings(_env_file=None, replicate_api_token="rep-tok", deepgram_api_key="")
    tool_auto = TranscribeTool(settings=rep_only)

    # 1. Auto must NOT silently upload audio to paid Replicate when local ASR is absent.
    with pytest.raises(ProviderError, match="explicitly request backend='replicate'"):
        tool_auto.run({"audio": wav}, {"backend": "auto"}, tmp_path / "out_auto")

    # 2. Unsupported options (diarize, initial_prompt) must be rejected on replicate backend.
    with pytest.raises(ToolInputError) as exc_diarize:
        tool_auto.run({"audio": wav}, {"backend": "replicate", "diarize": True}, tmp_path / "out_d")
    assert any(e["path"] == "params.diarize" for e in exc_diarize.value.errors)

    with pytest.raises(ToolInputError) as exc_prompt:
        tool_auto.run({"audio": wav}, {"backend": "replicate", "initial_prompt": "context"}, tmp_path / "out_p")
    assert any(e["path"] == "params.initial_prompt" for e in exc_prompt.value.errors)

    # 3. Budget cap must deny BEFORE any HTTP request is submitted to Replicate.
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "id": "pred_w1",
                "status": "succeeded",
                "output": {"chunks": [{"text": "hello", "timestamp": [0.0, 0.5]}]},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        tight_budget = CostBudget(max_usd=0.00001, provider="replicate", model="whisper")
        tool_denied = TranscribeTool(settings=rep_only, http_client=http, budget=tight_budget)
        with pytest.raises(ProviderError, match="budget cap exceeded"):
            tool_denied.run({"audio": wav}, {"backend": "replicate"}, tmp_path / "out_cap")
        assert calls == []

        # Finding #6: A higher client max_cost_usd MUST NOT override a lower server replicate_max_usd_per_job cap.
        tight_server_cfg = Settings(
            _env_file=None,
            replicate_api_token="rep-tok",
            replicate_max_usd_per_job=0.0001,
        )
        tool_server_cap = TranscribeTool(settings=tight_server_cfg, http_client=http)
        with pytest.raises(ProviderError, match="budget cap exceeded"):
            tool_server_cap.run({"audio": wav}, {"backend": "replicate", "max_cost_usd": 0.01}, tmp_path / "out_srvcap")
        assert calls == []

        # Finding #6: An unrecognized or unpinned model version must be denied BEFORE any HTTP transfer.
        tool_bad_model = TranscribeTool(settings=rep_only, http_client=http)
        with pytest.raises(ProviderError, match="unapproved or unpinned model"):
            tool_bad_model.run(
                {"audio": wav},
                {"backend": "replicate", "model": "vaibhavs10/incredibly-fast-whisper:deadbeef"},
                tmp_path / "out_bad_model",
            )
        assert calls == []

        # 4. Within budget: reserves, sends request with verified active pin & OpenAPI schema fields, settles.
        ok_budget = CostBudget(max_usd=0.50, provider="replicate", model="whisper")
        tool_ok = TranscribeTool(settings=rep_only, http_client=http, budget=ok_budget)
        out = tool_ok.run({"audio": wav}, {"backend": "replicate", "language": "en"}, tmp_path / "out_ok")
        assert len(calls) == 1
        sent_body = json.loads(calls[0].content)
        assert sent_body["version"] == "c6433aab18b7318bbae316495f1a097fc067deef7d59dc2f33e45077ae5956c7"
        assert sent_body["input"]["language"] == "english"
        assert sent_body["input"]["timestamp"] == "word"
        assert "transcript_output_format" not in sent_body["input"]
        assert ok_budget.spent_usd > 0
        assert out.data["backend"] == "replicate"
        assert "Replicate" in out.data["provider_license"]
        assert out.data["license"] == tool_ok.license


def test_p0_cross_tenant_private_elevenlabs_voice_cannot_be_listed_or_used(client, make_tenant, monkeypatch, tmp_path):
    """P0 regression (Finding #1): tenant B can neither list nor use tenant A's private ElevenLabs voice."""
    from video_studio.provider_materialize import ProviderRef, materialize_provider_clip
    from video_studio.providers.elevenlabs_tts import list_elevenlabs_voices
    from video_studio.render import RenderError

    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    cfg = Settings(
        _env_file=None,
        tts_provider="elevenlabs",
        elevenlabs_api_key="fixture-key",
        elevenlabs_voice_id="el_operator_shared",
    )
    monkeypatch.setattr("video_studio.api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.channel_api.get_settings", lambda: cfg)

    # 1. list_elevenlabs_voices excludes cloned/private categories by default.
    def el_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/voices":
            return httpx.Response(
                200,
                json={
                    "voices": [
                        {"voice_id": "el_premade_1", "name": "Rachel", "category": "premade"},
                        {"voice_id": "tenant_a_clone", "name": "Tenant A Private", "category": "cloned"},
                        {"voice_id": "tenant_a_gen", "name": "Tenant A Gen", "category": "generated"},
                    ]
                },
            )
        raise AssertionError(f"unexpected HTTP call to {request.url}")

    with httpx.Client(transport=httpx.MockTransport(el_handler)) as http:
        listed_default = list_elevenlabs_voices("fixture-key", client=http)
        assert [v["voice_id"] for v in listed_default] == ["el_premade_1"]

    # 2. Neither tenant A nor tenant B sees remote ElevenLabs account voices in GET /v1/voices.
    _, tenant_a = make_tenant("tenant-a")
    _, tenant_b = make_tenant("tenant-b")
    for hdrs in (tenant_a, tenant_b):
        resp = client.get("/v1/voices", headers=hdrs)
        assert resp.status_code == 200
        assert not any(v.get("provider") == "elevenlabs" for v in resp.json())
        assert not any("tenant_a_clone" in str(v.get("id", "")) for v in resp.json())

    # 3. Jobs reject raw unowned elevenlabs:<id>; operator default (or omitted voice) is allowed.
    bad_job = client.post(
        "/v1/jobs",
        headers=tenant_b,
        json={"topic": "How plants grow", "voice": "elevenlabs:tenant_a_clone"},
    )
    assert bad_job.status_code == 422
    ok_default_job = client.post(
        "/v1/jobs",
        headers=tenant_b,
        json={"topic": "How plants grow", "voice": "elevenlabs:el_operator_shared"},
    )
    assert ok_default_job.status_code == 202

    # 4. Channels reject raw unowned elevenlabs:<id> on both POST and PATCH, and reject another tenant's custom:<uuid>.
    designed = client.post(
        "/v1/voice-studio/voices/design",
        json={"name": "Owner Private Voice", "description": "Warm calm narrator voice"},
        headers=tenant_a,
    )
    assert designed.status_code == 201
    tenant_a_custom = f"custom:{designed.json()['id']}"

    assert (
        client.post(
            "/v1/channels",
            headers=tenant_b,
            json={"name": "Bad Chan", "slug": "bad-el-chan", "config": {"voice": "elevenlabs:tenant_a_clone"}},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/channels",
            headers=tenant_b,
            json={"name": "Cross Custom", "slug": "cross-custom", "config": {"voice": tenant_a_custom}},
        ).status_code
        == 404
    )
    chan_b = client.post(
        "/v1/channels",
        headers=tenant_b,
        json={"name": "Valid Chan", "slug": "valid-b-chan", "config": {}},
    )
    assert chan_b.status_code == 201
    chan_b_id = chan_b.json()["id"]
    assert (
        client.patch(
            f"/v1/channels/{chan_b_id}",
            headers=tenant_b,
            json={"config": {"voice": "elevenlabs:tenant_a_clone"}},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/v1/channels/{chan_b_id}",
            headers=tenant_b,
            json={"config": {"voice": tenant_a_custom}},
        ).status_code
        == 404
    )

    # 5. TTSTool refuses arbitrary elevenlabs voice IDs before any HTTP transfer.
    http_calls: list[httpx.Request] = []

    def fail_transport(request: httpx.Request) -> httpx.Response:
        http_calls.append(request)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(fail_transport)) as http:
        tool = TTSTool(settings=cfg, http_client=http)
        with pytest.raises(ProviderError, match="raw ElevenLabs voice IDs are not permitted"):
            tool.run(
                {},
                {"text": "Hello", "provider": "elevenlabs", "voice": "elevenlabs:tenant_a_clone"},
                tmp_path / "tts_denied",
            )
    assert http_calls == []

    # 6. RenderSpec materialization refuses arbitrary elevenlabs voice IDs before budget or network.
    ref = ProviderRef(kind="tts", name="elevenlabs", prompt="Hello", voice="elevenlabs:tenant_a_clone")
    with pytest.raises(RenderError, match="raw ElevenLabs voice IDs are not permitted"):
        materialize_provider_clip(
            ref,
            clip_kind="audio",
            dest_dir=tmp_path / "mat_denied",
            dest_stem="narration",
            width=1080,
            height=1920,
            duration_ms=1000,
            settings=cfg,
            budget=CostBudget(max_usd=1.0),
            cache_dir=tmp_path / "cache",
        )


def test_r3_f7_openai_model_specific_voice_catalog_roundtrip(client, make_tenant, monkeypatch, tmp_path: Path):
    """Round 3 Finding #7: one model-specific OpenAI catalog drives listing, job/channel validation, and synthesis."""
    from video_studio.config import get_settings
    from video_studio.providers.openai_tts import CLASSIC_TTS_VOICES, GPT4O_MINI_TTS_VOICES, OpenAITTS

    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    wav_bytes = _make_wav(tmp_path / "oa.wav").read_bytes()

    for model_name, expected_voices, disallowed in (
        ("tts-1-hd", CLASSIC_TTS_VOICES, ("ballad", "verse")),
        ("gpt-4o-mini-tts", GPT4O_MINI_TTS_VOICES, ()),
    ):
        cfg = get_settings().model_copy(
            update={"tts_provider": "openai", "openai_api_key": "fixture", "openai_tts_model": model_name}
        )
        monkeypatch.setattr("video_studio.api.get_settings", lambda c=cfg: c)
        monkeypatch.setattr("video_studio.channel_api.get_settings", lambda c=cfg: c)

        _, list_hdr = make_tenant(f"oa-{model_name}-list")
        listed = [v["id"] for v in client.get("/v1/voices", headers=list_hdr).json() if v.get("provider") == "openai"]
        assert listed == [f"openai:{v}" for v in expected_voices]

        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=wav_bytes))) as http:
            hdr = list_hdr
            for i, vid in enumerate(listed):
                if i > 0 and i % 6 == 0:
                    _, hdr = make_tenant(f"oa-{model_name}-{i}")
                jr = client.post("/v1/jobs", headers=hdr, json={"topic": f"Garden care {model_name} {i}", "voice": vid})
                cr = client.post(
                    "/v1/channels",
                    headers=hdr,
                    json={"name": f"Proj {model_name} {i}", "slug": f"proj-{model_name}-{i}", "config": {"voice": vid}},
                )
                assert jr.status_code == 202, f"{model_name} {vid}: {jr.text}"
                assert cr.status_code == 201, f"{model_name} {vid}: {cr.text}"
                out = OpenAITTS("fixture", voice=vid, model=model_name, client=http).synthesize(
                    "Test", tmp_path / f"{model_name}_{i}.wav"
                )
                assert out.is_file()

            _, bad_hdr = make_tenant(f"oa-{model_name}-bad")
            for bad in disallowed:
                bad_id = f"openai:{bad}"
                assert bad_id not in listed
                assert (
                    client.post(
                        "/v1/jobs", headers=bad_hdr, json={"topic": "Garden care bad", "voice": bad_id}
                    ).status_code
                    == 422
                )
                assert (
                    client.post(
                        "/v1/channels",
                        headers=bad_hdr,
                        json={"name": f"Bad {bad}", "slug": f"bad-{model_name}-{bad}", "config": {"voice": bad_id}},
                    ).status_code
                    == 422
                )
                with pytest.raises(ProviderError, match="unsupported voice"):
                    OpenAITTS("fixture", voice=bad_id, model=model_name, client=http).synthesize(
                        "Test", tmp_path / f"bad_{bad}.wav"
                    )


def test_r3_f8_replicate_whisper_compute_time_billing_cap_refusal_and_reconciliation(tmp_path: Path):
    """Round 3 Finding #8: Replicate Whisper reserves enforceable L40S compute upper bound ($0.000975/s),
    refuses unenforceable low caps before HTTP, keeps prediction ID, and reconciles `metrics.predict_time`."""
    wav = _make_wav(tmp_path / "two.wav", duration_s=2.0)

    # 1. Cap $0.002 cannot cover L40S compute upper bound ($0.0312 for 32s) -> refused with ZERO HTTP calls.
    calls: list[str] = []

    def handler_measured(req: httpx.Request) -> httpx.Response:
        calls.append("POST")
        return httpx.Response(
            200,
            json={
                "id": "prediction-1",
                "status": "succeeded",
                "metrics": {"predict_time": 6.0},
                "output": {"chunks": [{"text": "Hello", "timestamp": [0, 1]}]},
            },
        )

    tight_cfg = Settings(_env_file=None, replicate_api_token="fixture", replicate_max_usd_per_job=0.002)
    tight_budget = CostBudget(max_usd=0.002, provider="replicate", model="whisper")
    with httpx.Client(transport=httpx.MockTransport(handler_measured)) as http:
        with pytest.raises(ProviderError, match="budget cap exceeded"):
            TranscribeTool(settings=tight_cfg, http_client=http, budget=tight_budget).run(
                {"audio": wav}, {"backend": "replicate"}, tmp_path / "tight_out"
            )
    assert calls == []

    # 2. Sufficient cap ($0.10): reserves upper bound, reconciles 6.0s compute -> $0.00585, preserves prediction-1.
    ok_cfg = Settings(_env_file=None, replicate_api_token="fixture", replicate_max_usd_per_job=0.10)
    ok_budget = CostBudget(max_usd=0.10, provider="replicate", model="whisper")
    with httpx.Client(transport=httpx.MockTransport(handler_measured)) as http:
        out = TranscribeTool(settings=ok_cfg, http_client=http, budget=ok_budget).run(
            {"audio": wav}, {"backend": "replicate"}, tmp_path / "ok_out"
        )
    assert calls == ["POST"]
    assert out.data["cost_estimate"]["unit"] == "compute_second"
    assert out.data["cost_estimate"]["unit_price_usd"] == pytest.approx(0.000975)
    assert out.data["cost_estimate"]["actual_usd"] == pytest.approx(0.00585)
    assert out.data["cost_estimate"]["provider_request_id"] == "prediction-1"
    assert ok_budget.confirmed_spent_usd == pytest.approx(0.00585)
    assert ok_budget.spent_usd == pytest.approx(0.00585)
    entries = list(ok_budget._mem_entries.values())
    assert len(entries) == 1
    assert entries[0].state == "settled"
    assert entries[0].provider_request_id == "prediction-1"

    # 3. Missing metrics.predict_time -> never settle audio-length guess; hold upper bound as uncertain with ID.
    def handler_unmeasured(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "prediction-2",
                "status": "succeeded",
                "output": {"chunks": [{"text": "Hello", "timestamp": [0, 1]}]},
            },
        )

    unc_budget = CostBudget(max_usd=0.10, provider="replicate", model="whisper")
    with httpx.Client(transport=httpx.MockTransport(handler_unmeasured)) as http:
        out_unc = TranscribeTool(settings=ok_cfg, http_client=http, budget=unc_budget).run(
            {"audio": wav}, {"backend": "replicate"}, tmp_path / "unc_out"
        )
    assert out_unc.data["cost_estimate"]["actual_usd"] is None
    assert out_unc.data["cost_estimate"]["provider_request_id"] == "prediction-2"
    assert unc_budget.confirmed_spent_usd == 0.0
    assert unc_budget.reserved_usd == pytest.approx(32.0 * 0.000975)
    unc_entries = list(unc_budget._mem_entries.values())
    assert unc_entries[0].state == "uncertain"
    assert unc_entries[0].actual_micros is None
    assert unc_entries[0].provider_request_id == "prediction-2"


def test_r3_f11_elevenlabs_speed_bounds_validated_before_queueing_and_transport(
    client, make_tenant, monkeypatch, tmp_path: Path
):
    """Round 3 Finding #11: ElevenLabs accepts [0.7, 1.2] and refuses out-of-range speed locally before HTTP."""
    from video_studio.config import get_settings
    from video_studio.providers.elevenlabs_tts import ElevenLabsTTS

    sent_speeds: list[float] = []

    def el_handler(req: httpx.Request) -> httpx.Response:
        sent_speeds.append(json.loads(req.content)["voice_settings"]["speed"])
        return httpx.Response(200, content=b"\x10\x00" * 2400)

    # 1. Direct ElevenLabsTTS boundaries: 0.7 and 1.2 pass; 0.69, 1.21, 1.3 raise before transport.
    with httpx.Client(transport=httpx.MockTransport(el_handler)) as http:
        for ok_speed in (0.7, 1.2):
            out = ElevenLabsTTS("fixture", voice_id="narrator", speed=ok_speed, client=http).synthesize(
                "Test", tmp_path / f"ok_{ok_speed}.wav"
            )
            assert out.is_file()
        for bad_speed in (0.69, 1.21, 1.3):
            with pytest.raises(ProviderError, match="between 0.7 and 1.2"):
                ElevenLabsTTS("fixture", voice_id="narrator", speed=bad_speed, client=http).synthesize(
                    "Test", tmp_path / f"bad_{bad_speed}.wav"
                )
    assert sent_speeds == [0.7, 1.2]

    # 2. API jobs, channels, and TTSTool reject speed=1.3 locally (422 / ToolInputError) and accept 0.7 / 1.2.
    cfg = get_settings().model_copy(
        update={
            "tts_provider": "elevenlabs",
            "elevenlabs_api_key": "fixture",
            "elevenlabs_voice_id": "el_shared",
        }
    )
    monkeypatch.setattr("video_studio.api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.channel_api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    _, hdr = make_tenant()

    assert client.post("/v1/jobs", headers=hdr, json={"topic": "Speed ok low", "speed": 0.7}).status_code == 202
    assert client.post("/v1/jobs", headers=hdr, json={"topic": "Speed ok high", "speed": 1.2}).status_code == 202
    assert client.post("/v1/jobs", headers=hdr, json={"topic": "Speed too fast", "speed": 1.3}).status_code == 422

    assert (
        client.post(
            "/v1/channels", headers=hdr, json={"name": "Ch OK", "slug": "ch-el-ok", "config": {"speed": 1.2}}
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/v1/channels", headers=hdr, json={"name": "Ch Fast", "slug": "ch-el-fast", "config": {"speed": 1.3}}
        ).status_code
        == 422
    )

    with httpx.Client(transport=httpx.MockTransport(el_handler)) as http:
        tool = TTSTool(settings=cfg, http_client=http)
        with pytest.raises(ToolInputError):
            tool.run({}, {"text": "Hello", "provider": "elevenlabs", "speed": 1.3}, tmp_path / "tool_fast")
        with pytest.raises(ToolInputError):
            tool.run({}, {"text": "Hello", "provider": "auto", "speed": 1.3}, tmp_path / "tool_auto_fast")
    assert sent_speeds == [0.7, 1.2]
