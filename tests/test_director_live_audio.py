"""Comprehensive MockTransport tests for the Agentic Director live audio, music, and fact-check paths.

Covers:
  1. Per-scene narration TTS across all 4 existing provider layers:
     - fal `fal-ai/gemini-tts` (`gemini-2.5-pro-tts`) with dedicated `style_instructions` (never in spoken text)
     - Fish Audio (`video_studio.providers.fish_audio_tts.FishAudioTTS`, stock synthetic voice only)
     - Deepgram Aura (`video_studio.providers.deepgram_tts.DeepgramTTS`, stock Aura voice only)
     - Paid Gemini direct TTS (`gemini:gemini-2.5-pro-tts`, `systemInstruction` separate from spoken text)
     - Double-wrapped WAV unwrapping (Fable step 5) & CostBudget reserve/settle with request IDs
  2. Whisper word-timestamp ASR (`fal-ai/whisper` + local `WhisperAligner` wrapper)
  3. Transcript-vs-script diff triggering bounded rerecord (on skipped words AND leaked style prompt)
  4. Clean CostBudget halts (before call, during bounded rerecord, and music fallback vs strict fal halt)
  5. Act-based live music via `fal-ai/elevenlabs/music` (commercial license) + bundled CC0 fallback +
     unified `audio_qc.mix_master_audio` -> `audio_polish.normalize_loudness` (-14 LUFS) mix path
  6. Live `IndependentFactChecker` using `video_studio.research` (OpenAlex, Crossref, VS-12-005 web page)
     + OpenRouter LLM checker: per-claim verdict + URL + excerpt + pre-narration rewrites + hallucinated URL guard
  7. End-to-end `scripts/director_live_run.py` with `--voice-model` / `--music` flags and full MockTransport,
     plus `video-studio director run --music ...` CLI forwarding and unchanged offline fixture mode.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import math
import socket
import struct
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from video_studio import cli
from video_studio.agentic_director.audio_qc import mix_master_audio, synthesize_deterministic_speech_wav
from video_studio.agentic_director.engine import AgenticDirectorEngine, FakeDirectorBrain
from video_studio.agentic_director.factcheck import IndependentFactChecker
from video_studio.agentic_director.live_audio import (
    BUNDLED_CC0_MUSIC_PATH,
    CC0BundledMusicBedProvider,
    DeepgramDirectorTTSProvider,
    FalElevenLabsMusicProvider,
    FalGeminiTTSProvider,
    FallbackActMusicProvider,
    FalWhisperASRProvider,
    FishAudioDirectorTTSProvider,
    GeminiDirectTTSProvider,
    LocalWhisperASRProvider,
    ensure_clean_pcm_wav,
    resolve_live_music_provider,
    resolve_live_tts_provider,
)
from video_studio.agentic_director.models import (
    BeatItem,
    CostLogEntry,
    DirectorRunSpec,
    StoryboardScene,
)
from video_studio.agentic_director.providers import (
    OfflineFixtureMediaProvider,
    VoicePolicyError,
    VoicePolicyValidator,
)
from video_studio.agentic_director.publish_kit import verify_publish_master
from video_studio.agentic_director.vision_critic import DeterministicVisionCritic
from video_studio.align import Word
from video_studio.client import Client, ClientConfig
from video_studio.config import Settings
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import BudgetCapExceeded, CostBudget
from video_studio.providers.fish_audio_tts import approved_fish_refs

# ---------- Helpers ----------


def _tone_wav_bytes(
    *, duration_s: float = 1.6, sample_rate: int = 24000, channels: int = 1, freq: float = 220.0
) -> bytes:
    n = max(1, int(duration_s * sample_rate))
    frames = bytearray()
    for i in range(n):
        t = i / sample_rate
        env = 0.6 + 0.4 * math.sin(2.0 * math.pi * 3.5 * t)
        val = int(max(-32767, min(32767, int(0.28 * env * math.sin(2.0 * math.pi * freq * t) * 32767))))
        if channels == 2:
            frames.extend(struct.pack("<hh", val, val))
        else:
            frames.extend(struct.pack("<h", val))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


@pytest.mark.parametrize("ref", ["harbor", "private", "house"])
def test_fish_director_speaks_every_approved_reference_with_other_default(tmp_path, ref):
    owner = uuid.uuid4()
    settings = Settings(
        tts_provider="espeak",
        fish_audio_voice="house",
        fish_audio_public_voices={"harbor": "Harbor"},
        fish_audio_tenant_voices={owner: {"private": "Private"}},
    )
    sent = []

    def respond(request):
        sent.append(json.loads(request.content)["reference_id"])
        return httpx.Response(200, content=_tone_wav_bytes(duration_s=0.5))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = FishAudioDirectorTTSProvider(
            "fixture", settings=settings, model="s2-pro", http_client=client, tenant_id=owner
        )
        result = provider.synthesize_scene(
            "Ocean habitats",
            voice_id=f"fish:{ref}",
            style_instructions="",
            out_path=tmp_path / "voice.wav",
            budget=None,
            cost_log=[],
            idempotency_key="fixture",
        )
    assert result.path.is_file() and sent == [ref]


def test_director_voice_policy_keeps_private_fish_references_to_their_tenant():
    owner = uuid.uuid4()
    settings = Settings(fish_audio_tenant_voices={owner: {"private": "Private"}})
    model = "fish_audio:s2-pro"
    VoicePolicyValidator(model, "fish:private", approved_fish_voices=approved_fish_refs(settings, owner))
    with pytest.raises(VoicePolicyError):
        VoicePolicyValidator(model, "fish:private", approved_fish_voices=approved_fish_refs(settings, uuid.uuid4()))


def _double_wrapped_wav_bytes() -> bytes:
    inner = _tone_wav_bytes(duration_s=1.0, sample_rate=24000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(inner)
    return buf.getvalue()


def _words_for_text(text: str, *, total_s: float = 1.6) -> list[dict[str, Any]]:
    tokens = [w.strip(".,!?;:\"'()") for w in text.split() if w.strip(".,!?;:\"'()")]
    step = total_s / max(1, len(tokens))
    return [
        {"text": w, "timestamp": [round(idx * step, 3), round((idx + 0.85) * step, 3)]} for idx, w in enumerate(tokens)
    ]


def _or_response(content: Any, *, req_id: str = "or-live-01", cost: float = 0.01) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content)
    return httpx.Response(
        200,
        json={
            "id": req_id,
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 200, "cost": cost},
        },
    )


def _fake_chromium_capture(
    html_path: Path,
    frames_dir: Path,
    width: int,
    height: int,
    fps: int,
    total_frames: int,
    timeout_s: float,
) -> int:
    del html_path, fps, timeout_s
    frames_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(total_frames):
        img = Image.new("RGB", (width, height), "#0B1120")
        draw = ImageDraw.Draw(img)
        draw.rectangle([(60, height // 2 - 20), (160 + idx * 4, height // 2 + 20)], fill="#F59E0B")
        img.save(frames_dir / f"frame_{idx:06d}.png", format="PNG")
    return total_frames


def _load_live_script():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "director_live_run.py"
    spec = importlib.util.spec_from_file_location("director_live_run", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------- 1. TTS Providers & Style-Prompt Isolation & Double-Wrapped WAV ----------


def test_fal_gemini_tts_keeps_style_instructions_out_of_spoken_prompt_and_unwraps_double_wav(tmp_path: Path):
    seen_bodies: list[dict[str, Any]] = []
    double_wav_b64 = base64.b64encode(_double_wrapped_wav_bytes()).decode("ascii")

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/fal-ai/gemini-tts"
        assert req.headers["authorization"] == "Key fal-test-key"
        body = json.loads(req.content)
        seen_bodies.append(body)
        return httpx.Response(
            200,
            headers={"x-fal-request-id": "fal-tts-req-001"},
            json={"audio_base64": double_wav_b64, "cost_usd": 0.02},
        )

    budget = CostBudget(max_usd=1.0)
    cost_log: list[CostLogEntry] = []
    provider = FalGeminiTTSProvider("fal-test-key", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    style = "Documentary narrator, calm analytical register, steady cadence."
    spoken = "Congress froze the House at 435 seats in 1929."

    res = provider.synthesize_scene(
        spoken,
        voice_id="Charon",
        style_instructions=style,
        out_path=tmp_path / "s01.wav",
        budget=budget,
        cost_log=cost_log,
        idempotency_key="run1:S01:tts:a1",
    )
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["prompt"] == spoken
    assert seen_bodies[0]["style_instructions"] == style
    assert "Documentary narrator" not in seen_bodies[0]["prompt"]
    assert seen_bodies[0]["voice"] == "Charon"
    assert seen_bodies[0]["model"] == "gemini-2.5-pro-tts"

    # Unwrapped cleanly from double-wrapped WAV (duration ~1.0s, inner PCM does NOT start with RIFF)
    assert res.path.is_file()
    assert res.duration_s == pytest.approx(1.0, abs=0.05)
    with wave.open(str(res.path), "rb") as wf:
        assert wf.readframes(20)[:4] != b"RIFF"

    assert res.provider_request_id == "fal-tts-req-001"
    assert res.commercial_allowed is True
    assert budget.spent_usd == pytest.approx(0.02, abs=1e-5)
    assert len(cost_log) == 1 and cost_log[0].provider_request_id == "fal-tts-req-001"


def test_fish_deepgram_and_gemini_direct_tts_reuse_existing_layer_and_never_speak_style_instructions(tmp_path: Path):
    wav_bytes = _tone_wav_bytes(duration_s=1.2, sample_rate=24000)
    raw_pcm_bytes = b"\x10\x02" * 24000  # 1.0s of 24kHz 16-bit PCM
    seen_fish: list[dict[str, Any]] = []
    seen_dg: list[dict[str, Any]] = []
    seen_gem: list[dict[str, Any]] = []

    def fish_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "api.fish.audio"
        seen_fish.append(json.loads(req.content))
        return httpx.Response(200, content=wav_bytes)

    def dg_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "api.deepgram.com"
        seen_dg.append(json.loads(req.content))
        return httpx.Response(200, content=wav_bytes)

    def gem_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "generativelanguage.googleapis.com"
        seen_gem.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "responseId": "gem-tts-req-42",
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "audio/L16;codec=pcm;rate=24000",
                                        "data": base64.b64encode(raw_pcm_bytes).decode("ascii"),
                                    }
                                }
                            ]
                        }
                    }
                ],
            },
        )

    budget = CostBudget(max_usd=5.0)
    cost_log: list[CostLogEntry] = []
    style = "Documentary narrator, calm analytical register."
    spoken = "Each representative now serves over 760,000 people."

    # 1. Fish Audio (stock voice only; marketplace voice rejected)
    fish = FishAudioDirectorTTSProvider(
        "fish-key", model="s2-pro", http_client=httpx.Client(transport=httpx.MockTransport(fish_handler))
    )
    with pytest.raises(VoicePolicyError):
        fish.synthesize_scene(
            spoken,
            voice_id="fish-marketplace:real-celebrity",
            style_instructions=style,
            out_path=tmp_path / "bad.wav",
            budget=budget,
            cost_log=cost_log,
            idempotency_key="bad",
        )
    fish_res = fish.synthesize_scene(
        spoken,
        voice_id="fish-default",
        style_instructions=style,
        out_path=tmp_path / "fish.wav",
        budget=budget,
        cost_log=cost_log,
        idempotency_key="fish:1",
    )
    assert seen_fish[0]["text"] == spoken
    assert "reference_id" not in seen_fish[0]
    assert "Documentary narrator" not in seen_fish[0]["text"]
    assert fish_res.commercial_allowed is True

    # 2. Deepgram Aura (stock Aura voice only)
    dg = DeepgramDirectorTTSProvider(
        "dg-key", model="aura-2-thalia-en", http_client=httpx.Client(transport=httpx.MockTransport(dg_handler))
    )
    dg_res = dg.synthesize_scene(
        spoken,
        voice_id="aura-2-thalia-en",
        style_instructions=style,
        out_path=tmp_path / "dg.wav",
        budget=budget,
        cost_log=cost_log,
        idempotency_key="dg:1",
    )
    assert seen_dg[0] == {"text": spoken}
    assert "Documentary narrator" not in seen_dg[0]["text"]
    assert dg_res.commercial_allowed is True

    # 3. Gemini direct TTS (systemInstruction isolated from spoken contents)
    gem = GeminiDirectTTSProvider(
        "gem-key", model="gemini-2.5-pro-tts", http_client=httpx.Client(transport=httpx.MockTransport(gem_handler))
    )
    gem_res = gem.synthesize_scene(
        spoken,
        voice_id="Charon",
        style_instructions=style,
        out_path=tmp_path / "gem.wav",
        budget=budget,
        cost_log=cost_log,
        idempotency_key="gem:1",
    )
    assert seen_gem[0]["contents"][0]["parts"][0]["text"] == spoken
    assert seen_gem[0]["systemInstruction"]["parts"][0]["text"] == style
    assert "Documentary narrator" not in seen_gem[0]["contents"][0]["parts"][0]["text"]
    assert gem_res.provider_request_id == "gem-tts-req-42"
    assert gem_res.duration_s == pytest.approx(1.0, abs=0.05)

    assert len(cost_log) == 3
    assert all(entry.commercial_allowed for entry in cost_log)


def test_resolve_live_tts_provider_defaults_to_paid_fal_and_respects_offline_mode():
    cfg = Settings(
        _env_file=None,
        fal_api_key="fal-k",
        fish_api_key="fish-k",
        deepgram_api_key="dg-k",
        gemini_api_key="gem-k",
    )
    # Free-tier Gemini model auto-routes to paid fal endpoint (Fable lesson j)
    tts_default = resolve_live_tts_provider(cfg, voice_model="gemini-3.8-flash-tts-free", voice_id="Charon")
    assert isinstance(tts_default, FalGeminiTTSProvider)
    assert tts_default.model_id == "fal-ai/gemini-tts:gemini-2.5-pro-tts"

    assert isinstance(
        resolve_live_tts_provider(cfg, voice_model="fish_audio:s2-pro", voice_id="fish-default"),
        FishAudioDirectorTTSProvider,
    )
    assert isinstance(
        resolve_live_tts_provider(cfg, voice_model="deepgram:aura-2-thalia-en", voice_id="aura-2-thalia-en"),
        DeepgramDirectorTTSProvider,
    )
    assert isinstance(
        resolve_live_tts_provider(cfg, voice_model="gemini:gemini-2.5-pro-tts", voice_id="Charon"),
        GeminiDirectTTSProvider,
    )
    assert (
        resolve_live_tts_provider(
            cfg, voice_model="fal-ai/gemini-tts:gemini-2.5-pro-tts", voice_id="Charon", offline_fixture=True
        )
        is None
    )


# ---------- 2. Whisper ASR (fal-ai/whisper + local WhisperAligner) ----------


def test_fal_whisper_asr_and_local_whisper_aligner(tmp_path: Path):
    wav_path = tmp_path / "scene.wav"
    wav_path.write_bytes(_tone_wav_bytes(duration_s=1.5))

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/fal-ai/whisper"
        body = json.loads(req.content)
        assert body["chunk_level"] == "word"
        assert body["audio_url"].startswith("data:audio/wav;base64,")
        return httpx.Response(
            200,
            headers={"x-fal-request-id": "fal-asr-009"},
            json={
                "text": "The chamber froze at 435 seats.",
                "chunks": [
                    {"text": "The", "timestamp": [0.0, 0.2]},
                    {"text": "chamber", "timestamp": [0.2, 0.5]},
                    {"text": "froze", "timestamp": [0.5, 0.8]},
                    {"text": "at", "timestamp": [0.8, 0.9]},
                    {"text": "435", "timestamp": [0.9, 1.2]},
                    {"text": "seats", "timestamp": [1.2, 1.5]},
                ],
                "cost_usd": 0.002,
            },
        )

    budget = CostBudget(max_usd=1.0)
    cost_log: list[CostLogEntry] = []
    asr = FalWhisperASRProvider("fal-k", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    res = asr.transcribe_words(wav_path, budget=budget, cost_log=cost_log, idempotency_key="r1:S01:asr:a1")
    assert res.provider_request_id == "fal-asr-009"
    assert len(res.word_timings) == 6
    assert res.word_timings[4]["word"] == "435"
    assert budget.spent_usd == pytest.approx(0.002, abs=1e-6)

    # Existing local WhisperAligner wrapper
    class _FakeAligner:
        def words(self, path: Path, language: str | None = "en"):
            assert Path(path) == wav_path and language == "en"
            return [Word("435", 100, 450), Word("seats", 460, 800)]

    local = LocalWhisperASRProvider(aligner=_FakeAligner())
    local_res = local.transcribe_words(wav_path, budget=budget, cost_log=cost_log, idempotency_key="local:1")
    assert local_res.transcript_text == "435 seats"
    assert local_res.word_timings[0]["start_s"] == pytest.approx(0.1)


# ---------- 3. Transcript mismatch & leaked style prompt -> bounded rerecord ----------


def test_transcript_mismatch_and_leaked_style_prompt_trigger_bounded_rerecord(tmp_path: Path):
    wav_b64 = base64.b64encode(_tone_wav_bytes(duration_s=5.5)).decode("ascii")
    tts_calls: list[dict[str, Any]] = []
    asr_calls: list[int] = []
    scene_attempts: dict[str, int] = {}

    def fal_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if req.url.path == "/fal-ai/gemini-tts":
            tts_calls.append(body)
            key = req.headers.get("idempotency-key", "")
            scene_id = key.split(":")[1] if ":" in key else "S01"
            scene_attempts[scene_id] = scene_attempts.get(scene_id, 0) + 1
            return httpx.Response(
                200,
                headers={"x-fal-request-id": f"tts-{scene_id}-a{scene_attempts[scene_id]}"},
                json={"audio_base64": wav_b64, "cost_usd": 0.02},
            )
        if req.url.path == "/fal-ai/whisper":
            asr_calls.append(1)
            key = req.headers.get("idempotency-key", "")
            parts = key.split(":")
            scene_id = parts[1] if len(parts) > 1 else "S01"
            attempt = int(parts[-1].lstrip("a")) if parts and parts[-1].startswith("a") else 1
            # S01 attempt 1 leaks style prompt aloud -> must drop style_instructions & rerecord!
            if scene_id == "S01" and attempt == 1:
                leaked = "Documentary narrator calm tone for nearly a century 435 seats."
                return httpx.Response(
                    200,
                    headers={"x-fal-request-id": "asr-s01-a1"},
                    json={"text": leaked, "chunks": _words_for_text(leaked, total_s=5.5), "cost_usd": 0.002},
                )
            # S02 always drops most words -> must hit bounded cap (max_narration_attempts=2) and stop!
            if scene_id == "S02":
                garbled = "In 1789."
                return httpx.Response(
                    200,
                    headers={"x-fal-request-id": f"asr-s02-a{attempt}"},
                    json={"text": garbled, "chunks": _words_for_text(garbled, total_s=5.5), "cost_usd": 0.002},
                )
            # All other attempts match their script cleanly
            spoken_script = tts_calls[-1]["prompt"]
            return httpx.Response(
                200,
                headers={"x-fal-request-id": f"asr-{scene_id}-a{attempt}"},
                json={"text": spoken_script, "chunks": _words_for_text(spoken_script, total_s=5.5), "cost_usd": 0.002},
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(fal_handler))
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
        brain=FakeDirectorBrain(),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.01),
        vision_critic=DeterministicVisionCritic(),
        tts_provider=FalGeminiTTSProvider("fal-k", http_client=http),
        asr_provider=FalWhisperASRProvider("fal-k", http_client=http),
        music_provider=CC0BundledMusicBedProvider(),
    )
    spec = DirectorRunSpec(
        brief="Why the U.S. House has been frozen at 435 seats since 1929",
        format="16:9",
        target_duration_s=10,
        budget_usd=5.0,
        fps=6,
        music_mode="cc0",
        max_narration_attempts=2,
        offline_fixture=False,
    )
    result = engine.run(spec, output_dir=tmp_path / "rerecord_run")
    plog = result.production_log
    qcs = {s["scene_id"]: s for s in plog["audio_qc"]["scenes"]}

    # S01: attempt 1 detected leaked style prompt -> attempt 2 dropped style_instructions and PASSED!
    assert qcs["S01"]["attempts"] == 2
    assert qcs["S01"]["passed"] is True
    assert qcs["S01"]["spoken_style_prompt_detected"] is False
    assert "spoken_style_prompt_detected" in qcs["S01"]["rerecord_reasons"]
    # Verify attempt 2 for S01 omitted style_instructions completely
    s01_calls = [c for c in tts_calls if "435" in c["prompt"]]
    assert len(s01_calls) == 2
    assert "style_instructions" in s01_calls[0]
    assert "style_instructions" not in s01_calls[1]

    # S02: persistently bad transcript stopped cleanly at bounded cap (2 attempts)
    assert qcs["S02"]["attempts"] == 2
    assert qcs["S02"]["passed"] is False
    assert scene_attempts["S02"] == 2

    # S03 and S04 passed on attempt 1
    assert qcs["S03"]["attempts"] == 1 and qcs["S03"]["passed"] is True
    assert qcs["S04"]["attempts"] == 1 and qcs["S04"]["passed"] is True


# ---------- 4. Budget halts cleanly ----------


def test_budget_halts_cleanly_before_tts_during_rerecord_and_on_music(tmp_path: Path):
    # 4a. Zero budget halts BEFORE any TTS HTTP call is made
    http_calls = 0

    def counting_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={"audio_base64": base64.b64encode(_tone_wav_bytes()).decode("ascii")})

    tiny_budget = CostBudget(max_usd=0.001)
    tts = FalGeminiTTSProvider("fal-k", http_client=httpx.Client(transport=httpx.MockTransport(counting_handler)))
    with pytest.raises(BudgetCapExceeded):
        tts.synthesize_scene(
            "A narration line.",
            voice_id="Charon",
            style_instructions="Calm.",
            out_path=tmp_path / "never.wav",
            budget=tiny_budget,
            cost_log=[],
            idempotency_key="tiny:1",
        )
    assert http_calls == 0

    # 4b. Budget exhausted during rerecord halts retries cleanly and keeps attempt 1
    wav_b64 = base64.b64encode(_tone_wav_bytes(duration_s=2.0)).decode("ascii")
    rerecord_tts_calls = 0

    def tight_handler(req: httpx.Request) -> httpx.Response:
        nonlocal rerecord_tts_calls
        if req.url.path == "/fal-ai/gemini-tts":
            rerecord_tts_calls += 1
            return httpx.Response(
                200,
                headers={"x-fal-request-id": f"tight-tts-{rerecord_tts_calls}"},
                json={"audio_base64": wav_b64, "cost_usd": 0.04},
            )
        if req.url.path == "/fal-ai/whisper":
            # Force mismatch so engine wants to rerecord S01
            return httpx.Response(
                200,
                headers={"x-fal-request-id": "tight-asr-1"},
                json={"text": "short", "chunks": [{"text": "short", "timestamp": [0.0, 0.4]}], "cost_usd": 0.002},
            )
        return httpx.Response(404)

    class _SingleSceneBrain(FakeDirectorBrain):
        def write_beat_sheet(self, spec, style_frame):
            return "Short", [
                BeatItem(
                    beat_id="B01",
                    act_index=1,
                    act_mood="analytical",
                    title="One Scene",
                    narration="In 1929 Congress fixed the House at 435 seats permanently.",
                    scene_kind="code_graphics",
                    visual_intent="Counter to 435",
                    source_line="Census Bureau",
                    data_spec={"chart_type": "counter", "target_number": 435},
                )
            ]

    tight_http = httpx.Client(transport=httpx.MockTransport(tight_handler))
    engine = AgenticDirectorEngine(
        settings=Settings(_env_file=None, data_dir=tmp_path, agentic_director_renderer="pillow"),
        brain=_SingleSceneBrain(),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.0),
        vision_critic=DeterministicVisionCritic(),
        tts_provider=FalGeminiTTSProvider("fal-k", http_client=tight_http),
        asr_provider=FalWhisperASRProvider("fal-k", http_client=tight_http),
        music_provider=CC0BundledMusicBedProvider(),
    )
    # Budget $0.045 covers 1 TTS ($0.04) + 1 ASR ($0.002) = $0.042, leaving $0.003 < $0.005 min TTS reserve!
    res = engine.run(
        DirectorRunSpec(
            brief="Why the U.S. House has been frozen at 435 seats since 1929",
            format="16:9",
            target_duration_s=6,
            budget_usd=0.045,
            fps=6,
            music_mode="cc0",
            max_narration_attempts=3,
            offline_fixture=False,
        ),
        output_dir=tmp_path / "tight_rerecord",
    )
    assert res.status == "awaiting_approval"
    assert rerecord_tts_calls == 1
    assert any(d.get("action") == "budget_halted_narration_rerecord" for d in res.production_log["decisions"])

    # 4c. Music provider: strict `fal` halts with BudgetCapExceeded; `auto` falls back cleanly to CC0 bed
    mus_http = httpx.Client(transport=httpx.MockTransport(counting_handler))
    fal_mus = FalElevenLabsMusicProvider("fal-k", http_client=mus_http)
    with pytest.raises(BudgetCapExceeded):
        fal_mus.generate_act_bed(
            1,
            "curious",
            30.0,
            tmp_path / "strict_mus.wav",
            brief="Test",
            budget=CostBudget(max_usd=0.01),
            cost_log=[],
            idempotency_key="mus:strict",
        )

    fb_provider = FallbackActMusicProvider(fal_mus, CC0BundledMusicBedProvider(), allow_fallback=True)
    fb_log: list[CostLogEntry] = []
    fb_res = fb_provider.generate_act_bed(
        1,
        "curious",
        2.0,
        tmp_path / "fb_mus.wav",
        brief="Test",
        budget=CostBudget(max_usd=0.01),
        cost_log=fb_log,
        idempotency_key="mus:auto",
    )
    assert fb_res.fallback_used is True
    assert "BudgetCapExceeded" in fb_res.fallback_reason
    assert fb_res.provider == "cc0"
    assert fb_res.commercial_allowed is True
    assert fb_res.path.is_file()


# ---------- 5. Music LIVE (fal elevenlabs/music + CC0 fallback + unified audio_polish mix) ----------


def test_live_music_elevenlabs_cc0_and_off_modes_through_unified_audio_polish_mix(tmp_path: Path):
    assert BUNDLED_CC0_MUSIC_PATH.is_file(), "Bundled CC0 ambient-pulse.m4a must exist"
    music_wav_b64 = base64.b64encode(_tone_wav_bytes(duration_s=3.0, sample_rate=48000, channels=2, freq=146.8)).decode(
        "ascii"
    )
    seen_music_reqs: list[dict[str, Any]] = []

    def music_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/fal-ai/elevenlabs/music"
        body = json.loads(req.content)
        seen_music_reqs.append(body)
        return httpx.Response(
            200,
            headers={"x-fal-request-id": f"fal-mus-act-{len(seen_music_reqs)}"},
            json={"audio_base64": music_wav_b64, "cost_usd": 0.08},
        )

    music_provider = FalElevenLabsMusicProvider(
        "fal-k", http_client=httpx.Client(transport=httpx.MockTransport(music_handler))
    )
    budget = CostBudget(max_usd=5.0)
    cost_log: list[CostLogEntry] = []

    # Build 2 scenes across 2 acts
    s1 = StoryboardScene(
        scene_id="S01",
        beat_id="B01",
        act_index=1,
        act_mood="curious investigative",
        kind="code_graphics",
        title="Act 1",
        narration_text="First act narration line.",
        target_duration_s=2.0,
    )
    s2 = StoryboardScene(
        scene_id="S02",
        beat_id="B02",
        act_index=2,
        act_mood="warm resolving",
        kind="code_graphics",
        title="Act 2",
        narration_text="Second act narration line.",
        target_duration_s=2.0,
    )
    w1, _, d1 = synthesize_deterministic_speech_wav(s1.narration_text, tmp_path / "s1.wav")
    w2, _, d2 = synthesize_deterministic_speech_wav(s2.narration_text, tmp_path / "s2.wav")

    def _bed_cb(act_idx: int, mood: str, dur: float, out_path: Path) -> dict[str, Any]:
        res = music_provider.generate_act_bed(
            act_idx,
            mood,
            dur,
            out_path,
            brief="House frozen at 435",
            budget=budget,
            cost_log=cost_log,
            idempotency_key=f"mix:act{act_idx}",
        )
        return {
            "provider": res.provider,
            "model": res.model,
            "provider_request_id": res.provider_request_id,
            "commercial_license": res.commercial_license,
            "commercial_allowed": res.commercial_allowed,
        }

    master_wav, report = mix_master_audio(
        [(s1, w1, d1), (s2, w2, d2)],
        tmp_path / "master_fal.wav",
        work_dir=tmp_path / "mix_fal",
        voice_model="fal-ai/gemini-tts:gemini-2.5-pro-tts",
        voice_id="Charon",
        voice_is_stock=True,
        single_model_consistent=True,
        scene_qcs=[],
        music_bed_fn=_bed_cb,
        include_music=True,
    )
    assert master_wav.is_file()
    assert len(seen_music_reqs) == 2
    assert all(req["force_instrumental"] is True for req in seen_music_reqs)
    assert report.sidechain_ducked is True
    assert report.apad_applied is True
    assert report.master_lufs is not None and -16.0 <= report.master_lufs <= -12.0
    assert len(report.act_music_beds) == 2
    assert report.act_music_beds[0]["provider_request_id"] == "fal-mus-act-1"
    assert report.act_music_beds[1]["commercial_allowed"] is True
    assert len(cost_log) == 2 and all(c.commercial_license.startswith("ElevenLabs") for c in cost_log)

    # Music off mode through the same unified mix path
    master_off, report_off = mix_master_audio(
        [(s1, w1, d1)],
        tmp_path / "master_off.wav",
        work_dir=tmp_path / "mix_off",
        voice_model="fal-ai/gemini-tts:gemini-2.5-pro-tts",
        voice_id="Charon",
        voice_is_stock=True,
        single_model_consistent=True,
        scene_qcs=[],
        include_music=False,
    )
    assert master_off.is_file()
    assert report_off.sidechain_ducked is False
    assert report_off.act_music_beds == []
    assert report_off.master_lufs is not None and -16.0 <= report_off.master_lufs <= -12.0

    # Strict `fal` mode without FAL_KEY fails clearly
    with pytest.raises(ProviderError, match="FAL_KEY"):
        resolve_live_music_provider(Settings(_env_file=None, fal_api_key=""), music_mode="fal")


# ---------- 6. Live IndependentFactChecker (video_studio.research + OpenRouter LLM) ----------


def test_live_factchecker_uses_research_sources_and_llm_rewrites_before_narration(tmp_path: Path):
    research_hosts: list[str] = []

    def research_handler(req: httpx.Request) -> httpx.Response:
        research_hosts.append(req.url.host)
        if req.url.host == "api.openalex.org":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W4351929",
                            "display_name": "House Apportionment Ratios Across Democracies",
                            "publication_year": 2024,
                            "type": "article",
                            "abstract": (
                                "The 1929 Reapportionment Act capped the U.S. House at 435 seats, yielding "
                                "districts of ~761,000 residents — highest among major democracies except India."
                            ),
                        }
                    ]
                },
            )
        if req.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1234/apportionment.1929",
                                "title": ["Permanent Apportionment Act of 1929"],
                                "type": "journal-article",
                                "abstract": "Congress stalled after the 1920 census before fixing 435 seats.",
                            }
                        ]
                    }
                },
            )
        if req.url.host == "www.census.gov":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=(
                    "<html><head><title>U.S. Census Apportionment</title></head>"
                    "<body><p>Delaware apportionment population was 990,837 in 2020.</p></body></html>"
                ),
            )
        return httpx.Response(404)

    def _public_dns(_host: str, _port: int):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        user_payload = json.loads(body["messages"][1]["content"])
        # Confirm real sources from OpenAlex, Crossref, AND VS-12-005 ApprovedWebPageAdapter reached the LLM!
        urls = {s["url"] for s in user_payload["sources"]}
        assert "https://openalex.org/W4351929" in urls
        assert "https://doi.org/10.1234/apportionment.1929" in urls
        assert "https://www.census.gov/data/apportionment.html" in urls
        return _or_response(
            {
                "claims": [
                    {
                        "claim_id": "C01",
                        "beat_id": "B01",
                        "claim_text": "The House froze at 435 seats, making districts the highest in the world.",
                        "verdict": "partly",
                        "source_url": "https://openalex.org/W4351929",
                        "source_title": "House Apportionment Ratios Across Democracies",
                        "excerpt": "highest among major democracies except India.",
                        "script_rewrite": (
                            "The House froze at 435 seats, making districts the highest "
                            "among major democracies except India."
                        ),
                    },
                    {
                        "claim_id": "C02",
                        "beat_id": "B02",
                        "claim_text": "Some claim citing an invented URL.",
                        "verdict": "true",
                        "source_url": "https://hallucinated.example/fake",
                        "source_title": "Invented",
                        "excerpt": "Made up quote.",
                        "script_rewrite": None,
                    },
                ]
            },
            req_id="or-fc-001",
            cost=0.015,
        )

    budget = CostBudget(max_usd=2.0)
    cost_log: list[CostLogEntry] = []
    research_transport = httpx.MockTransport(research_handler)
    checker = IndependentFactChecker(
        api_key="or-app-key",
        model="anthropic/claude-opus-5.5",
        http_client=httpx.Client(transport=httpx.MockTransport(llm_handler)),
        research_http_client=httpx.Client(transport=research_transport),
        research_transport=research_transport,
        research_resolver=_public_dns,
        approved_urls=("https://www.census.gov/data/apportionment.html",),
        cache_dir=tmp_path / "rcache",
        budget=budget,
        cost_log=cost_log,
        sleep_fn=lambda _s: None,
    )
    beats = [
        BeatItem(
            beat_id="B01",
            act_index=1,
            act_mood="analytical",
            title="435 Seats",
            narration="The House froze at 435 seats, making districts the highest in the world.",
            scene_kind="code_graphics",
            visual_intent="Counter",
            source_line="U.S. Census Bureau",
        ),
        BeatItem(
            beat_id="B02",
            act_index=2,
            act_mood="analytical",
            title="Unverified Claim",
            narration="Some claim citing an invented URL.",
            scene_kind="code_graphics",
            visual_intent="Text card",
            source_line="Misc",
        ),
    ]

    report = checker.check_claims("Why the U.S. House has been frozen at 435 seats since 1929", beats)
    assert report.checker_role == "independent_research_llm_checker"
    assert report.checked_before_narration is True
    assert "api.openalex.org" in research_hosts
    assert "api.crossref.org" in research_hosts
    assert "www.census.gov" in research_hosts

    # Claim 1 grounded with real URL + excerpt + narrowing rewrite
    assert report.claims[0].verdict == "partly"
    assert report.claims[0].source_url == "https://openalex.org/W4351929"
    assert len(report.rewrites_applied) == 1
    assert "except India" in report.rewrites_applied[0]["after"]

    # Claim 2 hallucinated URL was rejected & downgraded to unverified!
    assert report.claims[1].verdict == "unverified"
    assert report.claims[1].source_url == ""

    assert budget.spent_usd == pytest.approx(0.015, abs=1e-6)
    assert len(cost_log) == 1 and cost_log[0].provider_request_id == "or-fc-001"


# ---------- 7. End-to-End scripts/director_live_run.py (--voice-model & --music) & CLI ----------


def test_director_live_run_end_to_end_live_tts_asr_music_factcheck_and_offline_unchanged(tmp_path: Path, capsys):
    mod = _load_live_script()
    spoken_prompts_sent_to_tts: list[str] = []
    voice_wav_b64 = base64.b64encode(_tone_wav_bytes(duration_s=5.0, sample_rate=24000)).decode("ascii")
    music_wav_b64 = base64.b64encode(_tone_wav_bytes(duration_s=5.0, sample_rate=48000, channels=2, freq=140.0)).decode(
        "ascii"
    )
    req_counter = {"or": 0, "fal": 0}

    def or_handler(req: httpx.Request) -> httpx.Response:
        req_counter["or"] += 1
        rid = f"or-e2e-{req_counter['or']:03d}"
        body = json.loads(req.content)
        schema_name = (body.get("response_format") or {}).get("json_schema", {}).get("name", "")
        if schema_name == "director_task_plan":
            return _or_response(
                {
                    "tasks": [
                        {"id": "T01", "phase": "topic_gate", "title": "Topic gate"},
                        {"id": "T02", "phase": "research", "title": "Research"},
                        {"id": "T03", "phase": "beat_sheet", "title": "Beat sheet"},
                        {"id": "T04", "phase": "factcheck", "title": "Factcheck"},
                        {"id": "T05", "phase": "storyboard", "title": "Storyboard"},
                    ]
                },
                req_id=rid,
            )
        if schema_name == "director_style_frame":
            return _or_response(
                {
                    "name": "Archival Navy",
                    "palette": {
                        "bg": "#0A1020",
                        "panel": "#121B33",
                        "accent": "#F0B94A",
                        "accent2": "#8FD0FF",
                        "ink": "#F3ECDD",
                        "muted": "#9AA6C0",
                    },
                    "font_display": "Georgia",
                    "font_body": "Inter",
                    "lighting": "editorial",
                    "illustration_style": "engraving",
                    "seed": 435,
                },
                req_id=rid,
            )
        if schema_name == "director_beat_sheet":
            return _or_response(
                {
                    "title": "House Frozen at 435",
                    "beats": [
                        {
                            "beat_id": "B01",
                            "act_index": 1,
                            "act_mood": "curious investigative",
                            "title": "435 Seats",
                            "narration": (
                                "Congress froze the House at 435 seats making districts the highest in the world."
                            ),
                            "scene_kind": "code_graphics",
                            "visual_intent": "Counter to 435",
                            "source_line": "U.S. Census Bureau",
                            "data_spec": {"chart_type": "counter", "target_number": 435},
                            "reveal_cue_word": "435",
                        },
                        {
                            "beat_id": "B02",
                            "act_index": 2,
                            "act_mood": "warm resolving",
                            "title": "Cube Root Benchmark",
                            "narration": "Political scientists compare 435 seats against the cube root rule.",
                            "scene_kind": "code_graphics",
                            "visual_intent": "Hemicycle dots",
                            "source_line": "CRS Report",
                            "data_spec": {"chart_type": "map_dots", "total_dots": 30, "highlight_dots": 10},
                            "reveal_cue_word": "cube",
                        },
                    ],
                },
                req_id=rid,
            )
        if schema_name == "director_factcheck":
            return _or_response(
                {
                    "claims": [
                        {
                            "claim_id": "C01",
                            "beat_id": "B01",
                            "claim_text": (
                                "Congress froze the House at 435 seats making districts the highest in the world."
                            ),
                            "verdict": "partly",
                            "source_url": "https://openalex.org/W435",
                            "source_title": "House Representation Study",
                            "excerpt": "U.S. districts are largest among major democracies except India.",
                            "script_rewrite": (
                                "Congress froze the House at 435 seats making districts "
                                "the largest among major democracies except India."
                            ),
                        },
                        {
                            "claim_id": "C02",
                            "beat_id": "B02",
                            "claim_text": "Political scientists compare 435 seats against the cube root rule.",
                            "verdict": "true",
                            "source_url": "https://openalex.org/W435",
                            "source_title": "House Representation Study",
                            "excerpt": "Taagepera's cube-root rule serves as an international benchmark.",
                            "script_rewrite": None,
                        },
                    ]
                },
                req_id=rid,
            )
        if schema_name == "director_motion_code":
            return _or_response(
                {
                    "code": (
                        "function frame(t, api) { const { ctx, width, height, palette } = api; "
                        "ctx.fillStyle = palette.bg; ctx.fillRect(0, 0, width, height); "
                        "ctx.fillStyle = palette.accent; ctx.fillRect(40, 40, Math.round(200 + t * 20), 30); }"
                    ),
                    "notes": "ok",
                },
                req_id=rid,
            )
        if schema_name in ("director_vision_critique", "director_whole_video_review"):
            return _or_response(
                {
                    "scores": {
                        "relevance": 9.0,
                        "composition": 9.0,
                        "legibility": 9.0,
                        "consistency": 9.0,
                        "pacing": 9.0,
                        "hook_strength": 9.0,
                    },
                    "defects": [],
                    "passed": True,
                    "action": "keep",
                    "fix_notes": "",
                    "notes": "clean",
                },
                req_id=rid,
            )
        return httpx.Response(404, json={"error": schema_name})

    def audio_handler(req: httpx.Request) -> httpx.Response:
        req_counter["fal"] += 1
        body = json.loads(req.content)
        if req.url.path == "/fal-ai/gemini-tts":
            spoken_prompts_sent_to_tts.append(body["prompt"])
            assert "style_instructions" in body
            assert body["style_instructions"] not in body["prompt"]
            return httpx.Response(
                200,
                headers={"x-fal-request-id": f"fal-tts-{req_counter['fal']}"},
                json={"audio_base64": voice_wav_b64, "cost_usd": 0.02},
            )
        if req.url.path == "/fal-ai/whisper":
            last_spoken = spoken_prompts_sent_to_tts[-1]
            return httpx.Response(
                200,
                headers={"x-fal-request-id": f"fal-asr-{req_counter['fal']}"},
                json={"text": last_spoken, "chunks": _words_for_text(last_spoken, total_s=5.0), "cost_usd": 0.002},
            )
        if req.url.path == "/fal-ai/elevenlabs/music":
            assert body["force_instrumental"] is True
            return httpx.Response(
                200,
                headers={"x-fal-request-id": f"fal-mus-{req_counter['fal']}"},
                json={"audio_base64": music_wav_b64, "cost_usd": 0.10},
            )
        return httpx.Response(404)

    def research_handler(req: httpx.Request) -> httpx.Response:
        if "openalex.org" in req.url.host:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W435",
                            "display_name": "House Representation Study",
                            "publication_year": 2024,
                            "type": "article",
                            "abstract": (
                                "U.S. districts are largest among major democracies except India. "
                                "Taagepera's cube-root rule."
                            ),
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"message": {"items": []}})

    out_dir = tmp_path / "full_live_run"
    settings = Settings(
        _env_file=None,
        openrouter_api_key="or-live-key",
        fal_api_key="fal-live-key",
        data_dir=tmp_path,
        agentic_director_renderer="chromium",
    )
    rc = mod.main(
        [
            "--brief",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--format",
            "16:9",
            "--duration",
            "10",
            "--budget",
            "15",
            "--fps",
            "6",
            "--voice-model",
            "fal-ai/gemini-tts:gemini-2.5-pro-tts",
            "--voice",
            "Charon",
            "--music",
            "fal",
            "--out-dir",
            str(out_dir),
            "--json",
        ],
        settings=settings,
        http_client=httpx.Client(transport=httpx.MockTransport(or_handler)),
        audio_http_client=httpx.Client(transport=httpx.MockTransport(audio_handler)),
        research_http_client=httpx.Client(transport=httpx.MockTransport(research_handler)),
        media_provider=OfflineFixtureMediaProvider(simulated_cost_usd=0.01),
        chromium_capture_fn=_fake_chromium_capture,
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "awaiting_approval"

    # Pre-narration factcheck rewrite took effect BEFORE TTS was called!
    assert len(spoken_prompts_sent_to_tts) == 2
    assert "except India" in spoken_prompts_sent_to_tts[0]
    assert "highest in the world" not in spoken_prompts_sent_to_tts[0]

    plog = json.loads((out_dir / "production_log.json").read_text(encoding="utf-8"))
    assert plog["factcheck"]["checker_role"] == "independent_research_llm_checker"
    assert len(plog["audio_qc"]["act_music_beds"]) == 2
    assert all(b["model"] == "fal-ai/elevenlabs/music" for b in plog["audio_qc"]["act_music_beds"])
    assert all(b["commercial_allowed"] is True for b in plog["audio_qc"]["act_music_beds"])
    assert plog["audio_qc"]["scenes"][0]["tts_provider"] == "fal"
    assert plog["audio_qc"]["scenes"][0]["asr_provider"] == "fal"

    ops_logged = {c["operation"] for c in plog["cost_log"]}
    assert {"director_factcheck", "director_tts", "director_asr", "director_music"} <= ops_logged

    probe = verify_publish_master(out_dir / "output.mp4", expected_format="16:9")
    assert probe["width"] == 1920 and probe["height"] == 1080
    assert probe["pix_fmt"] == "yuv420p" and probe["color_range"] == "tv"

    # Verify offline fixture mode remains unchanged (deterministic, zero external API calls)
    off_dir = tmp_path / "offline_run"
    rc_off = mod.main(
        [
            "--brief",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--duration",
            "6",
            "--fps",
            "6",
            "--offline-fixture",
            "--out-dir",
            str(off_dir),
            "--json",
        ],
        settings=Settings(_env_file=None, data_dir=tmp_path),
    )
    assert rc_off == 0
    off_doc = json.loads(capsys.readouterr().out)
    assert off_doc["status"] == "awaiting_approval"
    off_plog = json.loads((off_dir / "production_log.json").read_text(encoding="utf-8"))
    assert off_plog["factcheck"]["checker_role"] == "independent_web_checker"
    assert off_plog["audio_qc"]["scenes"][0]["tts_provider"] is None


def test_director_cli_forwards_music_and_voice_model_flags(monkeypatch, capsys):
    seen_body: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/director/runs":
            seen_body.update(json.loads(req.content))
            return httpx.Response(
                201,
                json={
                    "id": "22222222-2222-4222-8222-222222222222",
                    "brief": seen_body["brief"],
                    "format": "16:9",
                    "target_duration_s": 180,
                    "channel_id": None,
                    "model": "anthropic/claude-opus-5.5",
                    "budget_usd": 10.0,
                    "spent_usd": 0.0,
                    "status": "awaiting_approval",
                    "stage": "approval",
                    "progress": 0.95,
                    "task_list": [],
                    "style_frame": {},
                    "artifact_manifest": {},
                    "approval_note": None,
                    "approved_at": None,
                    "error": None,
                    "created_at": "2026-12-14T07:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                    "updated_at": "2026-12-14T07:00:00Z",
                },
            )
        return httpx.Response(404)

    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg: ClientConfig, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "http://mock.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")

    rc = cli.main(
        [
            "director",
            "run",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--voice-model",
            "deepgram:aura-2-thalia-en",
            "--voice",
            "aura-2-thalia-en",
            "--music",
            "cc0",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == "22222222-2222-4222-8222-222222222222"
    assert seen_body["voice_model"] == "deepgram:aura-2-thalia-en"
    assert seen_body["voice_id"] == "aura-2-thalia-en"
    assert seen_body["music_mode"] == "cc0"


def test_ensure_clean_pcm_wav_rejects_empty_and_unwraps_nested_wav(tmp_path: Path):
    with pytest.raises(ProviderError):
        ensure_clean_pcm_wav(b"", tmp_path / "empty.wav")
    cleaned, dur = ensure_clean_pcm_wav(_double_wrapped_wav_bytes(), tmp_path / "unwrapped.wav")
    assert cleaned.is_file() and dur == pytest.approx(1.0, abs=0.05)
