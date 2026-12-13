"""Offline tests for `video_studio.tools.audio_ai` (all 6 audio AI & synthesis tools)."""

from __future__ import annotations

import io
import json
import math
import shutil
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import jsonschema
import numpy as np
import pytest

from video_studio.config import Settings
from video_studio.providers import netguard
from video_studio.providers.fal import FalClient
from video_studio.providers.replicate import ReplicateClient
from video_studio.tools import TOOLS, get_tool
from video_studio.tools.audio_ai import (
    SFX_PRESETS,
    SfxGenerateTool,
    StemSplitTool,
    TranscribeTool,
    TTSTool,
    VocalRemoveTool,
    VoiceConvertTool,
)
from video_studio.tools.base import ToolInputError

# ---------------------------------------------------------------------------
# Helpers & generated media fixtures
# ---------------------------------------------------------------------------


def _make_pcm_wav_bytes(duration_s: float = 0.25, rate: int = 24000, freq_hz: float = 440.0) -> bytes:
    """In-memory mono 16-bit PCM WAV with a clean sine wave (valid for Deepgram/Fish/Replicate stubs)."""
    n = int(round(duration_s * rate))
    t = np.arange(n, dtype=np.float64) / rate
    pcm = np.round(0.4 * np.sin(2.0 * np.pi * freq_hz * t) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


@pytest.fixture(scope="module")
def sine_wav(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Tiny generated WAV fixture made with ffmpeg lavfi sine."""
    path = tmp_path_factory.mktemp("audio_fixtures") / "sine.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.35",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture(scope="module")
def tiny_mp4(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Tiny generated MP4 fixture (testsrc + sine audio) made with ffmpeg lavfi."""
    path = tmp_path_factory.mktemp("video_fixtures") / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=0.35:size=64x64:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=520:duration=0.35",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture
def allow_stub_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip DNS resolution for fake download URLs handled by httpx.MockTransport."""
    monkeypatch.setattr(netguard, "require_public_https", lambda url: None)


def _valid_consent() -> dict[str, Any]:
    return {
        "subject_name": "Jane Speaker",
        "attested_by": "Connor O'Dea",
        "attested_at": "2026-12-12T18:00:00Z",
        "scope": "Narration for product demo video",
        "confirmed": True,
    }


def _blank_settings() -> Settings:
    return Settings(
        _env_file=None,
        replicate_api_token="",
        fal_api_key="",
        deepgram_api_key="",
        fish_api_key="",
        tts_provider="espeak",
        kokoro_model=Path("/nonexistent/kokoro.onnx"),
        kokoro_voices=Path("/nonexistent/voices.bin"),
    )


def _ffprobe_tags(path: Path) -> dict[str, str]:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    fmt = json.loads(proc.stdout).get("format") or {}
    return {k.lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}


# ---------------------------------------------------------------------------
# Registry & contract checks
# ---------------------------------------------------------------------------


def test_registry_and_schemas() -> None:
    expected = {"stem-split", "vocal-remove", "transcribe", "tts", "voice-convert", "sfx-generate"}
    assert expected.issubset(set(TOOLS.keys()))

    for name in expected:
        tool = get_tool(name)
        assert tool.name == name
        assert tool.category == "audio"
        assert isinstance(tool.summary, str) and len(tool.summary) > 10
        assert isinstance(tool.license, str) and tool.license
        assert isinstance(tool.inputs, dict)
        # Validate every JSON Schema against Draft 2020-12 meta-schema.
        jsonschema.Draft202012Validator.check_schema(tool.params_schema)

    assert get_tool("voice-convert").needs_consent is True
    for name in expected - {"voice-convert"}:
        assert get_tool(name).needs_consent is False

    with pytest.raises(KeyError):
        get_tool("does-not-exist")


# ---------------------------------------------------------------------------
# 1 & 2. StemSplitTool & VocalRemoveTool (Demucs MIT)
# ---------------------------------------------------------------------------


def test_stem_split_available_and_validate(sine_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("video_studio.tools.audio_ai.find_spec", lambda _name: None)
    monkeypatch.setattr("video_studio.tools.audio_ai.shutil.which", lambda _name: None)

    tool = StemSplitTool(settings=_blank_settings())
    ok, reason = tool.available()
    assert not ok
    assert "VS_REPLICATE_API_TOKEN" in reason

    # Missing input file
    with pytest.raises(ToolInputError) as exc:
        tool.validate({}, {})
    assert any(e["path"] == "inputs.audio" for e in exc.value.errors)

    # Empty file
    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"audio": empty}, {})
    assert any(e["path"] == "inputs.audio" for e in exc.value.errors)

    # Incompatible stem for 2-stem mode
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"audio": sine_wav}, {"mode": "2-stem", "stems": ["drums"]})
    assert any("params.stems[0]" in e["path"] for e in exc.value.errors)

    # Unknown parameter rejected
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"audio": sine_wav}, {"bogus": True})
    assert any(e["path"] == "params.bogus" for e in exc.value.errors)


def test_stem_split_4stem_replicate(sine_wav: Path, tmp_path: Path, allow_stub_downloads: None) -> None:
    stem_wav = _make_pcm_wav_bytes(0.2, rate=16000)
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).endswith("/predictions"):
            body = json.loads(request.content)
            seen_payloads.append(body["input"])
            return httpx.Response(
                200,
                json={
                    "id": "pred-demucs-4",
                    "status": "succeeded",
                    "output": {
                        "vocals": "https://replicate.delivery/demucs/vocals.wav",
                        "drums": "https://replicate.delivery/demucs/drums.wav",
                        "bass": "https://replicate.delivery/demucs/bass.wav",
                        "other": "https://replicate.delivery/demucs/other.wav",
                    },
                },
            )
        if request.method == "GET" and str(request.url).startswith("https://replicate.delivery/demucs/"):
            return httpx.Response(200, content=stem_wav)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ReplicateClient("r8-test", client=http, sleep=lambda _: None)
    try:
        tool = StemSplitTool(settings=_blank_settings(), replicate_client=client)
        assert tool.available() == (True, "")
        out = tool.run({"audio": sine_wav}, {"mode": "4-stem", "model": "htdemucs"}, tmp_path / "out")
    finally:
        http.close()

    assert len(out.files) == 4
    assert {p.name for p in out.files} == {"vocals.wav", "drums.wav", "bass.wav", "other.wav"}
    assert all(p.is_file() and p.stat().st_size == len(stem_wav) for p in out.files)
    assert out.data["backend"] == "replicate"
    assert out.data["license"] == "MIT"
    assert seen_payloads[0]["audio"].startswith("data:audio/wav;base64,")
    assert seen_payloads[0]["stem"] == "none"


def test_stem_split_fal_subset_from_mp4(tiny_mp4: Path, tmp_path: Path, allow_stub_downloads: None) -> None:
    stem_wav = _make_pcm_wav_bytes(0.2, rate=16000)
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == "https://queue.fal.run/fal-ai/demucs":
            seen_payloads.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "request_id": "req-1",
                    "status_url": "https://queue.fal.run/requests/req-1/status",
                    "response_url": "https://queue.fal.run/requests/req-1",
                },
            )
        if url == "https://queue.fal.run/requests/req-1/status":
            return httpx.Response(200, json={"status": "COMPLETED"})
        if url == "https://queue.fal.run/requests/req-1":
            return httpx.Response(
                200,
                json={
                    "stems": {
                        "vocals": {"url": "https://media.fal.run/vocals.wav"},
                        "bass": {"url": "https://media.fal.run/bass.wav"},
                    }
                },
            )
        if url.startswith("https://media.fal.run/"):
            return httpx.Response(200, content=stem_wav)
        raise AssertionError(f"unexpected request: {request.method} {url}")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    fal = FalClient("fal-test", client=http, sleep=lambda _: None)
    try:
        tool = StemSplitTool(settings=_blank_settings(), fal_client=fal)
        out = tool.run({"audio": tiny_mp4}, {"stems": ["vocals", "bass"], "backend": "fal"}, tmp_path / "out")
    finally:
        http.close()

    assert [p.name for p in out.files] == ["vocals.wav", "bass.wav"]
    assert out.data["backend"] == "fal"
    # Video input was extracted to WAV before base64 encoding.
    assert seen_payloads[0]["audio_url"].startswith("data:audio/wav;base64,")


def test_vocal_remove_2stem(sine_wav: Path, tmp_path: Path, allow_stub_downloads: None) -> None:
    stem_wav = _make_pcm_wav_bytes(0.2, rate=16000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["input"]["stem"] == "vocals"
            return httpx.Response(
                200,
                json={
                    "id": "pred-2stem",
                    "status": "succeeded",
                    "output": {
                        "vocals": "https://replicate.delivery/demucs/vocals.wav",
                        "no_vocals": "https://replicate.delivery/demucs/no_vocals.wav",
                    },
                },
            )
        return httpx.Response(200, content=stem_wav)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ReplicateClient("r8-test", client=http, sleep=lambda _: None)
    try:
        tool = VocalRemoveTool(settings=_blank_settings(), replicate_client=client)
        out1 = tool.run({"audio": sine_wav}, {}, tmp_path / "inst_only")
        out2 = tool.run({"audio": sine_wav}, {"keep_vocals": True}, tmp_path / "both")
    finally:
        http.close()

    assert [p.name for p in out1.files] == ["instrumental.wav"]
    assert out1.data["vocals"] is None
    assert Path(out1.data["instrumental"]).is_file()

    assert [p.name for p in out2.files] == ["instrumental.wav", "vocals.wav"]
    assert Path(out2.data["vocals"]).is_file()


# ---------------------------------------------------------------------------
# 3. TranscribeTool (wraps WhisperAligner + studio.transcript + Deepgram STT)
# ---------------------------------------------------------------------------


def _fake_whisper_factory(_model_size: str, _device: str, _compute_type: str):
    class FakeWhisperModel:
        def transcribe(self, audio, **kwargs):
            words = [
                SimpleNamespace(word=" Hello", start=0.02, end=0.14),
                SimpleNamespace(word=" world.", start=0.15, end=0.30),
            ]
            seg = SimpleNamespace(words=words)
            info = SimpleNamespace(language=kwargs.get("language") or "en")
            return [seg], info

    return FakeWhisperModel()


def test_transcribe_whisper_and_mp4(
    sine_wav: Path, tiny_mp4: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = TranscribeTool(settings=_blank_settings(), whisper_model_factory=_fake_whisper_factory)
    assert tool.available() == (True, "")

    out = tool.run(
        {"audio": sine_wav},
        {"backend": "whisper", "formats": ["json", "srt", "vtt", "txt"], "language": "en"},
        tmp_path / "wav_out",
    )
    names = {p.name for p in out.files}
    assert names == {"transcript.json", "transcript.srt", "transcript.vtt", "transcript.txt"}
    assert out.data["backend"] == "whisper"
    assert out.data["language"] == "en"
    assert out.data["word_count"] == 2
    assert out.data["text"] == "Hello world."

    srt_text = (tmp_path / "wav_out" / "transcript.srt").read_text(encoding="utf-8")
    assert "-->" in srt_text and "Hello world." in srt_text
    vtt_text = (tmp_path / "wav_out" / "transcript.vtt").read_text(encoding="utf-8")
    assert vtt_text.startswith("WEBVTT") and "Hello world." in vtt_text
    json_payload = json.loads((tmp_path / "wav_out" / "transcript.json").read_text(encoding="utf-8"))
    assert len(json_payload["words"]) == 2
    assert json_payload["words"][0]["text"] == "Hello"

    # Also works on an MP4 video fixture (extracts 16k WAV via ffmpeg before Whisper).
    out_mp4 = tool.run({"audio": tiny_mp4}, {"backend": "whisper", "formats": ["srt"]}, tmp_path / "mp4_out")
    assert [p.name for p in out_mp4.files] == ["transcript.srt"]
    assert out_mp4.data["word_count"] == 2

    # Validation errors
    with pytest.raises(ToolInputError):
        tool.validate({"audio": sine_wav}, {"formats": ["srt", "srt"]})
    with pytest.raises(ToolInputError):
        tool.validate({"audio": sine_wav}, {"language": "ENGLISH"})

    # Unavailable when neither key nor faster-whisper exists
    monkeypatch.setattr("video_studio.tools.audio_ai.asr_available", lambda: False)
    bare = TranscribeTool(settings=_blank_settings())
    ok, msg = bare.available()
    assert not ok and "VS_DEEPGRAM_API_KEY" in msg


def test_transcribe_deepgram_diarize(sine_wav: Path, tmp_path: Path) -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        assert request.headers["Authorization"] == "Token dg-secret"
        assert request.url.params["model"] == "nova-3"
        assert request.url.params["diarize"] == "true"
        return httpx.Response(
            200,
            json={
                "results": {
                    "channels": [
                        {
                            "detected_language": "en",
                            "alternatives": [
                                {
                                    "words": [
                                        {
                                            "word": "hi",
                                            "punctuated_word": "Hi,",
                                            "start": 0.0,
                                            "end": 0.12,
                                            "speaker": 0,
                                        },
                                        {
                                            "word": "there",
                                            "punctuated_word": "there!",
                                            "start": 0.14,
                                            "end": 0.30,
                                            "speaker": 1,
                                        },
                                    ]
                                }
                            ],
                        }
                    ]
                }
            },
        )

    settings = Settings(_env_file=None, deepgram_api_key="dg-secret")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        tool = TranscribeTool(settings=settings, http_client=http)
        out = tool.run({"audio": sine_wav}, {"backend": "deepgram", "diarize": True}, tmp_path / "dg_out")
    finally:
        http.close()

    assert len(seen_requests) == 1
    assert out.data["backend"] == "deepgram"
    assert out.data["model"] == "nova-3"
    assert out.data["words"][0]["speaker"] == 0
    assert out.data["words"][1]["speaker"] == 1
    assert {p.name for p in out.files} == {"transcript.json", "transcript.srt", "transcript.vtt"}


# ---------------------------------------------------------------------------
# 4. TTSTool (wraps DeepgramTTS, FishAudioTTS, KokoroProcessTTS, EspeakTTS)
# ---------------------------------------------------------------------------


def test_tts_deepgram_and_fish_and_espeak(tmp_path: Path) -> None:
    wav_24k = _make_pcm_wav_bytes(0.30, rate=24000, freq_hz=330.0)

    def dg_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith("https://api.deepgram.com/v1/speak")
        assert request.headers["Authorization"] == "Token dg-key"
        return httpx.Response(200, content=wav_24k)

    dg_http = httpx.Client(transport=httpx.MockTransport(dg_handler))
    try:
        dg_tool = TTSTool(settings=Settings(_env_file=None, deepgram_api_key="dg-key"), http_client=dg_http)
        out_dg = dg_tool.run({}, {"text": "Hello from Deepgram.", "provider": "deepgram"}, tmp_path / "dg")
    finally:
        dg_http.close()

    assert out_dg.files == [tmp_path / "dg" / "speech.wav"]
    assert out_dg.files[0].is_file()
    assert out_dg.data["provider"] == "deepgram"
    assert out_dg.data["duration_ms"] >= 280

    # Fish Audio + mp3 output conversion via ffmpeg
    def fish_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.fish.audio/v1/tts"
        assert request.headers["Authorization"] == "Bearer fish-key"
        return httpx.Response(200, content=wav_24k)

    fish_http = httpx.Client(transport=httpx.MockTransport(fish_handler))
    try:
        fish_tool = TTSTool(settings=Settings(_env_file=None, fish_api_key="fish-key"), http_client=fish_http)
        out_fish = fish_tool.run(
            {},
            {"text": "Testing Fish Audio.", "provider": "fish_audio", "output_format": "mp3", "speed": 1.1},
            tmp_path / "fish",
        )
    finally:
        fish_http.close()

    assert out_fish.files == [tmp_path / "fish" / "speech.mp3"]
    assert out_fish.files[0].stat().st_size > 500
    assert out_fish.data["provider"] == "fish_audio"
    assert out_fish.data["format"] == "mp3"

    # Validation checks
    with pytest.raises(ToolInputError):
        dg_tool.validate({}, {"text": "   "})
    with pytest.raises(ToolInputError):
        dg_tool.validate({}, {"text": "ok", "speed": 5.0})

    # Real offline espeak-ng synthesis when installed
    if shutil.which("espeak-ng"):
        espeak_tool = TTSTool(settings=_blank_settings())
        out_es = espeak_tool.run({}, {"text": "Hello offline world", "provider": "espeak"}, tmp_path / "espeak")
        assert out_es.files[0].is_file()
        assert out_es.data["provider"] == "espeak"
        assert out_es.data["duration_ms"] > 100


# ---------------------------------------------------------------------------
# 5. VoiceConvertTool (OpenVoice v2 MIT, consent attestation & AI disclosure)
# ---------------------------------------------------------------------------


def test_voice_convert_requires_consent(sine_wav: Path) -> None:
    tool = VoiceConvertTool(settings=_blank_settings())
    assert tool.needs_consent is True
    assert tool.license == "MIT"

    # Missing consent_attestation
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"source_audio": sine_wav, "target_voice": sine_wav}, {})
    assert any(e["path"] == "params.consent_attestation" for e in exc.value.errors)

    # confirmed=False rejected
    bad_att = {**_valid_consent(), "confirmed": False}
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"source_audio": sine_wav, "target_voice": sine_wav}, {"consent_attestation": bad_att})
    assert any(e["path"] == "params.consent_attestation.confirmed" for e in exc.value.errors)

    # Invalid ISO date rejected
    bad_date = {**_valid_consent(), "attested_at": "not-a-timestamp"}
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"source_audio": sine_wav, "target_voice": sine_wav}, {"consent_attestation": bad_date})
    assert any(e["path"] == "params.consent_attestation.attested_at" for e in exc.value.errors)

    # Missing target_voice rejected
    with pytest.raises(ToolInputError) as exc:
        tool.validate({"source_audio": sine_wav}, {"consent_attestation": _valid_consent()})
    assert any(e["path"] == "inputs.target_voice" for e in exc.value.errors)


def test_voice_convert_stores_attestation_and_embeds_disclosure(
    sine_wav: Path, tmp_path: Path, allow_stub_downloads: None
) -> None:
    converted_wav = _make_pcm_wav_bytes(0.30, rate=24000, freq_hz=520.0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["input"]["audio"].startswith("data:audio/wav;base64,")
            assert body["input"]["reference_speaker"].startswith("data:audio/wav;base64,")
            return httpx.Response(
                200,
                json={
                    "id": "pred-vc-1",
                    "status": "succeeded",
                    "output": "https://replicate.delivery/openvoice/converted.wav",
                },
            )
        return httpx.Response(200, content=converted_wav)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ReplicateClient("r8-test", client=http, sleep=lambda _: None)
    try:
        tool = VoiceConvertTool(settings=_blank_settings(), replicate_client=client)
        out = tool.run(
            {"source_audio": sine_wav, "target_voice": sine_wav},
            {"consent_attestation": _valid_consent(), "tau": 0.35, "output_format": "wav"},
            tmp_path / "vc_wav",
        )
        out_m4a = tool.run(
            {"source_audio": sine_wav, "target_voice": sine_wav},
            {"consent_attestation": _valid_consent(), "output_format": "m4a"},
            tmp_path / "vc_m4a",
        )
    finally:
        http.close()

    audio_file, att_file = out.files
    assert audio_file.name == "converted.wav" and audio_file.is_file()
    assert att_file.name == "consent_attestation.json" and att_file.is_file()

    # Check stored attestation JSON
    stored = json.loads(att_file.read_text(encoding="utf-8"))
    assert stored["model"] == "openvoice-v2"
    assert stored["license"] == "MIT"
    assert stored["consent_attestation"]["subject_name"] == "Jane Speaker"
    assert stored["consent_attestation"]["confirmed"] is True
    assert len(stored["inputs_sha256"]["source_audio"]) == 64
    assert len(stored["output_sha256"]) == 64
    assert stored["ai_disclosure"]["synthetic"] is True
    assert "AI-generated voice conversion" in stored["ai_disclosure"]["disclosure"]

    # Check ToolOutput data
    assert out.data["consent_attestation"]["attested_by"] == "Connor O'Dea"
    assert out.data["ai_disclosure"]["synthetic"] is True
    assert out.data["duration_ms"] >= 280

    # Verify container-embedded AI disclosure metadata via ffprobe on both WAV and M4A!
    wav_tags = _ffprobe_tags(audio_file)
    assert "ai-generated" in wav_tags.get("comment", "").lower()
    m4a_tags = _ffprobe_tags(out_m4a.files[0])
    assert "ai-generated" in m4a_tags.get("comment", "").lower()


# ---------------------------------------------------------------------------
# 6. SfxGenerateTool (deterministic offline procedural SFX + optional fal.ai)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset", SFX_PRESETS)
def test_sfx_generate_all_presets_offline_and_audible(preset: str, tmp_path: Path) -> None:
    tool = SfxGenerateTool(settings=_blank_settings())
    assert tool.available() == (True, "")

    out = tool.run({}, {"preset": preset, "duration_s": 0.25}, tmp_path / preset)
    assert len(out.files) == 1
    wav_path = out.files[0]
    assert wav_path.name == f"sfx_{preset}.wav"
    assert wav_path.is_file()

    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 44100
        samples = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").astype(np.float64) / 32768.0

    rms = math.sqrt(float(np.mean(samples**2)))
    peak = float(np.max(np.abs(samples)))
    assert rms > 0.01, f"{preset} produced near-silent audio (rms={rms})"
    assert 0.5 <= peak <= 1.0, f"{preset} unexpected peak={peak}"
    assert abs(out.data["duration_ms"] - 250) <= 5
    assert out.data["backend"] == "procedural"
    assert out.data["preset"] == preset


def test_sfx_generate_deterministic_and_options(tmp_path: Path) -> None:
    tool = SfxGenerateTool(settings=_blank_settings())

    params = {
        "preset": "whoosh",
        "duration_s": 0.3,
        "pitch_hz": 640.0,
        "intensity": 0.85,
        "direction": "in",
        "channels": 2,
        "sample_rate": 48000,
    }
    out_a = tool.run({}, params, tmp_path / "run_a")
    out_b = tool.run({}, params, tmp_path / "run_b")
    assert out_a.files[0].read_bytes() == out_b.files[0].read_bytes()
    assert out_a.data["sha256"] == out_b.data["sha256"]
    assert out_a.data["channels"] == 2
    assert out_a.data["sample_rate"] == 48000

    # Different seed produces different audio bytes
    out_c = tool.run({}, {**params, "seed": 999}, tmp_path / "run_c")
    assert out_c.files[0].read_bytes() != out_a.files[0].read_bytes()

    # Typewriter with explicit count and mp3 output
    out_tw = tool.run(
        {},
        {"preset": "typewriter", "duration_s": 0.6, "count": 5, "output_format": "mp3"},
        tmp_path / "tw",
    )
    assert out_tw.files[0].name == "sfx_typewriter.mp3"
    assert out_tw.files[0].stat().st_size > 500

    # Validation checks
    with pytest.raises(ToolInputError):
        tool.validate({}, {})  # missing preset for procedural
    with pytest.raises(ToolInputError):
        tool.validate({}, {"backend": "fal"})  # missing prompt for fal
    with pytest.raises(ToolInputError):
        tool.validate({}, {"preset": "laser"})  # unknown preset


def test_sfx_generate_optional_fal_commercial(tmp_path: Path, allow_stub_downloads: None) -> None:
    wav_bytes = _make_pcm_wav_bytes(0.4, rate=44100, freq_hz=200.0)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == "https://queue.fal.run/fal-ai/elevenlabs/sound-effects/v2":
            body = json.loads(request.content)
            assert body["text"] == "heavy wooden door slam"
            return httpx.Response(
                200,
                json={
                    "request_id": "sfx-1",
                    "status_url": "https://queue.fal.run/requests/sfx-1/status",
                    "response_url": "https://queue.fal.run/requests/sfx-1",
                },
            )
        if url == "https://queue.fal.run/requests/sfx-1/status":
            return httpx.Response(200, json={"status": "COMPLETED"})
        if url == "https://queue.fal.run/requests/sfx-1":
            return httpx.Response(200, json={"audio": {"url": "https://media.fal.run/sfx.wav"}})
        if url == "https://media.fal.run/sfx.wav":
            return httpx.Response(200, content=wav_bytes)
        raise AssertionError(f"unexpected request: {request.method} {url}")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    fal = FalClient("fal-test", client=http, sleep=lambda _: None)
    try:
        tool = SfxGenerateTool(settings=_blank_settings(), fal_client=fal)
        out = tool.run(
            {},
            {"backend": "fal", "prompt": "heavy wooden door slam", "duration_s": 0.4},
            tmp_path / "fal_sfx",
        )
    finally:
        http.close()

    assert out.files == [tmp_path / "fal_sfx" / "sfx.wav"]
    assert out.files[0].is_file()
    assert out.data["backend"] == "fal"
    assert out.data["duration_ms"] >= 380
