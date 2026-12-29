"""Voice stage of the character explainer pipeline (VS-14-005).

Speaks every dialogue line of ``script.json`` with its character's own voice into one mono 16-bit PCM WAV per line
(``voice/<line_id>.wav``) and writes ``voice/voice.json`` matching ``$defs/voice_manifest`` in
``docs/animation-studio/pipeline/contracts.schema.json``.

Rules enforced in code:

- Every character in the episode must have a distinct ``voice_profile_id``; two characters may never share a voice.
- Placeholders written by ``anim cast`` (``*_tbd``) are resolved deterministically to distinct voices from the chosen
  TTS provider's pool, never reusing a voice already assigned to another character.
- Synthesis delegates to the existing TTS adapters (``EspeakTTS``, ``KokoroProcessTTS``, ``DeepgramTTS``,
  ``FishAudioTTS``); no new TTS client or database is added.
- Per-line caching keyed on ``(line_id, sha256(text), emotion, voice_profile_id, provider, provider_model)`` ensures
  editing one line re-speaks that line only.
- Paid providers check ``budget_usd`` before making any request and stop with the estimated cost if the budget is too
  low.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from video_studio import config, voices
from video_studio.anim.contracts import (
    DEFAULT_LANGUAGE,
    Cast,
    DialogueScript,
    FileRef,
    VoiceLine,
    VoiceManifest,
)
from video_studio.anim.rig import sha256_file
from video_studio.audio import wav_duration_ms
from video_studio.providers.base import ProviderError, TTSProvider
from video_studio.providers.deepgram_tts import DeepgramTTS
from video_studio.providers.fish_audio_tts import FishAudioTTS, approved_fish_voice
from video_studio.providers.kokoro_proc import KokoroProcessTTS
from video_studio.providers.offline import EspeakTTS

VoiceProviderName = Literal["espeak", "kokoro", "deepgram", "fish_audio"]

MIN_SAMPLE_RATE_HZ = 16000
VOICE_CACHE_FILE = ".voice_cache.json"

# Distinct eSpeak NG voice IDs for offline fallback. Note: distinctness is enforced by voice_profile_id; these
# eSpeak NG variants (+f1..+f5, +m1..+m5, +whisper, +croak) share the same formant synthesizer and may sound alike.
# Use Kokoro, Deepgram, or Fish Audio for audibly distinct production character voices.
_ESPEAK_VARIANTS = (
    "+f1",
    "+m1",
    "+f2",
    "+m2",
    "+f3",
    "+m3",
    "+f4",
    "+m4",
    "+f5",
    "+m5",
    "+whisper",
    "+croak",
)

# Distinct Deepgram Aura-2 English voices (models).
_DEEPGRAM_EN_VOICES = (
    "aura-2-thalia-en",
    "aura-2-apollo-en",
    "aura-2-andromeda-en",
    "aura-2-orion-en",
    "aura-2-luna-en",
    "aura-2-arcas-en",
    "aura-2-athena-en",
    "aura-2-helios-en",
    "aura-2-hera-en",
    "aura-2-zeus-en",
)

_EMOTION_ESPEAK_WPM = {
    "neutral": 165,
    "dry": 155,
    "surprised": 175,
    "fearful": 178,
    "angry": 176,
    "joyful": 172,
    "whisper": 145,
}
_EMOTION_SPEED = {
    "neutral": 1.0,
    "dry": 0.95,
    "surprised": 1.06,
    "fearful": 1.08,
    "angry": 1.06,
    "joyful": 1.05,
    "whisper": 0.9,
}

# Conservative per-1000-character USD estimates for paid TTS providers.
_PAID_USD_PER_1K_CHARS = {
    "deepgram": 0.030,
    "fish_audio": 0.015,
}


class VoiceError(ProviderError):
    """The voice stage could not run or refused invalid inputs."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


@dataclass(frozen=True)
class VoiceSpec:
    """Resolved TTS adapter and metadata for one character voice."""

    provider: str
    provider_model: str
    tts: TTSProvider
    usd_per_1k_chars: float = 0.0


TTSFactory = Callable[[str, str, str], VoiceSpec]


def _is_placeholder(voice_profile_id: str) -> bool:
    low = voice_profile_id.strip().lower()
    return low.endswith("_tbd") or low.endswith("-tbd") or low == "tbd"


def _espeak_lang(language: str) -> str:
    low = language.strip().lower()
    if low == "en":
        return "en-us"
    return low


