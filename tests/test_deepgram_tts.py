"""Deepgram Aura TTS and the Fish Audio -> Deepgram backup chain. Requests go to a fake transport: no paid calls."""

import io
import json
import wave

import httpx
import pytest

from video_studio.config import Settings
from video_studio.pipeline import _tts_factory, build_providers, tts_provenance
from video_studio.providers.base import ProviderError
from video_studio.providers.deepgram_tts import DEFAULT_MODEL, DeepgramTTS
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


def router(fish, deepgram, calls):
    """A fake network: each host answers with the given handler (a status code or a Response factory)."""

    def handle(request):
        host = request.url.host
        calls.append(host)
        answer = fish if host == "api.fish.audio" else deepgram
        return answer(request) if callable(answer) else httpx.Response(answer, content=b"error")

    return httpx.MockTransport(handle)


def ok(request):
    return httpx.Response(200, content=wav_data())


def chain(tmp_path, fish, deepgram, calls):
    transport = router(fish, deepgram, calls)
    backup = DeepgramTTS("dg-key", client=httpx.Client(transport=transport))
    return FishAudioTTS("fish-key", client=httpx.Client(transport=transport), backup=backup)


def test_deepgram_request_uses_speak_endpoint_token_and_wav(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, content=wav_data())

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        out = DeepgramTTS("dg-key", speed=1.25, client=client).synthesize("Hello there.", tmp_path / "a.wav")

    request = requests[0]
    assert request.url.host == "api.deepgram.com" and request.url.path == "/v1/speak"
    assert request.url.params["model"] == DEFAULT_MODEL == "aura-2-thalia-en"
    assert request.url.params["encoding"] == "linear16"
    assert request.url.params["container"] == "wav"
    assert request.url.params["sample_rate"] == "24000"
    assert request.url.params["speed"] == "1.25"
    assert request.headers["authorization"] == "Token dg-key"
    assert json.loads(request.content) == {"text": "Hello there."}
    with wave.open(str(out), "rb") as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 24000)


def test_deepgram_refuses_bad_model_and_missing_key_before_request(tmp_path):
    calls = []
    transport = router(ok, ok, calls)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ProviderError):
            DeepgramTTS("dg-key", model="../../evil", client=client).synthesize("Hi.", tmp_path / "a.wav")
        with pytest.raises(ProviderError):
            DeepgramTTS("", client=client).synthesize("Hi.", tmp_path / "a.wav")
    assert calls == []


def test_fish_works_and_deepgram_is_not_called(tmp_path):
    calls = []
    tts = chain(tmp_path, ok, ok, calls)
    tts.synthesize("Hello.", tmp_path / "a.wav")
    assert calls == ["api.fish.audio"]
    assert tts.active.name == "fish_audio"
    assert tts_provenance(tts)["engine"] == "fish_audio"


def test_fish_failure_is_retried_once_then_deepgram_takes_over(tmp_path):
    calls = []
    tts = chain(tmp_path, 500, ok, calls)
    tts.synthesize("Hello.", tmp_path / "a.wav")
    assert calls == ["api.fish.audio", "api.fish.audio", "api.deepgram.com"]
    assert tts_provenance(tts)["engine"] == "deepgram"
    assert tts_provenance(tts)["voice"] == DEFAULT_MODEL

    # The rest of the same job stays on Deepgram: one job never mixes two voices.
    calls.clear()
    tts.synthesize("Second line.", tmp_path / "b.wav")
    assert calls == ["api.deepgram.com"]


def test_fish_retry_that_succeeds_never_calls_deepgram(tmp_path):
    calls = []
    attempts = iter([500, 200])

    def flaky(request):
        status = next(attempts)
        return httpx.Response(status, content=wav_data()) if status == 200 else httpx.Response(status)

    tts = chain(tmp_path, flaky, ok, calls)
    tts.synthesize("Hello.", tmp_path / "a.wav")
    assert calls == ["api.fish.audio", "api.fish.audio"]
    assert tts.active.name == "fish_audio"


def test_both_services_failing_gives_one_plain_error_and_no_robot_voice(tmp_path):
    calls = []
    tts = chain(tmp_path, 500, 503, calls)
    with pytest.raises(ProviderError) as error:
        tts.synthesize("Hello.", tmp_path / "a.wav")
    message = str(error.value)
    assert "voice-over could not be made" in message
    assert "try again" in message.lower()
    assert "espeak" not in message.lower() and "kokoro" not in message.lower()
    assert not error.value.retryable
    assert not (tmp_path / "a.wav").exists()
    assert calls == ["api.fish.audio", "api.fish.audio", "api.deepgram.com"]


