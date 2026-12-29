"""Fish Audio request and WAV contract tests with no network calls."""

import io
import json
import shutil
import wave
from types import SimpleNamespace

import httpx
import pytest

from video_studio.config import Settings
from video_studio.director import voice as director_voice
from video_studio.director.models import Voice
from video_studio.director.voice import voice_for
from video_studio.pipeline import _tts_factory, build_providers
from video_studio.providers.base import ProviderError
from video_studio.providers.fish_audio_tts import FishAudioTTS
from video_studio.providers.offline import EspeakTTS


def wav_data():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b"\x00\x00" * 240)
    return buffer.getvalue()


def test_request_carries_model_voice_speed_and_writes_wav(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, content=wav_data())

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = FishAudioTTS("test-key", voice="voice-reference", speed=1.1, client=client)
        output = provider.synthesize("Hello.", tmp_path / "audio.wav")

    request = requests[0]
    assert str(request.url) == "https://api.fish.audio/v1/tts"
    assert request.headers["model"] == "s2.1-pro-free"
    assert request.headers["authorization"] == "Bearer test-key"
    assert json.loads(request.content) == {
        "text": "Hello.",
        "reference_id": "voice-reference",
        "format": "wav",
        "sample_rate": 24000,
        "prosody": {"speed": 1.1},
    }
    with wave.open(str(output), "rb") as audio:
        audio_info = audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getnframes()
        assert audio_info == (1, 2, 24000, 240)


def test_default_voice_omits_reference_id(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, content=wav_data())

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        FishAudioTTS("test-key", client=client).synthesize("Hello.", tmp_path / "audio.wav")
    assert "reference_id" not in json.loads(requests[0].content)


def test_both_narration_paths_use_fish_settings_and_selected_voice():
    settings = Settings(
        tts_provider="fish_audio",
        fish_api_key="test-key",
        fish_audio_voice="default-voice",
        fish_audio_public_voices={"chosen-voice": "Chosen"},
    )
    main_tts = build_providers(settings, voice="chosen-voice", speed=1.2).tts
    director_tts = _tts_factory(settings)("chosen-voice", 1.2)
    for tts in (main_tts, director_tts):
        assert isinstance(tts, FishAudioTTS)
        assert (tts.voice, tts.model, tts.speed) == ("chosen-voice", "s2.1-pro-free", 1.2)
    assert build_providers(settings).tts.voice == "default-voice"
    assert _tts_factory(settings)(None, 1.0).voice == "default-voice"


def test_fish_defaults_and_invalid_config():
    assert isinstance(build_providers(Settings()).tts, EspeakTTS)
    settings = Settings(tts_provider="fish_audio", fish_api_key="test-key")
    assert build_providers(settings).tts.voice is None
    assert _tts_factory(settings)(None, 1.0).voice is None

    class Ctx:
        class deps:
            voice = None

        template = None

    ctx = Ctx()
    ctx.settings = settings
    assert voice_for(ctx) is None
    artifact = Voice(voice=None, speed=1.0, wpm=150, loudness_lufs=-16, file="audio.wav", sha256="a", lines=[])
    assert Voice.model_validate_json(artifact.model_dump_json()).voice is None
    for invalid in (
        Settings(tts_provider="fish_audio"),
        Settings(tts_provider="fish_audio", fish_api_key="test-key", fish_audio_tts_model="bad-model"),
    ):
        with pytest.raises(ProviderError):
            build_providers(invalid)
        with pytest.raises(ProviderError):
            _tts_factory(invalid)(None, 1.0)


def test_director_voice_stage_with_fish_default_is_offline(tmp_path, monkeypatch):
    from video_studio.director import shots

    settings = Settings(tts_provider="fish_audio", fish_api_key="test-key")
    calls = []

    def synthesize(self, text, path):
        calls.append((self.voice, text))
        path.write_bytes(wav_data())
        return path

    monkeypatch.setattr(FishAudioTTS, "synthesize", synthesize)
    script = SimpleNamespace(lines=[SimpleNamespace(spoken="Hello", beat="intro")])
    monkeypatch.setattr(shots, "final_script", lambda _: script)
    monkeypatch.setattr(director_voice, "trim", lambda src, dst: shutil.copyfile(src, dst))
    monkeypatch.setattr(director_voice, "_ffmpeg", lambda args: shutil.copyfile(args[1], args[-1]))
    monkeypatch.setattr(director_voice, "integrated_loudness", lambda _: -16.0)
    ctx = SimpleNamespace(
        settings=settings,
        deps=SimpleNamespace(voice=None, tts=_tts_factory(settings)),
        template=SimpleNamespace(tts_words_per_minute=150),
        artifacts={},
        job_dir=tmp_path,
        note=lambda *_: None,
    )
    artifact = director_voice.run_voice(ctx, "")
    assert artifact.voice is None
    assert calls == [(None, "Hello")]
    assert (tmp_path / artifact.file).is_file()


