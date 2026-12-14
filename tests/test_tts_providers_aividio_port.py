"""Offline tests for G58 (Fish Audio), G59 (OpenAI & ElevenLabs TTS), and G60 (fal & Replicate TTS)."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path

import httpx
import pytest

from video_studio.config import Settings
from video_studio.pipeline import _tts_factory, build_providers
from video_studio.providers.base import ProviderError
from video_studio.providers.elevenlabs_tts import ElevenLabsTTS, list_elevenlabs_voices
from video_studio.providers.fal import FalClient
from video_studio.providers.fish_audio_tts import (
    MODELS as FISH_MODELS,
)
from video_studio.providers.fish_audio_tts import (
    FishAudioTTS,
    fish_voice_id_of,
    list_licensed_voices,
    resolve_fish_voice,
)
from video_studio.providers.hosted_tts import (
    FalTTS,
    ReplicateTTS,
    resolve_legacy_tts_preset,
)
from video_studio.providers.openai_tts import CLASSIC_TTS_VOICES, OpenAITTS
from video_studio.providers.replicate import ReplicateClient
from video_studio.tools.audio_ai import TTSTool


def _wav_bytes(frames: int = 240, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * frames)
    return buf.getvalue()


def _pcm_bytes(frames: int = 240) -> bytes:
    return b"\x02\x00" * frames


def _consent() -> dict[str, object]:
    return {
        "who": "Jane Creator",
        "when": "2026-12-14T00:00:00Z",
        "scope": "channel narration synthesis",
        "confirmed": True,
    }


# ---------------------------------------------------------------------------
# G58: Fish Audio s3-pro, licensed discovery, channel fallback
# ---------------------------------------------------------------------------


def test_g58_fish_audio_supports_s3_pro_models_and_channel_prefix(tmp_path: Path):
    assert "s3-pro" in FISH_MODELS
    assert "s3-pro-free" in FISH_MODELS
    assert fish_voice_id_of("fish:ref-123") == "ref-123"
    assert resolve_fish_voice("fish:chan-ref", "server-ref") == "chan-ref"
    assert resolve_fish_voice(None, "server-ref") == "server-ref"
    assert resolve_fish_voice("", "") is None

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=_wav_bytes())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tts = FishAudioTTS("fish-key", voice="fish:ref-abc", model="s3-pro-free", speed=1.1, client=client)
        out = tts.synthesize("Narrate this.", tmp_path / "out.wav")

    assert out.is_file()
    assert seen[0].headers["model"] == "s3-pro-free"
    assert json.loads(seen[0].content)["reference_id"] == "ref-abc"


def test_g58_fish_audio_lists_licensed_voices_and_filters_invalid():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/model"
        assert dict(request.url.params) == {"licensed": "true", "page_size": "25"}
        assert request.headers["authorization"] == "Bearer fish-key"
        return httpx.Response(
            200,
            json={
                "items": [
                    {"_id": "v1", "title": "Studio Narrator"},
                    {"_id": "", "title": "Empty ID"},
                    {"title": "Missing ID"},
                    {"_id": "v2", "title": "Calm Explainer"},
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        voices = list_licensed_voices("fish-key", page_size=25, client=client)
        via_instance = FishAudioTTS("fish-key", client=client).list_voices(page_size=25)

    expected = [
        {"voice_id": "v1", "name": "Studio Narrator", "provider": "fish_audio", "licensed": True},
        {"voice_id": "v2", "name": "Calm Explainer", "provider": "fish_audio", "licensed": True},
    ]
    assert voices == expected
    assert via_instance == expected


def test_g58_fish_audio_voice_listing_errors():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503, text="busy"))) as client:
        with pytest.raises(ProviderError, match="HTTP 503") as exc:
            list_licensed_voices("fish-key", client=client)
        assert exc.value.retryable is True

    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"bad": 1}))) as client:
        with pytest.raises(ProviderError, match="invalid voice list"):
            list_licensed_voices("fish-key", client=client)


# ---------------------------------------------------------------------------
# G59: Direct OpenAI and ElevenLabs narration + voice listing
# ---------------------------------------------------------------------------


def test_g59_openai_tts_synthesizes_wav_and_lists_voices(tmp_path: Path):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="rate limit")
        return httpx.Response(200, content=_wav_bytes())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tts = OpenAITTS("oa-key", voice="openai:onyx", model="tts-1-hd", speed=1.05, client=client)
        out = tts.synthesize("Direct OpenAI narration.", tmp_path / "openai.wav")
        voices = tts.list_voices()

    assert len(calls) == 2
    assert str(calls[0].url) == "https://api.openai.com/v1/audio/speech"
    assert calls[0].headers["authorization"] == "Bearer oa-key"
    assert json.loads(calls[0].content) == {
        "model": "tts-1-hd",
        "voice": "onyx",
        "input": "Direct OpenAI narration.",
        "speed": 1.05,
        "response_format": "wav",
    }
    assert out.is_file()
    assert {v["voice_id"] for v in voices} == set(CLASSIC_TTS_VOICES)


def test_g59_openai_tts_validation(tmp_path: Path):
    with pytest.raises(ProviderError, match="unsupported voice"):
        OpenAITTS("oa-key", voice="not-a-voice").synthesize("hi", tmp_path / "x.wav")
    with pytest.raises(ProviderError, match="VS_OPENAI_API_KEY"):
        OpenAITTS("").synthesize("hi", tmp_path / "x.wav")


def test_g59_elevenlabs_tts_synthesizes_pcm_to_wav_and_lists_voices(tmp_path: Path):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/voices":
            return httpx.Response(
                200,
                json={
                    "voices": [
                        {
                            "voice_id": "el_abc123",
                            "name": "Rachel",
                            "category": "premade",
                            "labels": {"accent": "american"},
                            "preview_url": "https://cdn.example/rachel.mp3",
                        }
                    ]
                },
            )
        assert request.url.path == "/v1/text-to-speech/el_abc123"
        assert dict(request.url.params) == {"output_format": "pcm_24000"}
        assert request.headers["xi-api-key"] == "el-key"
        return httpx.Response(200, content=_pcm_bytes(480))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tts = ElevenLabsTTS(
            "el-key",
            voice_id="elevenlabs:el_abc123",
            stability=0.6,
            similarity_boost=0.8,
            speed=0.95,
            client=client,
        )
        out = tts.synthesize("Hello from ElevenLabs.", tmp_path / "el.wav")
        voices = list_elevenlabs_voices("el-key", client=client)

    assert out.is_file()
    with wave.open(str(out), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()) == (1, 2, 24000, 480)
    assert voices == [
        {
            "voice_id": "el_abc123",
            "name": "Rachel",
            "category": "premade",
            "labels": {"accent": "american"},
            "preview_url": "https://cdn.example/rachel.mp3",
            "provider": "elevenlabs",
        }
    ]
    payload = json.loads(seen[0].content)
    assert payload["voice_settings"]["stability"] == 0.6
    assert payload["voice_settings"]["similarity_boost"] == 0.8


def test_g59_pipeline_and_tts_tool_wire_openai_and_elevenlabs(tmp_path: Path):
    oa_settings = Settings(_env_file=None, tts_provider="openai", openai_api_key="oa-key", openai_tts_voice="alloy")
    assert isinstance(build_providers(oa_settings).tts, OpenAITTS)
    assert isinstance(_tts_factory(oa_settings)("nova", 1.1), OpenAITTS)

    el_settings = Settings(
        _env_file=None,
        tts_provider="elevenlabs",
        elevenlabs_api_key="el-key",
        elevenlabs_voice_id="el_voice_1",
    )
    assert isinstance(build_providers(el_settings).tts, ElevenLabsTTS)

    def handle_oa(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_wav_bytes())

    with httpx.Client(transport=httpx.MockTransport(handle_oa)) as client:
        tool = TTSTool(settings=oa_settings, http_client=client)
        res = tool.run({}, {"text": "Tool test.", "provider": "openai", "voice": "nova"}, tmp_path / "tool_out")
    assert res.data["provider"] == "openai"
    assert res.files[0].is_file()


# ---------------------------------------------------------------------------
# G60: fal.ai and Replicate TTS + commercial model rights + reference speech
# ---------------------------------------------------------------------------


def test_g60_legacy_non_commercial_presets_blocked_and_mapped():
    with pytest.raises(ProviderError, match="CC-BY-NC"):
        resolve_legacy_tts_preset("f5-tts", provider="fal")
    with pytest.raises(ProviderError, match="CPML"):
        resolve_legacy_tts_preset("xtts-v2", provider="replicate")

    fal_replacement = resolve_legacy_tts_preset("f5-tts", provider="fal", allow_replacement=True)
    assert fal_replacement.key == "chatterbox"
    assert fal_replacement.commercial_use is True

    rep_replacement = resolve_legacy_tts_preset("xtts-v2", provider="replicate", allow_replacement=True)
    assert rep_replacement.key == "chatterbox"
    assert rep_replacement.commercial_use is True

    parler = resolve_legacy_tts_preset("parler-tts", provider="replicate")
    assert parler.license == "Apache-2.0"


def test_g60_fal_tts_synthesize_and_consented_clone_and_speak(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    audio_url = "https://cdn.fal.media/out.wav"
    wav = _wav_bytes(300)
    submitted: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.startswith("https://queue.fal.run/"):
            submitted.append((url, json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "request_id": "req-1",
                    "status_url": "https://queue.fal.run/status/req-1",
                    "response_url": "https://queue.fal.run/resp/req-1",
                },
            )
        if url == "https://queue.fal.run/status/req-1":
            return httpx.Response(200, json={"status": "COMPLETED"})
        if url == "https://queue.fal.run/resp/req-1":
            return httpx.Response(200, json={"audio_url": {"url": audio_url}})
        if url == audio_url:
            return httpx.Response(200, content=wav)
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    ref = tmp_path / "ref.wav"
    ref.write_bytes(wav)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        fal_client = FalClient("fal-key", client=http, poll_interval_s=0.0)
        tts = FalTTS("fal-key", model="kokoro", voice="af_heart", client=fal_client)
        out1 = tts.synthesize("Hello from fal.", tmp_path / "fal.wav")
        assert out1.is_file()

        with pytest.raises(ProviderError, match="consent_attestation"):
            tts.clone_and_speak("Cloned speech.", ref, tmp_path / "clone.wav", consent_attestation=None)

        out2 = tts.clone_and_speak("Cloned speech.", ref, tmp_path / "clone.wav", consent_attestation=_consent())
        assert out2.is_file()

    assert submitted[0][0].endswith("/fal-ai/kokoro/american-english")
    assert submitted[1][0].endswith("/fal-ai/chatterbox/text-to-speech")
    assert submitted[1][1]["audio_url"].startswith("data:audio/wav;base64,")


def test_g60_replicate_tts_synthesize_and_consented_clone_and_speak(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    audio_url = "https://replicate.delivery/out.wav"
    wav = _wav_bytes(300)
    posts: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST":
            posts.append((url, json.loads(request.content)))
            return httpx.Response(201, json={"id": "pred-1", "status": "succeeded", "output": audio_url})
        if url == audio_url:
            return httpx.Response(200, content=wav)
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    ref = tmp_path / "ref.wav"
    ref.write_bytes(wav)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        rep_client = ReplicateClient("rep-token", client=http, poll_interval_s=0.0)
        tts = ReplicateTTS("rep-token", model="parler-tts", voice="Warm documentary voice", client=rep_client)
        out1 = tts.synthesize("Parler narration.", tmp_path / "parler.wav")
        out2 = tts.clone_and_speak(
            "Reference narration.", ref, tmp_path / "rep_clone.wav", consent_attestation=_consent()
        )

    assert out1.is_file()
    assert out2.is_file()
    assert posts[0][1]["input"]["description"] == "Warm documentary voice"
    assert posts[1][0].endswith("/models/resemble-ai/chatterbox/predictions")
    assert posts[1][1]["input"]["audio_prompt"].startswith("data:audio/wav;base64,")


def test_r3_f6_all_hosted_tts_catalog_presets_resolve_identically_in_jobs_and_renderspec(tmp_path: Path, monkeypatch):
    """Round 3 Finding #6: every fal and Replicate TTS catalog preset resolves identically across
    jobs (`build_tts_provider`) and RenderSpec (`estimate_provider_cost_usd` + `materialize_provider_clip`)."""
    from video_studio.config import Settings
    from video_studio.pipeline import build_tts_provider
    from video_studio.provider_materialize import estimate_provider_cost_usd, materialize_provider_clip
    from video_studio.providers.budget import CostBudget, estimate_model_cost
    from video_studio.providers.hosted_tts import FAL_TTS_MODELS, REPLICATE_TTS_MODELS
    from video_studio.render_spec import ProviderRef

    cfg = Settings(_env_file=None, fal_api_key="fixture", replicate_api_token="fixture")
    wav_bytes = _wav_bytes()
    dispatches: list[tuple[str, str | None, dict]] = []

    def fake_synth(self, text: str, out_path: Path) -> Path:
        dispatches.append((self.spec.key, self.voice, self._build_payload(text)))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(wav_bytes)
        return out_path

    monkeypatch.setattr(FalTTS, "synthesize", fake_synth)
    monkeypatch.setattr(ReplicateTTS, "synthesize", fake_synth)

    prompt = "Project"
    all_presets = [
        *[("fal", f"fal:{k}", k) for k in sorted(FAL_TTS_MODELS)],
        *[("replicate", f"replicate:{k}", k) for k in sorted(REPLICATE_TTS_MODELS)],
    ]
    for idx, (provider, voice_id, expected_key) in enumerate(all_presets):
        _, job_prov = build_tts_provider(cfg, provider=provider, voice=voice_id)
        assert job_prov.spec.key == expected_key
        assert job_prov.voice is None

        ref = ProviderRef(kind="tts", name=provider, voice=voice_id, prompt=prompt)
        expected_usd = estimate_model_cost(
            provider, expected_key, quantity=float(len(prompt)), expected_unit="character"
        ).estimated_usd
        est_usd = estimate_provider_cost_usd("tts", ref, cfg)
        assert est_usd == pytest.approx(expected_usd)

        budget = CostBudget(max_usd=1.0)
        mat = materialize_provider_clip(
            ref,
            clip_kind="audio",
            dest_dir=tmp_path / f"out_{idx}",
            dest_stem=f"{provider}_{expected_key}",
            width=1080,
            height=1920,
            duration_ms=3000,
            settings=cfg,
            budget=budget,
            cache_dir=tmp_path / "cache",
        )
        assert dispatches[-1][0] == expected_key
        assert dispatches[-1][1] is None
        assert dispatches[-1][2] == job_prov._build_payload(prompt)
        assert mat.provenance.model == expected_key
        assert mat.estimated_cost_usd == pytest.approx(expected_usd)


def test_r3_f10_fal_minimax_nests_voice_id_and_speed_under_voice_setting(tmp_path: Path):
    """Round 3 Finding #10: fal MiniMax speech-02-turbo nests `voice_id` and `speed` inside `voice_setting`."""
    wav = _wav_bytes()
    submitted_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            submitted_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "request_id": "fal-mm-req-1",
                    "status_url": "https://queue.fal.run/fal-ai/minimax/requests/fal-mm-req-1/status",
                    "response_url": "https://queue.fal.run/fal-ai/minimax/requests/fal-mm-req-1",
                },
            )
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if request.url.host == "queue.fal.run":
            return httpx.Response(200, json={"audio": {"url": "https://fal.media/files/mm.wav"}})
        if request.url.host == "fal.media":
            return httpx.Response(200, content=wav)
        raise AssertionError(f"Unexpected {request.method} {request.url}")

    obj = FalTTS("fixture", model="minimax-speech", voice="Wise_Woman", speed=1.25)
    assert obj._build_payload("Project") == {
        "text": "Project",
        "voice_setting": {"voice_id": "Wise_Woman", "speed": 1.25},
    }
    assert "voice_id" not in obj._build_payload("Project")
    assert "speed" not in obj._build_payload("Project")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        fal_client = FalClient("fixture", client=http, poll_interval_s=0.0)
        tts = FalTTS("fixture", model="minimax-speech", voice="Wise_Woman", speed=1.25, client=fal_client)
        out = tts.synthesize("Project", tmp_path / "mm.wav")

    assert out.is_file()
    assert tts.last_request_id == "fal-mm-req-1"
    assert submitted_bodies == [
        {"text": "Project", "voice_setting": {"voice_id": "Wise_Woman", "speed": 1.25}},
    ]