def _validate_cast_distinct(cast: Cast) -> None:
    seen_ids: set[str] = set()
    seen_voices: dict[str, str] = {}
    for character in cast.characters:
        if character.id in seen_ids:
            raise VoiceError(f"character id {character.id!r} appears more than once in cast.json")
        seen_ids.add(character.id)
        key = character.voice_profile_id.strip().casefold()
        if not key:
            raise VoiceError(f"character {character.id} has an empty voice_profile_id")
        if key in seen_voices:
            raise VoiceError(
                f"characters {seen_voices[key]} and {character.id} share voice_profile_id "
                f"{character.voice_profile_id!r}; every character in an episode must have a distinct voice"
            )
        seen_voices[key] = character.id


def _provider_pool(provider: str, language: str, settings: config.Settings) -> list[str]:
    if provider == "espeak":
        base = _espeak_lang(language)
        return [f"{base}{variant}" for variant in _ESPEAK_VARIANTS]
    if provider == "kokoro":
        installed = voices.installed(settings)
        if not installed:
            raise VoiceError(
                f"kokoro voices file not found or empty ({settings.kokoro_voices}); "
                "install kokoro voices or run with --provider espeak"
            )
        lang_prefix = language.strip().lower().split("-")[0]
        preferred = [v.id for v in installed if v.language.startswith(lang_prefix)]
        others = [v.id for v in installed if v.id not in preferred]
        return preferred + others
    if provider == "deepgram":
        lang_prefix = language.strip().lower().split("-")[0]
        if lang_prefix == "en":
            return list(_DEEPGRAM_EN_VOICES)
        raise VoiceError(
            f"deepgram has no default multi-character voice pool for language {language!r}; "
            "assign explicit distinct Aura voice models in cast.json"
        )
    if provider == "fish_audio":
        raise VoiceError(
            "fish_audio requires explicit distinct voice_profile_id values per character in cast.json "
            "(placeholder '*_tbd' voices cannot be auto-assigned)"
        )
    raise VoiceError(f"unsupported TTS provider {provider!r}")


def resolve_character_voices(
    cast: Cast,
    *,
    provider: str = "espeak",
    language: str = DEFAULT_LANGUAGE,
    settings: config.Settings | None = None,
) -> dict[str, str]:
    """Map every character id in ``cast`` to a guaranteed-distinct concrete ``voice_profile_id``."""
    _validate_cast_distinct(cast)
    explicit: dict[str, str] = {}
    placeholders: list[str] = []
    for character in cast.characters:
        vid = character.voice_profile_id.strip()
        if _is_placeholder(vid):
            placeholders.append(character.id)
        else:
            explicit[character.id] = vid

    assigned = dict(explicit)
    if placeholders:
        cfg = settings if settings is not None else config.get_settings()
        pool = _provider_pool(provider, language, cfg)
        used = {v.casefold() for v in assigned.values()}
        available = [v for v in pool if v.casefold() not in used]
        if len(available) < len(placeholders):
            raise VoiceError(
                f"provider {provider!r} has only {len(available)} unused distinct voice(s) for "
                f"{len(placeholders)} character(s); assign explicit voices or choose another provider"
            )
        for char_id, chosen in zip(placeholders, available, strict=False):
            assigned[char_id] = chosen

    # Final invariant: no two characters may share a resolved voice_profile_id.
    by_voice: dict[str, str] = {}
    for character in cast.characters:
        vid = assigned[character.id]
        key = vid.casefold()
        if key in by_voice:
            raise VoiceError(
                f"characters {by_voice[key]} and {character.id} resolved to the same voice_profile_id {vid!r}; "
                "every character in an episode must have a distinct voice"
            )
        by_voice[key] = character.id
    return assigned


