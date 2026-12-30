"""Fish Audio Speak v1 TTS adapter. No account settings or runtime routing live here."""

import logging
import math
from pathlib import Path
from uuid import UUID

import httpx

from video_studio.config import Settings
from video_studio.providers.base import ProviderError, TTSProvider
from video_studio.providers.wav import save_wav_response

log = logging.getLogger(__name__)

SPEAK_URL = "https://api.fish.audio/v1/tts"
MODELS_URL = "https://api.fish.audio/model"
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MODELS = frozenset({"s1", "s2-pro", "s2.1-pro", "s2.1-pro-free", "s3-pro-free", "drama-3"})
FISH_VOICE_PREFIX = "fish:"


def fish_voice_id_of(voice: str | None) -> str | None:
    """Strip an optional ``fish:`` namespace prefix from a voice reference ID."""
    if voice is None:
        return None
    if not isinstance(voice, str):
        return voice
    if voice.startswith(FISH_VOICE_PREFIX):
        return voice[len(FISH_VOICE_PREFIX) :]
    return voice


def fish_catalog(settings: Settings, tenant_id: object | None = None) -> dict[str, str]:
    """Server-published voices and the operator's verified bindings for this tenant."""
    if isinstance(tenant_id, str):
        try:
            tenant_id = UUID(tenant_id)
        except ValueError:
            tenant_id = None
    private = settings.fish_audio_tenant_voices.get(tenant_id, {}) if isinstance(tenant_id, UUID) else {}
    return settings.fish_audio_public_voices | private


def approved_fish_refs(settings: Settings, tenant_id: object | None = None) -> set[str]:
    """Every Fish reference this tenant may name: the server default, public voices and its own bindings."""
    default = fish_voice_id_of(settings.fish_audio_voice.strip())
    return set(fish_catalog(settings, tenant_id)) | ({default} if default else set())


def approved_fish_voice(settings: Settings, voice: str | None, tenant_id: object | None = None) -> str | None:
    default = fish_voice_id_of(settings.fish_audio_voice.strip()) or None
    if voice is None:
        return default
    ref = fish_voice_id_of(voice)
    if isinstance(ref, str) and ref in approved_fish_refs(settings, tenant_id):
        return ref
    raise ProviderError("Fish Audio voice is not approved for this tenant", retryable=False)


def resolve_fish_voice(channel_voice: str | None, fallback_voice: str | None) -> str | None:
    """Resolve the effective Fish Audio reference ID: explicit override first, then server fallback.

    Kokoro voice IDs (e.g. ``af_heart``) and non-``fish:`` prefixed voices are never forwarded as Fish
    reference IDs; they fall back to ``fallback_voice``.
    """
    if isinstance(channel_voice, str) and channel_voice.strip():
        raw = channel_voice.strip()
        if raw.startswith(FISH_VOICE_PREFIX):
            chosen = raw[len(FISH_VOICE_PREFIX) :].strip()
            if chosen:
                return chosen
        else:
            from video_studio.voices import parse_voice_id

            if ":" in raw or parse_voice_id(raw) is not None:
                log.warning("ignoring non-fish voice %r on fish_audio provider; using server default", raw)
            else:
                return raw
    fallback = fish_voice_id_of(fallback_voice) if fallback_voice is not None else None
    return fallback.strip() if isinstance(fallback, str) and fallback.strip() else None


def list_licensed_voices(
    api_key: str,
    *,
    page_size: int = 50,
    licensed: bool = True,
    client: httpx.Client | None = None,
) -> list[dict[str, object]]:
    """List public licensed Fish Audio models suitable for commercial narration."""
    if not api_key or not api_key.strip():
        raise ProviderError("fish audio: API key is not set", retryable=False)
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise ProviderError("fish audio: page_size must be between 1 and 100", retryable=False)
    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=False)
    try:
        response = http.get(
            MODELS_URL,
            params={"licensed": "true" if licensed else "false", "page_size": page_size},
            headers={"Authorization": f"Bearer {api_key.strip()}"},
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise ProviderError("fish audio: voice listing request failed", retryable=True) from exc
    finally:
        if owns_client:
            http.close()

    if response.status_code != 200:
        retryable = response.status_code == 429 or response.status_code >= 500
        raise ProviderError(f"fish audio: HTTP {response.status_code}", retryable=retryable)
    try:
        payload = response.json()
        items = payload["items"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ProviderError("fish audio: returned an invalid voice list", retryable=False) from exc
    if not isinstance(items, list):
        raise ProviderError("fish audio: returned an invalid voice list", retryable=False)

    voices: list[dict[str, object]] = []
    for item in items:
        if (
            isinstance(item, dict)
            and isinstance(item.get("_id"), str)
            and isinstance(item.get("title"), str)
            and item["_id"]
            and item["title"]
        ):
            voices.append(
                {
                    "voice_id": item["_id"],
                    "name": item["title"],
                    "provider": "fish_audio",
                    "licensed": bool(licensed),
                }
            )
    return voices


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
        self.voice = (
            fish_voice_id_of(voice) if isinstance(voice, str) and voice.startswith(FISH_VOICE_PREFIX) else voice
        )
        self.model = model
        self.speed = speed
        self._client = client
        self.backup = backup
        self._on_backup = False

    def list_voices(self, *, page_size: int = 50, licensed: bool = True) -> list[dict[str, object]]:
        """List licensed voice models from Fish Audio's public catalog."""
        return list_licensed_voices(
            self._api_key,
            page_size=page_size,
            licensed=licensed,
            client=self._client,
        )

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
