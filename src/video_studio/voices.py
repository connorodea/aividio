"""Kokoro voice catalogue, read from the installed voices file, and cached per-voice audio previews.

Language and gender come from the Kokoro v1.0 voice-id convention: `<language><gender>_<name>`, where the first
letter is the language and the second is `f` (female) or `m` (male), e.g. `bf_emma` is a British English female
voice. Source: hexgrad/Kokoro-82M VOICES.md (https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md). The
espeak language codes passed to the sidecar are the ones kokoro-onnx accepts for each language. Voice ids that do not
follow the convention are not listed, because the sidecar would not know how to phonemize text for them.
"""

import logging
import os
import re
import threading
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

from video_studio.config import Settings
from video_studio.providers.base import ProviderError

log = logging.getLogger(__name__)

MIN_SPEED = 0.7
MAX_SPEED = 1.3
VOICE_ID = re.compile(r"^[a-z][fm]_[a-z0-9]{1,40}$")

# First letter of a voice id -> (espeak language code for the sidecar, English name of the language).
LANGUAGES = {
    "a": ("en-us", "American English"),
    "b": ("en-gb", "British English"),
    "e": ("es", "Spanish"),
    "f": ("fr-fr", "French"),
    "h": ("hi", "Hindi"),
    "i": ("it", "Italian"),
    "j": ("ja", "Japanese"),
    "p": ("pt-br", "Brazilian Portuguese"),
    "z": ("cmn", "Mandarin Chinese"),
}
GENDERS = {"f": "female", "m": "male"}

# One short line per language, so a preview sounds like the voice reading its own language.
PREVIEW_TEXT = {
    "en-us": "Hi! This is how I sound narrating your video.",
    "en-gb": "Hello! This is how I sound narrating your video.",
    "es": "¡Hola! Así sueno narrando tu video.",
    "fr-fr": "Bonjour ! Voici ma voix pour raconter votre vidéo.",
    "hi": "नमस्ते! आपके वीडियो में मेरी आवाज़ ऐसी लगेगी।",
    "it": "Ciao! Ecco come suono mentre racconto il tuo video.",
    "ja": "こんにちは。これが動画のナレーションの声です。",
    "pt-br": "Olá! É assim que eu soo narrando o seu vídeo.",
    "cmn": "你好！这就是我为你的视频配音的声音。",
}


@dataclass(frozen=True)
class Voice:
    id: str
    name: str
    language: str  # espeak code, e.g. "en-gb"
    language_name: str
    gender: str  # "female" | "male"

    def to_dict(self) -> dict:
        return {**asdict(self), "preview_url": f"/v1/voices/{self.id}/preview"}


def parse_voice_id(voice_id: str) -> Voice | None:
    """The voice for a Kokoro voice id, or None when the id does not follow the naming convention."""
    if not VOICE_ID.match(voice_id) or voice_id[0] not in LANGUAGES:
        return None
    lang, lang_name = LANGUAGES[voice_id[0]]
    return Voice(voice_id, voice_id[3:].capitalize(), lang, lang_name, GENDERS[voice_id[1]])


def language_for(voice_id: str, default: str = "en-us") -> str:
    v = parse_voice_id(voice_id)
    return v.language if v else default


_CACHE: dict[tuple[str, int, int], list[Voice]] = {}


def read_voices_file(path: Path) -> list[Voice]:
    """Voices stored in a kokoro voices-v1.0.bin (a NumPy .npz, i.e. a zip of `<voice>.npy` arrays), sorted by id.

    Read with zipfile so the API needs neither numpy nor the GPL-licensed engine. Cached per (path, mtime, size)."""
    st = path.stat()
    key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    if key not in _CACHE:
        try:
            with zipfile.ZipFile(path) as z:
                names = [n[:-4] for n in z.namelist() if n.endswith(".npy") and "/" not in n]
        except zipfile.BadZipFile as exc:
            raise ProviderError(f"kokoro voices file is not a valid archive: {path}", retryable=False) from exc
        _CACHE.clear()
        _CACHE[key] = sorted((v for n in names if (v := parse_voice_id(n))), key=lambda v: v.id)
    return _CACHE[key]