def default_tts_factory(
    provider: str = "espeak",
    *,
    settings: config.Settings | None = None,
) -> TTSFactory:
    """Build a ``TTSFactory`` backed by the repo's existing TTS adapters."""
    cfg = settings if settings is not None else config.get_settings()

    def build(voice_profile_id: str, emotion: str, language: str) -> VoiceSpec:
        if provider == "espeak":
            wpm = _EMOTION_ESPEAK_WPM.get(emotion, 165)
            tts = EspeakTTS(voice=voice_profile_id, words_per_minute=wpm)
            return VoiceSpec(provider="espeak", provider_model=voice_profile_id, tts=tts, usd_per_1k_chars=0.0)
        if provider == "kokoro":
            speed = _EMOTION_SPEED.get(emotion, 1.0)
            lang = voices.language_for(voice_profile_id, default=_espeak_lang(language))
            tts = KokoroProcessTTS(
                shlex.split(cfg.kokoro_command),
                cfg.kokoro_model.resolve(),
                cfg.kokoro_voices.resolve(),
                voice=voice_profile_id,
                speed=speed,
                lang=lang,
            )
            return VoiceSpec(provider="kokoro", provider_model=voice_profile_id, tts=tts, usd_per_1k_chars=0.0)
        if provider == "deepgram":
            if not cfg.deepgram_api_key:
                raise VoiceError("deepgram TTS requires VS_DEEPGRAM_API_KEY to be set")
            speed = _EMOTION_SPEED.get(emotion, 1.0)
            tts = DeepgramTTS(cfg.deepgram_api_key, model=voice_profile_id, speed=speed)
            return VoiceSpec(
                provider="deepgram",
                provider_model=voice_profile_id,
                tts=tts,
                usd_per_1k_chars=_PAID_USD_PER_1K_CHARS["deepgram"],
            )
        if provider == "fish_audio":
            if not cfg.fish_api_key:
                raise VoiceError("fish_audio TTS requires VS_FISH_API_KEY to be set")
            speed = _EMOTION_SPEED.get(emotion, 1.0)
            model = cfg.fish_audio_tts_model
            rate = 0.0 if model == "s2.1-pro-free" else _PAID_USD_PER_1K_CHARS["fish_audio"]
            tts = FishAudioTTS(
                cfg.fish_api_key, voice=approved_fish_voice(cfg, voice_profile_id), model=model, speed=speed
            )
            return VoiceSpec(provider="fish_audio", provider_model=model, tts=tts, usd_per_1k_chars=rate)
        raise VoiceError(f"unsupported TTS provider {provider!r}")

    return build