def test_invalid_text_is_not_sent_to_the_backup(tmp_path):
    calls = []
    tts = chain(tmp_path, ok, ok, calls)
    with pytest.raises(ProviderError):
        tts.synthesize("   ", tmp_path / "a.wav")
    assert calls == []


def test_fish_without_backup_fails_plainly_after_one_retry(tmp_path):
    calls = []
    transport = router(500, ok, calls)
    tts = FishAudioTTS("fish-key", client=httpx.Client(transport=transport))
    with pytest.raises(ProviderError) as error:
        tts.synthesize("Hello.", tmp_path / "a.wav")
    assert "voice-over could not be made" in str(error.value)
    assert calls == ["api.fish.audio", "api.fish.audio"]


def test_deepgram_is_the_primary_when_chosen_alone(tmp_path):
    tts = build_providers(Settings(tts_provider="deepgram", deepgram_api_key="dg-key")).tts
    assert isinstance(tts, DeepgramTTS)
    assert tts.model == DEFAULT_MODEL
    assert _tts_factory(Settings(tts_provider="deepgram", deepgram_api_key="dg-key"))(None, 1.0).name == "deepgram"


def test_deepgram_without_key_is_a_plain_config_error():
    with pytest.raises(ProviderError) as error:
        build_providers(Settings(tts_provider="deepgram"))
    assert "VS_DEEPGRAM_API_KEY" in str(error.value)


def test_fish_pipeline_gets_deepgram_as_backup_only_when_its_key_is_set():
    with_backup = build_providers(
        Settings(tts_provider="fish_audio", fish_api_key="fish-key", deepgram_api_key="dg-key")
    ).tts
    assert isinstance(with_backup.backup, DeepgramTTS)
    assert with_backup.backup.model == DEFAULT_MODEL
    no_backup = build_providers(Settings(tts_provider="fish_audio", fish_api_key="fish-key")).tts
    assert no_backup.backup is None


def test_explicit_espeak_still_works_and_never_falls_back_to_it():
    assert isinstance(build_providers(Settings(tts_provider="espeak")).tts, EspeakTTS)


def test_backup_model_is_configurable():
    settings = Settings(
        tts_provider="fish_audio", fish_api_key="k", deepgram_api_key="d", deepgram_tts_model="aura-2-orion-en"
    )
    assert build_providers(settings).tts.backup.model == "aura-2-orion-en"


def test_director_voice_records_the_service_that_narrated(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace

    from video_studio.director import shots
    from video_studio.director import voice as director_voice

    settings = Settings(tts_provider="fish_audio", fish_api_key="fish-key", deepgram_api_key="dg-key")
    script = SimpleNamespace(lines=[SimpleNamespace(spoken="Hello", beat="intro")])
    monkeypatch.setattr(shots, "final_script", lambda _: script)
    monkeypatch.setattr(director_voice, "trim", lambda src, dst: shutil.copyfile(src, dst))
    monkeypatch.setattr(director_voice, "_ffmpeg", lambda args: shutil.copyfile(args[1], args[-1]))
    monkeypatch.setattr(director_voice, "integrated_loudness", lambda _: -16.0)
    monkeypatch.setattr(director_voice, "wav_ms", lambda _: 500)
    transport = router(500, ok, [])

    real_fish = FishAudioTTS.__init__

    def with_fake_network(self, api_key, **kw):
        kw["client"] = httpx.Client(transport=transport)
        real_fish(self, api_key, **kw)
        self.backup = DeepgramTTS("dg-key", client=httpx.Client(transport=transport))

    monkeypatch.setattr(FishAudioTTS, "__init__", with_fake_network)
    ctx = SimpleNamespace(
        settings=settings,
        deps=SimpleNamespace(voice=None, tts=_tts_factory(settings)),
        template=SimpleNamespace(tts_words_per_minute=150),
        artifacts={},
        job_dir=tmp_path,
        note=lambda *_: None,
    )
    artifact = director_voice.run_voice(ctx, "")
    assert artifact.engine == "deepgram"