# Shared regex for API & channel voice identifiers across Kokoro, Voicebox, custom, Fish, OpenAI,
# ElevenLabs, fal, and Replicate.
VOICE_ID_PATTERN = (
    r"^("
    r"[a-z][fm]_[a-z0-9]+"
    r"|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
    r"|custom:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|fish:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
    r"|elevenlabs:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
    r"|openai:(?:alloy|ash|ballad|coral|echo|fable|onyx|nova|sage|shimmer|verse)"
    r"|(?:alloy|ash|ballad|coral|echo|fable|onyx|nova|sage|shimmer|verse)"
    r"|(?:fal|replicate):[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
    r")$"
)
_FISH_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_ELEVENLABS_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_HOSTED_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def installed(settings: Settings) -> list[Voice]:
    """Voices a job can choose. Empty unless the server narrates with Kokoro and its voices file is present."""
    if settings.tts_provider != "kokoro":
        return []
    path = settings.kokoro_voices
    if not path.is_file():
        log.warning("kokoro voices file not found: %s", path)
        return []
    return read_voices_file(path)


def provider_voices(settings: Settings) -> tuple[list[dict[str, object]], str | None]:
    """Server-level shared public voices for the configured `settings.tts_provider`.

    Never lists remote account-level voices (such as ElevenLabs or Fish Audio account voices) to prevent
    exposing one tenant's private cloned voices to other tenants; private voices are listed strictly through
    tenant-owned `custom:<uuid>` Voice Studio records and tenant-owned Voicebox connections.
    """
    if settings.tts_provider == "kokoro":
        return [{**v.to_dict(), "provider": "kokoro"} for v in installed(settings)], None
    if settings.tts_provider == "openai":
        from video_studio.providers.openai_tts import list_openai_voices

        return [
            {
                "id": f"openai:{item['voice_id']}",
                "name": item["name"],
                "language": "en-us",
                "language_name": "Multilingual",
                "gender": "",
                "provider": "openai",
                "description": item.get("description", ""),
                "preview_available": False,
                "preview_url": None,
            }
            for item in list_openai_voices(model=settings.openai_tts_model)
        ], None
    if settings.tts_provider == "fal":
        from video_studio.providers.hosted_tts import FAL_TTS_MODELS

        return [
            {
                "id": f"fal:{spec.key}",
                "name": spec.key.replace("-", " ").title(),
                "language": "en-us",
                "language_name": "English",
                "gender": "",
                "provider": "fal",
                "model_id": spec.model_id,
                "license": spec.license,
                "preview_available": False,
                "preview_url": None,
            }
            for spec in FAL_TTS_MODELS.values()
        ], None
    if settings.tts_provider == "replicate":
        from video_studio.providers.hosted_tts import REPLICATE_TTS_MODELS

        return [
            {
                "id": f"replicate:{spec.key}",
                "name": spec.key.replace("-", " ").title(),
                "language": "en-us",
                "language_name": "English",
                "gender": "",
                "provider": "replicate",
                "model_id": spec.model_id,
                "license": spec.license,
                "preview_available": False,
                "preview_url": None,
            }
            for spec in REPLICATE_TTS_MODELS.values()
        ], None
    return [], None


def check_elevenlabs_voice_allowed(settings: Settings, voice_id: str | None) -> str | None:
    """Validate that an explicit ElevenLabs voice identifier is the operator-configured shared default.

    Arbitrary raw ElevenLabs voice IDs are refused so one tenant cannot reference another tenant's
    private cloned voice stored on the shared provider account; private voices must be selected via
    a tenant-owned `custom:<uuid>` Voice Studio record.
    """
    if voice_id is None:
        return None
    if ":" in voice_id and not voice_id.startswith("elevenlabs:"):
        return "voice prefix does not match the server's elevenlabs TTS provider; use custom:<uuid> or omit voice"
    ref = voice_id.removeprefix("elevenlabs:").strip()
    if not _ELEVENLABS_REF_RE.fullmatch(ref):
        return "invalid ElevenLabs voice_id; use custom:<uuid> or omit voice for the server default"
    configured = (settings.elevenlabs_voice_id or "").strip().removeprefix("elevenlabs:")
    if not configured or ref != configured:
        return (
            "raw ElevenLabs voice IDs are not permitted; omit voice for the operator-configured default "
            "or select a tenant-owned custom:<uuid> voice"
        )
    return None


def find(settings: Settings, voice_id: str) -> Voice | None:
    return next((v for v in installed(settings) if v.id == voice_id), None)


