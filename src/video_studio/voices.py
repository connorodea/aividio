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


# Shared regex for API & channel voice identifiers across Kokoro, Voicebox, custom, and Fish Audio references.
VOICE_ID_PATTERN = (
    r"^("
    r"[a-z][fm]_[a-z0-9]+"
    r"|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
    r"|custom:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|fish:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
    r")$"
)
_FISH_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def installed(settings: Settings) -> list[Voice]:
    """Voices a job can choose. Empty unless the server narrates with Kokoro and its voices file is present."""
    if settings.tts_provider != "kokoro":
        return []
    path = settings.kokoro_voices
    if not path.is_file():
        log.warning("kokoro voices file not found: %s", path)
        return []
    return read_voices_file(path)


def find(settings: Settings, voice_id: str) -> Voice | None:
    return next((v for v in installed(settings) if v.id == voice_id), None)


def template_voice(settings: Settings, template) -> str | None:
    """The voice a job narrates with when it names none: its template's voice when this server has it installed,
    else the server voice (VS_KOKORO_VOICE)."""
    if settings.tts_provider == "fish_audio":
        return settings.fish_audio_voice or None
    if settings.tts_provider == "deepgram":  # Deepgram voices are models, chosen by VS_DEEPGRAM_TTS_MODEL
        return None
    wanted = getattr(template, "voice", None)
    if wanted and wanted != settings.kokoro_voice:
        if find(settings, wanted) is not None:
            return wanted
        log.info("template voice %s is not installed; using %s", wanted, settings.kokoro_voice)
    return settings.kokoro_voice


def check_choice(settings: Settings, voice_id: str | None, *, tenant_id: object | None = None) -> str | None:
    """Why a job cannot use this voice on this server, or None when it can (or no voice was asked for)."""
    if voice_id is None:
        return None
    provider = settings.tts_provider
    if provider == "kokoro":
        if find(settings, voice_id) is None:
            return "unknown voice; GET /v1/voices lists the installed voices"  # the id is the caller's, not repeated
        return None
    if provider == "fish_audio":
        from video_studio.providers.fish_audio_tts import approved_fish_voice

        if not voice_id.startswith("fish:"):
            return "voice needs the fish: prefix on a fish_audio server; use fish:<reference_id>"
        ref = voice_id.removeprefix("fish:")
        if not _FISH_REF_RE.fullmatch(ref):
            return "invalid Fish Audio voice reference; expected fish:<reference_id>"
        try:
            approved_fish_voice(settings, voice_id, tenant_id)
        except ProviderError as exc:
            return str(exc)
        return None
    # espeak / deepgram: mapping a named voice onto them would silently give the user a voice they did not pick.
    return f"voice needs the kokoro TTS provider; this server narrates with {provider}"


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
