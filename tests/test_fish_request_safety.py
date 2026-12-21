"""Fish Audio refuses unsafe request inputs and untrusted redirects."""

import httpx
import pytest

from video_studio.providers.base import ProviderError
from video_studio.providers.fish_audio_tts import FishAudioTTS


@pytest.mark.parametrize("text", ["\ud800", "hello\udfff"])
def test_invalid_unicode_is_rejected_before_request(tmp_path, text):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ProviderError) as error:
            FishAudioTTS("test-key", client=client).synthesize(text, tmp_path / "audio.wav")
    assert not error.value.retryable
    assert not requests


@pytest.mark.parametrize("model", [["s1"], {"model": "s1"}])
def test_unhashable_model_is_rejected_before_request(tmp_path, model):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ProviderError) as error:
            FishAudioTTS("test-key", model=model, client=client).synthesize("Hello", tmp_path / "audio.wav")
    assert not error.value.retryable
    assert not requests


@pytest.mark.parametrize("status", [302, 307])
def test_injected_redirect_following_client_does_not_follow(tmp_path, status):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "http://127.0.0.1/private"})

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        with pytest.raises(ProviderError):
            FishAudioTTS("test-key", client=client).synthesize("Hello", tmp_path / "audio.wav")
    assert len(requests) == 1
    assert not (tmp_path / "audio.wav").exists()