def template_voice(settings: Settings, template) -> str | None:
    """The default voice a job narrates with when it names none, resolved for the active TTS provider."""
    if settings.tts_provider == "fish_audio":
        return settings.fish_audio_voice or None
    if settings.tts_provider == "deepgram":  # Deepgram voices are models, chosen by VS_DEEPGRAM_TTS_MODEL
        return None
    if settings.tts_provider == "openai":
        return settings.openai_tts_voice
    if settings.tts_provider == "elevenlabs":
        return settings.elevenlabs_voice_id or None
    if settings.tts_provider in ("fal", "replicate", "espeak"):
        return None
    wanted = getattr(template, "voice", None)
    if wanted and wanted != settings.kokoro_voice:
        if find(settings, wanted) is not None:
            return wanted
        log.info("template voice %s is not installed; using %s", wanted, settings.kokoro_voice)
    return settings.kokoro_voice


def check_choice(settings: Settings, voice_id: str | None) -> str | None:
    """Why a job cannot use this voice on this server, or None when it can (or no voice was asked for)."""
    if voice_id is None:
        return None
    provider = settings.tts_provider
    if provider == "kokoro":
        if find(settings, voice_id) is None:
            return "unknown voice; GET /v1/voices lists the installed voices"  # the id is the caller's, not repeated
        return None
    if provider == "fish_audio":
        if ":" in voice_id and not voice_id.startswith("fish:"):
            return "voice prefix does not match the server's fish_audio TTS provider; use fish:<reference_id>"
        ref = voice_id.removeprefix("fish:")
        if not _FISH_REF_RE.fullmatch(ref):
            return "invalid Fish Audio voice reference; expected fish:<reference_id>"
        return None
    if provider == "openai":
        from video_studio.providers.openai_tts import voices_for_model

        if ":" in voice_id and not voice_id.startswith("openai:"):
            return "voice prefix does not match the server's openai TTS provider; use openai:<voice>"
        cleaned = voice_id.removeprefix("openai:")
        allowed = voices_for_model(settings.openai_tts_model)
        if cleaned not in allowed:
            return (
                f"unknown OpenAI voice for model {settings.openai_tts_model!r}; "
                f"choose one of {', '.join(sorted(allowed))}"
            )
        return None
    if provider == "elevenlabs":
        return check_elevenlabs_voice_allowed(settings, voice_id)
    if provider in ("fal", "replicate"):
        prefix = f"{provider}:"
        if ":" in voice_id and not voice_id.startswith(prefix):
            return f"voice prefix does not match the server's {provider} TTS provider; use {provider}:<voice>"
        cleaned = voice_id.removeprefix(prefix)
        if not _HOSTED_VOICE_RE.fullmatch(cleaned):
            return f"invalid {provider} voice identifier"
        return None
    # espeak / deepgram: mapping a named voice onto them would silently give the user a voice they did not pick.
    return f"voice needs the kokoro TTS provider; this server narrates with {provider}"


def check_speed_for_provider(provider: str, speed: float | None) -> str | None:
    """Validate `speed` against provider-specific limits before queueing or calling the provider."""
    if speed is None:
        return None
    if provider == "elevenlabs":
        from video_studio.providers.elevenlabs_tts import MAX_SPEED, MIN_SPEED

        if not MIN_SPEED <= speed <= MAX_SPEED:
            return f"ElevenLabs TTS supports speed between {MIN_SPEED} and {MAX_SPEED}"
    return None


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def preview_dir(settings: Settings) -> Path:
    return settings.data_dir / "voice-previews"


def preview(settings: Settings, voice: Voice, synthesize=None) -> Path:
    """A short WAV of `voice`, rendered on first request and then served from disk.

    The cache is shared by all tenants: it holds only a fixed sample sentence per language, never tenant data.
    `synthesize(text, out_path, voice)` is injectable for tests; the default runs the Kokoro sidecar."""
    out = preview_dir(settings) / f"{voice.id}.wav"
    if out.is_file() and out.stat().st_size > 0:
        return out
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(voice.id, threading.Lock())
    with lock:
        if out.is_file() and out.stat().st_size > 0:
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{voice.id}.{os.getpid()}.{threading.get_ident()}.wav")
        try:
            (synthesize or _kokoro_synthesize(settings))(PREVIEW_TEXT[voice.language], tmp, voice)
            os.replace(tmp, out)
        finally:
            tmp.unlink(missing_ok=True)
    return out


def _kokoro_synthesize(settings: Settings):
    def run(text: str, out_path: Path, voice: Voice) -> None:
        import shlex

        from video_studio.providers.kokoro_proc import KokoroProcessTTS

        KokoroProcessTTS(
            shlex.split(settings.kokoro_command),
            settings.kokoro_model.resolve(),
            settings.kokoro_voices.resolve(),
            voice=voice.id,
            lang=voice.language,
            timeout_s=60,
        ).synthesize(text, out_path)

    return run