def test_r3_f9_renderspec_separates_estimated_commitments_from_confirmed_spend_and_preserves_request_ids(
    tmp_path: Path, monkeypatch
):
    """Round 3 Finding #9: RenderSpec never settles unconfirmed estimates as actual spend; it keeps
    them visible as `uncertain` commitments with `actual_micros=None` and preserves provider request IDs."""
    from unittest.mock import patch

    from video_studio.config import Settings
    from video_studio.provider_materialize import materialize_provider_clip
    from video_studio.providers.budget import CostBudget
    from video_studio.providers.fish_audio_tts import FishAudioTTS
    from video_studio.render_spec import ProviderRef

    cfg = Settings(_env_file=None, openai_api_key="fixture", fish_api_key="fixture")
    wav_bytes = _wav_bytes()

    def fake_openai_synth(self, text: str, out_path: Path) -> Path:
        self.last_request_id = "req_openai_abc123"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(wav_bytes)
        return out_path

    def fake_fish_synth(self, text: str, out_path: Path) -> Path:
        self.last_request_id = "req_fish_free_1"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(wav_bytes)
        return out_path

    monkeypatch.setattr(OpenAITTS, "synthesize", fake_openai_synth)
    monkeypatch.setattr(FishAudioTTS, "synthesize", fake_fish_synth)

    # 1. Paid OpenAI call (7 chars * $0.00003 = $0.00021) with no billing receipt -> NOT settled as actual spend!
    budget = CostBudget(max_usd=1.0)
    ref = ProviderRef(kind="tts", name="openai", voice="openai:nova", prompt="Project")
    with patch.object(budget, "settle", wraps=budget.settle) as settle_spy:
        mat = materialize_provider_clip(
            ref,
            clip_kind="audio",
            dest_dir=tmp_path / "oa",
            dest_stem="openai",
            width=1080,
            height=1920,
            duration_ms=3000,
            settings=cfg,
            budget=budget,
            cache_dir=tmp_path / "cache",
        )
    assert settle_spy.call_count == 0
    assert mat.cost_basis == "estimated"
    assert mat.actual_cost_usd is None
    assert mat.estimated_cost_usd == pytest.approx(0.00021)
    assert mat.provider_request_id == "req_openai_abc123"
    assert budget.confirmed_spent_usd == 0.0
    assert budget.reserved_usd == pytest.approx(0.00021)
    entries = list(budget._mem_entries.values())
    assert len(entries) == 1
    assert entries[0].state == "uncertain"
    assert entries[0].actual_micros is None
    assert entries[0].provider_request_id == "req_openai_abc123"
    assert entries[0].provider_meta["cost_basis"] == "estimated"

    # 2. Free Fish Audio model settles cleanly at $0.00 confirmed.
    free_budget = CostBudget(max_usd=1.0)
    free_ref = ProviderRef(kind="tts", name="fish_audio", model="s2.1-pro-free", prompt="Project")
    mat_free = materialize_provider_clip(
        free_ref,
        clip_kind="audio",
        dest_dir=tmp_path / "fish_free",
        dest_stem="fish",
        width=1080,
        height=1920,
        duration_ms=3000,
        settings=cfg,
        budget=free_budget,
        cache_dir=tmp_path / "cache",
    )
    assert mat_free.cost_basis == "free"
    assert mat_free.actual_cost_usd == 0.0
    assert free_budget.confirmed_spent_usd == 0.0
    assert free_budget.reserved_usd == 0.0
    free_entries = list(free_budget._mem_entries.values())
    assert free_entries[0].state == "settled"
    assert free_entries[0].actual_micros == 0
    assert free_entries[0].provider_request_id == "req_fish_free_1"