def test_fish_key_environment_is_loaded_without_repr(monkeypatch):
    monkeypatch.setenv("VS_FISH_API_KEY", "test-only-secret")
    settings = Settings(_env_file=None)
    assert settings.fish_api_key == "test-only-secret"
    assert "test-only-secret" not in repr(settings)


@pytest.mark.parametrize(
    "key,voice,model,speed,text",
    [
        ("", "voice", "s2.1-pro-free", 1.0, "Hello"),
        ("key", "", "s2.1-pro-free", 1.0, "Hello"),
        ("key", "invalid id", "s2.1-pro-free", 1.0, "Hello"),
        ("key", "voice", "s2.1-pro-free", True, "Hello"),
        ("key", "voice", "misspelled-paid-fallback", 1.0, "Hello"),
        ("key", "voice", "s2.1-pro-free", float("nan"), "Hello"),
        ("key", "voice", "s2.1-pro-free", 2.1, "Hello"),
        ("key", "voice", "s2.1-pro-free", 1.0, " "),
    ],
)
def test_invalid_input_refused_before_network(tmp_path, key, voice, model, speed, text):
    def no_network(request):
        raise AssertionError("unexpected request")

    with httpx.Client(transport=httpx.MockTransport(no_network)) as client:
        provider = FishAudioTTS(key, voice=voice, model=model, speed=speed, client=client)
        with pytest.raises(ProviderError):
            provider.synthesize(text, tmp_path / "audio.wav")


@pytest.mark.parametrize("status,data", [(200, b"not a wav"), (200, wav_data()[:-4]), (401, b"secret error body")])
def test_invalid_response_leaves_existing_output_unchanged(tmp_path, status, data):
    output = tmp_path / "audio.wav"
    output.write_bytes(b"existing")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, content=data))) as client:
        provider = FishAudioTTS("test-key", voice="voice", client=client)
        with pytest.raises(ProviderError) as exc:
            provider.synthesize("Hello", output)
    assert "test-key" not in str(exc.value)
    assert "secret error body" not in str(exc.value)
    assert output.read_bytes() == b"existing"


def test_lost_response_is_not_retried(tmp_path):
    def fail(request):
        raise httpx.ReadTimeout("timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        provider = FishAudioTTS("test-key", voice="voice", client=client)
        with pytest.raises(ProviderError, match="billing outcome may be unknown") as exc:
            provider.synthesize("Hello", tmp_path / "audio.wav")
    assert not exc.value.retryable


def _sentinel_streamed_wav(pcm: bytes) -> bytes:
    """Build a 44-byte WAV header using Fish's streaming sentinel sizes."""
    fmt_body = (
        (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (24000).to_bytes(4, "little")
        + (48000).to_bytes(4, "little")
        + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
    )
    return (
        b"RIFF"
        + (0xFFFFFF24).to_bytes(4, "little")
        + b"WAVE"
        + b"fmt "
        + (16).to_bytes(4, "little")
        + fmt_body
        + b"data"
        + (0xFFFFFF00).to_bytes(4, "little")
        + pcm
    )


def test_streamed_sentinel_wav_is_accepted_with_finite_length(tmp_path):
    pcm = b"\x01\x00" * 240
    payload = _sentinel_streamed_wav(pcm)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    with httpx.Client(transport=transport) as client:
        provider = FishAudioTTS("test-key", voice="voice", client=client)
        output = provider.synthesize("Hello", tmp_path / "audio.wav")

    written = output.read_bytes()
    assert len(written) == 44 + len(pcm)
    assert int.from_bytes(written[4:8], "little") == len(written) - 8
    assert int.from_bytes(written[40:44], "little") == len(pcm)
    with wave.open(io.BytesIO(written), "rb") as audio:
        audio_info = audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getnframes()
        assert audio_info == (1, 2, 24000, 240)


@pytest.mark.parametrize("pcm", [b"", b"\x00" * 3], ids=["empty", "odd"])
def test_invalid_streamed_sentinel_payload_leaves_existing_output_unchanged(tmp_path, pcm):
    output = tmp_path / "audio.wav"
    output.write_bytes(b"existing")
    payload = _sentinel_streamed_wav(pcm)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    with httpx.Client(transport=transport) as client:
        provider = FishAudioTTS("test-key", voice="voice", client=client)
        with pytest.raises(ProviderError, match="invalid WAV response") as exc:
            provider.synthesize("Hello", output)
    assert not exc.value.retryable
    assert output.read_bytes() == b"existing"