def _line_cache_key(
    *,
    line_id: str,
    text: str,
    emotion: str,
    voice_profile_id: str,
    provider: str,
    provider_model: str,
) -> str:
    payload = {
        "line_id": line_id,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "emotion": emotion,
        "voice_profile_id": voice_profile_id,
        "provider": provider,
        "provider_model": provider_model,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _inspect_wav(path: Path) -> tuple[int, int]:
    """Verify ``path`` is a non-empty mono 16-bit PCM WAV >= 16 kHz. Returns ``(sample_rate_hz, duration_ms)``."""
    if not path.is_file() or path.stat().st_size == 0:
        raise VoiceError(f"WAV file {path} is missing or empty")
    try:
        with wave.open(str(path), "rb") as w:
            channels = w.getnchannels()
            sampwidth = w.getsampwidth()
            sample_rate = w.getframerate()
            frames = w.getnframes()
    except (wave.Error, EOFError) as exc:
        raise VoiceError(f"WAV file {path.name} is not readable PCM audio: {exc}") from exc
    if channels != 1 or sampwidth != 2:
        raise VoiceError(f"WAV file {path.name} must be mono 16-bit PCM (got {channels} ch, {sampwidth * 8}-bit)")
    if sample_rate < MIN_SAMPLE_RATE_HZ:
        raise VoiceError(f"WAV file {path.name} sample rate {sample_rate} Hz is below {MIN_SAMPLE_RATE_HZ} Hz")
    if frames <= 0:
        raise VoiceError(f"WAV file {path.name} has zero audio frames")
    duration_ms = max(1, wav_duration_ms(path))
    return sample_rate, duration_ms


def _load_cache(voice_dir: Path) -> dict[str, dict]:
    path = voice_dir / VOICE_CACHE_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(voice_dir: Path, cache: dict[str, dict]) -> None:
    path = voice_dir / VOICE_CACHE_FILE
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def synthesize_voice(
    script: DialogueScript,
    cast: Cast,
    job_dir: Path,
    *,
    provider: str | None = None,
    language: str = DEFAULT_LANGUAGE,
    budget_usd: float = 0.0,
    tts_factory: TTSFactory | None = None,
    settings: config.Settings | None = None,
) -> VoiceManifest:
    """Speak every line of ``script`` into ``job_dir/voice/<line_id>.wav`` and return ``VoiceManifest``.

    Enforces distinct ``voice_profile_id`` per character, reuses unchanged cached lines, and enforces ``budget_usd``
    before making any paid synthesis call.
    """
    if budget_usd < 0:
        raise VoiceError(f"budget_usd must be >= 0, got {budget_usd}")
    cfg = settings if settings is not None else config.get_settings()
    chosen_provider = provider or cfg.tts_provider
    lines = [line for _, line in script.lines()]
    if not lines:
        raise VoiceError("script.json has no dialogue lines to speak")

    seen_line_ids: set[str] = set()
    cast_ids = {c.id for c in cast.characters}
    for line in lines:
        if line.line_id in seen_line_ids:
            raise VoiceError(f"duplicate line_id {line.line_id!r} in script.json")
        seen_line_ids.add(line.line_id)
        if line.speaker_id not in cast_ids:
            raise VoiceError(f"line {line.line_id} is spoken by {line.speaker_id!r}, who is not in cast.json")

    char_voices = resolve_character_voices(cast, provider=chosen_provider, language=language, settings=cfg)
    factory = tts_factory or default_tts_factory(chosen_provider, settings=cfg)

    voice_dir = job_dir / "voice"
    voice_dir.mkdir(parents=True, exist_ok=True)
    cache = _load_cache(voice_dir)

    # Plan every line first so we know exact cache hits and can check budget_usd before spending anything.
    planned: list[tuple] = []
    estimated_spend = 0.0
    for line in lines:
        vid = char_voices[line.speaker_id]
        spec = factory(vid, line.emotion, language)
        key = _line_cache_key(
            line_id=line.line_id,
            text=line.text,
            emotion=line.emotion,
            voice_profile_id=vid,
            provider=spec.provider,
            provider_model=spec.provider_model,
        )
        wav_rel = f"voice/{line.line_id}.wav"
        wav_path = job_dir / wav_rel
        cached = cache.get(line.line_id)
        hit = (
            isinstance(cached, dict)
            and cached.get("key") == key
            and wav_path.is_file()
            and sha256_file(wav_path) == cached.get("wav_sha256")
        )
        line_cost = round(len(line.text) * spec.usd_per_1k_chars / 1000.0, 6) if spec.usd_per_1k_chars > 0 else 0.0
        if not hit:
            estimated_spend += line_cost
        planned.append((line, vid, spec, key, wav_rel, wav_path, hit, line_cost))

    if estimated_spend > budget_usd + 1e-9:
        raise VoiceError(
            f"voice synthesis would cost about ${estimated_spend:.4f} USD, which exceeds budget_usd=${budget_usd:.4f}; "
            "increase --budget-usd or use a free provider such as --provider espeak"
        )

    manifest_lines: list[VoiceLine] = []
    sample_rate_hz: int | None = None
    new_cache: dict[str, dict] = {}

    for line, vid, spec, key, wav_rel, wav_path, hit, line_cost in planned:
        if hit:
            sr, duration_ms = _inspect_wav(wav_path)
            digest = sha256_file(wav_path)
            recorded_cost = 0.0
        else:
            tmp = wav_path.with_name(f".{line.line_id}.{os.getpid()}.wav")
            try:
                spec.tts.synthesize(line.text, tmp)
                sr, duration_ms = _inspect_wav(tmp)
                os.replace(tmp, wav_path)
            finally:
                tmp.unlink(missing_ok=True)
            digest = sha256_file(wav_path)
            recorded_cost = line_cost

        if sample_rate_hz is None:
            sample_rate_hz = sr
        elif sr != sample_rate_hz:
            raise VoiceError(
                f"line {line.line_id} has sample rate {sr} Hz, expected {sample_rate_hz} Hz to match earlier lines"
            )

        new_cache[line.line_id] = {
            "key": key,
            "wav_sha256": digest,
            "duration_ms": duration_ms,
            "sample_rate_hz": sr,
        }
        row: dict = {
            "line_id": line.line_id,
            "speaker_id": line.speaker_id,
            "voice_profile_id": vid,
            "provider": spec.provider,
            "wav": FileRef(path=wav_rel, sha256=digest).to_contract(),
            "duration_ms": duration_ms,
        }
        if recorded_cost > 0:
            row["cost_usd"] = recorded_cost
        manifest_lines.append(VoiceLine.model_validate(row))

    _save_cache(voice_dir, new_cache)
    assert sample_rate_hz is not None
    return VoiceManifest(sample_rate_hz=sample_rate_hz, lines=manifest_lines)
