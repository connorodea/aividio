"""Fish Audio Speak v1 TTS adapter. No account settings or runtime routing live here."""

import logging
import math
from pathlib import Path

import httpx

from video_studio.providers.base import ProviderError, TTSProvider
from video_studio.providers.wav import save_wav_response

log = logging.getLogger(__name__)

SPEAK_URL = "https://api.fish.audio/v1/tts"
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MODELS = frozenset({"s1", "s2-pro", "s2.1-pro", "s2.1-pro-free", "drama-3"})


class FishBusyError(ProviderError):
    """Fish answered 5xx or 429: nothing was generated, so one retry is safe. A lost response is not one of these:
    it may already have been billed, so it is never retried."""

    def __init__(self, status: int) -> None:
        super().__init__(f"fish audio: HTTP {status}", retryable=False)


class FishAudioTTS:
    """Generate a mono, 16-bit WAV with an optional voice reference.

    The default model is Fish Audio's free developer tier. Choosing another model
    is explicit: the API otherwise falls back silently to a paid model.

    With a `backup` (Deepgram in the server wiring), a failed Fish request is retried once and then the
    backup narrates. The switch is sticky for this object, so one job never mixes two voices. Bad input
    (empty text, bad settings) fails at once and is never sent to the backup.
    """

    name = "fish_audio"

    def __init__(
        self,
        api_key: str,
        *,
        voice: str | None = None,
        model: str = "s2.1-pro-free",
        speed: float = 1.0,
        client=None,
        backup: TTSProvider | None = None,
    ):
        self._api_key = api_key
        self.voice = voice
        self.model = model
        self.speed = speed
        self._client = client
        self.backup = backup
        self._on_backup = False

    @property
    def active(self) -> TTSProvider:
        """The service that narrates now: Fish, or the backup once Fish has failed for this job."""
        return self.backup if self._on_backup and self.backup is not None else self

    def synthesize(self, text: str, out_path: Path) -> Path:
        self._check_request(text)
        if self._on_backup and self.backup is not None:
            return self.backup.synthesize(text, out_path)
        try:
            return self._speak_with_retry(text, out_path)
        except ProviderError as primary:
            if self.backup is None:
                # The reason stays in the message (it says whether a retry could have billed twice).
                raise ProviderError(
                    f"The voice-over could not be made: {primary}. "
                    "Try again in a few minutes, or check the Fish Audio key in the server settings.",
                    retryable=primary.retryable,
                ) from primary
            log.warning("fish audio failed (%s); using the backup voice", primary)
        self._on_backup = True
        try:
            return self.backup.synthesize(text, out_path)
        except ProviderError as exc:
            log.warning("backup voice failed too (%s)", exc)
            raise ProviderError(
                "The voice-over could not be made because both voice services failed; "
                "try again in a few minutes, or check the voice keys in the server settings.",
                retryable=False,
            ) from exc

    def _speak_with_retry(self, text: str, out_path: Path) -> Path:
        try:
            return self._speak(text, out_path)
        except FishBusyError:
            return self._speak(text, out_path)

    def _check_request(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("fish audio: refusing to synthesize empty text", retryable=False)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ProviderError("fish audio: text is not valid Unicode", retryable=False) from exc
        if not self._api_key:
            raise ProviderError("fish audio: API key is not set", retryable=False)
        if self.voice is not None and (
            not isinstance(self.voice, str)
            or not self.voice
            or len(self.voice) > 128
            or not self.voice.isprintable()
            or any(char.isspace() for char in self.voice)
        ):
            raise ProviderError("fish audio: invalid voice reference ID", retryable=False)
        if not isinstance(self.model, str) or self.model not in MODELS:
            raise ProviderError("fish audio: unsupported model", retryable=False)
        if (
            isinstance(self.speed, bool)
            or not isinstance(self.speed, (float, int))
            or not math.isfinite(self.speed)
            or not 0.5 <= self.speed <= 2.0
        ):
            raise ProviderError("fish audio: speed must be between 0.5 and 2.0", retryable=False)

    def _speak(self, text: str, out_path: Path) -> Path:
        body = {"text": text, "format": "wav", "sample_rate": 24000, "prosody": {"speed": self.speed}}
        if self.voice is not None:
            body["reference_id"] = self.voice
        client = self._client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=False)
        data = bytearray()
        try:
            with client.stream(
                "POST",
                SPEAK_URL,
                headers={"Authorization": f"Bearer {self._api_key}", "model": self.model},
                json=body,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    if response.status_code >= 500 or response.status_code == 429:
                        raise FishBusyError(response.status_code)
                    raise ProviderError(f"fish audio: HTTP {response.status_code}", retryable=False)
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                        raise ProviderError("fish audio: audio response too large", retryable=False)
                    data.extend(chunk)
        except httpx.HTTPError as exc:
            raise ProviderError("fish audio: request failed; billing outcome may be unknown", retryable=False) from exc
        finally:
            if self._client is None:
                client.close()
        return save_wav_response(data, out_path, "fish audio")
